import asyncio
import json
import logging
import os
import signal
import time
from urllib.parse import urlparse
from datetime import datetime, timezone, timedelta

from aiohttp import web as aiohttp_web
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer, PRODUCTION
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import BotCommand, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.webhook.aiohttp_server import SimpleRequestHandler

from config import settings
from bot.handlers import router
from bot.handlers.import_router import _api_player_import_start
from bot.handlers.common import _pending_spotify_codes, detect_and_store_server_ip
from bot.tracker import set_active_msg
from bot.middleware import BanMiddleware, ThrottlingMiddleware, StaleButtonMiddleware, CallbackAnswerMiddleware, DeduplicateUpdateMiddleware
from utils import db
from web.security import (
    DASH_SESSION_COOKIE,
    DASH_SESSION_TTL,
    PLAYER_SESSION_COOKIE,
    PLAYER_SESSION_TTL,
    authenticate_player_request,
    check_csrf,
    check_dashboard_auth,
    consume_spotify_oauth_state,
    create_dashboard_session,
    create_player_session,
    get_client_ip,
    is_https_request,
    is_safe_proxy_url,
    login_limiter,
    mask_proxy_url,
    resolve_asset_path,
    revoke_dashboard_session,
    security_headers_middleware,
    validate_tg_init_data,
    verify_dashboard_token,
)

log = logging.getLogger(__name__)

_DASHBOARD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_web")
_MINIAPP_DIR   = os.path.join(os.path.dirname(os.path.abspath(__file__)), "miniapp_dist")

_RATE_LIMIT_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Dashboard — Too Many Attempts</title>
<script src="https://cdn.jsdelivr.net/npm/tsparticles@2.12.0/tsparticles.bundle.min.js"></script>
<style>
  *{{margin:0;padding:0;box-sizing:border-box}}
  body{{background:#0d0d14;color:#e4e1ec;font-family:Inter,sans-serif;
        display:flex;align-items:center;justify-content:center;min-height:100vh}}
  #tsparticles{{position:fixed;width:100%;height:100%;top:0;left:0;z-index:0;pointer-events:none}}
  .card{{background:rgba(19,19,26,.9);border:1px solid rgba(239,68,68,.2);
         border-radius:1.5rem;padding:2.5rem;width:100%;max-width:360px;
         box-shadow:0 8px 32px rgba(0,0,0,.4);text-align:center;position:relative;z-index:1}}
  h1{{font-size:1.1rem;font-weight:800;letter-spacing:.2em;text-transform:uppercase;
      color:#f87171;margin-bottom:1rem}}
  p{{font-size:.75rem;color:#8a8198;margin-bottom:1.5rem}}
  .timer{{font-size:2.5rem;font-weight:700;color:#d2bbff;margin-bottom:.5rem}}
  .label{{font-size:.65rem;color:#8a8198;letter-spacing:.1em;text-transform:uppercase}}
</style>
</head>
<body>
<div id="tsparticles"></div>
<div class="card">
  <h1>Too Many Attempts</h1>
  <p>5 неверных попыток. Попробуй снова через:</p>
  <div class="timer" id="t">{seconds}</div>
  <div class="label">секунд</div>
</div>
<script>
  var s = {seconds};
  var el = document.getElementById('t');
  var iv = setInterval(function() {{
    s--;
    if (s <= 0) {{ clearInterval(iv); window.location = '/dashboard'; return; }}
    el.textContent = s;
  }}, 1000);
  document.addEventListener("DOMContentLoaded", () => {{
    tsParticles.load("tsparticles", {{
      fpsLimit: 60,
      particles: {{
        number: {{ value: 90, density: {{ enable: true, area: 900 }} }},
        color:  {{ value: "#ffffff" }},
        shape:  {{ type: "circle" }},
        opacity: {{
          value: 0.45, random: true,
          anim: {{ enable: true, speed: 0.8, opacity_min: 0.05, sync: false }}
        }},
        size: {{ value: 3, random: {{ enable: true, minimumValue: 1 }} }},
        links: {{ enable: false }},
        move: {{
          enable: true, speed: 0.5, direction: "bottom",
          random: true, straight: false,
          outModes: {{ default: "out" }}
        }}
      }},
      interactivity: {{
        detectsOn: "window",
        events: {{
          onHover: {{ enable: true, mode: "grab" }},
          onClick: {{ enable: true, mode: "push" }},
          resize: true
        }},
        modes: {{
          grab: {{ distance: 160, links: {{ opacity: 0.5 }} }},
          push: {{ quantity: 3 }}
        }}
      }},
      background: {{ color: "transparent" }}
    }});
  }});
</script>
</body>
</html>"""

_startup_time: float = 0.0
_bg_tasks: set[asyncio.Task] = set()
_minio_uploading: set[str] = set()


def _spawn_bg_task(coro) -> asyncio.Task:
    """Create a tracked background task so CPython never GCs it and shutdown can cancel it."""
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


_get_client_ip = get_client_ip
_check_csrf = check_csrf
_mask_proxy_url = mask_proxy_url
_validate_tg_init_data = validate_tg_init_data


async def _dashboard_handler(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        raise aiohttp_web.HTTPFound("/dashboard/login")
    html_path = os.path.join(_DASHBOARD_DIR, "index.html")
    try:
        content = await asyncio.to_thread(_read_text_file, html_path)
    except FileNotFoundError:
        return aiohttp_web.Response(text="Dashboard HTML not found", status=404)
    return aiohttp_web.Response(text=content, content_type="text/html")


def _read_text_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _read_bytes_file(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


_LOGIN_PAGE_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>ZGRNK Music \u2014 Login</title>
<link href="https://fonts.googleapis.com/css2?family=Big+Shoulders+Display:wght@900&family=Syne:wght@400;600;700&family=Fira+Code:wght@300;400&display=swap" rel="stylesheet">
<script src="https://cdn.jsdelivr.net/npm/tsparticles@2.12.0/tsparticles.bundle.min.js"></script>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
:root{--bg:#0d0d14;--surface:#13131a;--primary:#d2bbff;--accent:#7c3aed;
  --red:#f87171;--text:#e4e1ec;--muted:#9b93a8;--dim:#4d4760;
  --border:rgba(74,68,85,.45);
  --fd:'Big Shoulders Display',sans-serif;--fu:'Syne',sans-serif;--fm:'Fira Code',monospace}
html,body{height:100%;overflow:hidden;background:var(--bg);color:var(--text);
  font-family:var(--fu);font-size:14px;-webkit-font-smoothing:antialiased}
body::before{content:'';position:fixed;inset:0;pointer-events:none;
  background-image:linear-gradient(rgba(124,58,237,.035) 1px,transparent 1px),
    linear-gradient(90deg,rgba(124,58,237,.035) 1px,transparent 1px);
  background-size:52px 52px;z-index:0}
body::after{content:'';position:fixed;top:0;right:0;width:400px;height:400px;
  background:radial-gradient(circle at 100% 0,rgba(124,58,237,.1),transparent 65%);
  pointer-events:none;z-index:0}
.wrap{position:relative;z-index:1;height:100%;display:flex;
  align-items:center;justify-content:center}
#tsparticles{position:fixed;inset:0;z-index:0;pointer-events:none}
.login-glow{position:fixed;width:520px;height:520px;border-radius:50%;
  background:radial-gradient(circle,rgba(124,58,237,.13),transparent 65%);
  pointer-events:none;transform:translate(-50%,-50%);z-index:0}
.lbox{position:relative;z-index:1;width:340px;
  transition:transform .14s ease-out;will-change:transform;transform-style:preserve-3d}
.l-title{font-family:var(--fd);font-weight:900;font-size:3.4rem;line-height:.95;
  letter-spacing:.06em;color:var(--primary);text-shadow:0 0 60px rgba(210,187,255,.18)}
.l-sub{font-family:var(--fm);font-size:9px;letter-spacing:.35em;color:var(--dim);
  text-transform:uppercase;margin-top:8px}
.l-rule{width:100%;height:1px;margin:32px 0;
  background:linear-gradient(90deg,var(--accent) 0%,transparent 100%)}
.l-label{display:block;font-family:var(--fm);font-size:9px;letter-spacing:.28em;
  text-transform:uppercase;color:var(--muted);margin-bottom:10px}
.l-field{position:relative;margin-bottom:20px}
.l-field::after{content:'';position:absolute;bottom:0;left:0;width:0;height:2px;
  background:var(--accent);transition:width .3s ease}
.l-field:focus-within::after{width:100%}
.l-input{width:100%;background:transparent;border:none;
  border-bottom:1px solid var(--border);padding:8px 0;
  color:var(--text);font-family:var(--fm);font-size:15px;
  letter-spacing:.12em;outline:none;transition:border-color .25s}
.l-input:focus{border-bottom-color:rgba(124,58,237,.5)}
.l-btn{width:100%;padding:13px 24px;background:transparent;
  border:1px solid var(--accent);color:var(--primary);
  font-family:var(--fu);font-size:11px;font-weight:700;
  letter-spacing:.22em;text-transform:uppercase;cursor:pointer;
  position:relative;overflow:hidden;transition:color .25s;margin-top:6px}
.l-btn::before{content:'';position:absolute;inset:0;background:var(--accent);
  transform:translateX(-100%);transition:transform .28s ease}
.l-btn:hover{color:#fff}
.l-btn:hover::before{transform:translateX(0)}
.l-btn span{position:relative;z-index:1}
.l-err{font-family:var(--fm);font-size:9px;color:var(--red);
  letter-spacing:.15em;margin-top:12px;display:none}
.l-err.on{display:block}
.l-foot{margin-top:28px;font-family:var(--fm);font-size:9px;
  color:var(--dim);letter-spacing:.18em;text-transform:uppercase}
</style>
</head>
<body>
<div id="tsparticles"></div>
<div class="wrap" id="wrap">
  <div class="lbox" id="lbox">
    <div class="l-title">ZGRNK<br>MUSIC</div>
    <div class="l-sub">Music Export Bot</div>
    <div class="l-rule"></div>
    <form id="lf" method="POST" action="/dashboard/login">
      <label class="l-label" for="tok">Access Token</label>
      <div class="l-field">
        <input class="l-input" id="tok" name="token" type="password"
               placeholder="\u00b7\u00b7\u00b7\u00b7\u00b7\u00b7\u00b7\u00b7\u00b7\u00b7\u00b7\u00b7" autocomplete="off" spellcheck="false">
      </div>
      <button class="l-btn" type="submit"><span>Authenticate &#8594;</span></button>
      <div class="l-err" id="err">Invalid access token</div>
    </form>
    <div class="l-foot">Admin access only &nbsp;&middot;&nbsp; Rate limited</div>
  </div>
</div>
<script>
const p = new URLSearchParams(location.search);
if (p.get('err')) document.getElementById('err').classList.add('on');

document.addEventListener('DOMContentLoaded', function() {
  tsParticles.load('tsparticles', {
    fpsLimit: 60,
    particles: {
      number: { value: 90, density: { enable: true, area: 900 } },
      color:  { value: '#ffffff' },
      shape:  { type: 'circle' },
      opacity: {
        value: 0.4, random: true,
        animation: { enable: true, speed: 0.8, minimumValue: 0.05, sync: false }
      },
      size: { value: { min: 1, max: 3 } },
      links: { enable: false },
      move: {
        enable: true, speed: 0.45, direction: 'bottom',
        random: true, straight: false,
        outModes: { default: 'out' }
      }
    },
    interactivity: {
      detectsOn: 'window',
      events: {
        onHover: { enable: true, mode: 'grab' },
        onClick: { enable: true, mode: 'push' },
        resize: true
      },
      modes: {
        grab: { distance: 160, links: { opacity: 0.45 } },
        push: { quantity: 3 }
      }
    },
    background: { color: 'transparent' }
  });
});

(function() {
  var wrap = document.getElementById('wrap');
  var lbox = document.getElementById('lbox');
  var glow = document.createElement('div');
  glow.className = 'login-glow';
  glow.style.left = '-999px';
  glow.style.top  = '-999px';
  document.body.appendChild(glow);

  wrap.addEventListener('mousemove', function(e) {
    glow.style.left = e.clientX + 'px';
    glow.style.top  = e.clientY + 'px';
    var r  = wrap.getBoundingClientRect();
    var dx = (e.clientX - r.left  - r.width  / 2) / (r.width  / 2);
    var dy = (e.clientY - r.top   - r.height / 2) / (r.height / 2);
    lbox.style.transform =
      'perspective(900px) rotateY(' + (dx * 6).toFixed(2) + 'deg) rotateX(' + (-dy * 4).toFixed(2) + 'deg)';
  });
  wrap.addEventListener('mouseleave', function() {
    glow.style.left = '-999px';
    lbox.style.transform = 'perspective(900px) rotateY(0deg) rotateX(0deg)';
  });
}());
</script>
</body>
</html>"""


async def _dashboard_login_get(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if await check_dashboard_auth(request):
        raise aiohttp_web.HTTPFound("/dashboard")
    return aiohttp_web.Response(text=_LOGIN_PAGE_HTML, content_type="text/html")


async def _dashboard_login_post(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text="CSRF check failed")
    ip = get_client_ip(request)
    blocked, wait = login_limiter.is_limited(ip)
    if blocked:
        return aiohttp_web.Response(
            text=_RATE_LIMIT_HTML.format(seconds=wait),
            content_type="text/html",
            status=429,
        )
    data = await request.post()
    token = str(data.get("token", ""))
    if verify_dashboard_token(token):
        redis = request.app.get("redis")
        if redis is None:
            return aiohttp_web.Response(status=503, text="Session storage unavailable")
        sid = await create_dashboard_session(redis)
        response = aiohttp_web.HTTPFound("/dashboard")
        response.set_cookie(
            DASH_SESSION_COOKIE, sid,
            max_age=DASH_SESSION_TTL,
            httponly=True,
            samesite="Strict",
            secure=is_https_request(request),
            path="/",
        )
        raise response
    login_limiter.record(ip)
    blocked, wait = login_limiter.is_limited(ip)
    if blocked:
        return aiohttp_web.Response(
            text=_RATE_LIMIT_HTML.format(seconds=wait),
            content_type="text/html",
            status=429,
        )
    raise aiohttp_web.HTTPFound("/dashboard/login?err=1")


async def _dashboard_logout(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text='{"error":"CSRF check failed"}', content_type="application/json")
    await revoke_dashboard_session(request)
    response = aiohttp_web.Response(text='{"ok":true}', content_type="application/json")
    response.del_cookie(DASH_SESSION_COOKIE, path="/")
    return response


async def _ws_handler(request: aiohttp_web.Request) -> aiohttp_web.WebSocketResponse:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    if not check_csrf(request):
        return aiohttp_web.Response(status=403)
    ws = aiohttp_web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    from core import sc_downloader as _scd
    try:
        while not ws.closed:
            s = await db.get_dashboard_stats()
            b = await db.get_batch_live_data()
            sc_raw = _scd.get_active_proxy() or ""
            yt_raw = _scd.get_yt_active_proxy() or ""
            p = {
                "sc": mask_proxy_url(sc_raw) if sc_raw else None,
                "yt": mask_proxy_url(yt_raw) if yt_raw else None,
            }
            try:
                await ws.send_json({"stats": s, "batch": b, "proxies": p})
            except Exception:
                break
            await asyncio.sleep(5)
    finally:
        if not ws.closed:
            await ws.close()
    return ws


async def _api_stats(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    data = await db.get_dashboard_stats()
    return aiohttp_web.Response(text=json.dumps(data), content_type="application/json")


async def _api_cache(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    data = await db.get_cache_stats()
    return aiohttp_web.Response(text=json.dumps(data, default=str), content_type="application/json")


async def _api_events(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    try:
        limit  = min(int(request.query.get("limit", 50)), 200)
        offset = max(int(request.query.get("offset", 0)), 0)
    except ValueError:
        limit, offset = 50, 0
    source   = request.query.get("source", "")
    username = request.query.get("username", "").strip()
    data = await db.get_events_dashboard(limit, source, offset, username)
    return aiohttp_web.Response(text=json.dumps(data), content_type="application/json")


async def _api_chart(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    source = request.query.get("source", "sc")
    try:
        days = max(1, min(int(request.query.get("days", 7)), 30))
    except ValueError:
        days = 7
    data = await db.get_chart_data(source, days)
    return aiohttp_web.Response(text=json.dumps(data), content_type="application/json")


async def _health(request: aiohttp_web.Request) -> aiohttp_web.Response:
    return aiohttp_web.Response(text="ok")


async def _api_batch_live(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    data = await db.get_batch_live_data()
    return aiohttp_web.Response(text=json.dumps(data), content_type="application/json")


async def _api_users(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    data = await db.get_users_dashboard()
    return aiohttp_web.Response(text=json.dumps(data, default=str), content_type="application/json")


async def _api_renames(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    try:
        limit  = min(int(request.query.get("limit", 30)), 100)
        offset = max(int(request.query.get("offset", 0)), 0)
    except ValueError:
        limit, offset = 30, 0
    data = await db.get_renames_dashboard(limit, offset)
    return aiohttp_web.Response(text=json.dumps(data, default=str), content_type="application/json")


_SPOTIFY_CALLBACK_HTML_OK = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Spotify</title></head>
<body style="font-family:sans-serif;text-align:center;padding:60px">
<h2>Авторизация успешна. Вы можете вернуться в Telegram.</h2>
</body></html>"""

_SPOTIFY_CALLBACK_HTML_ERR = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Spotify</title></head>
<body style="font-family:sans-serif;text-align:center;padding:60px">
<h2>❌ Авторизация отменена.</h2>
<p>Вернись в Telegram и попробуй снова.</p>
</body></html>"""


def _make_spotify_callback(bot: Bot):
    async def handler(request: aiohttp_web.Request) -> aiohttp_web.Response:
        code = request.query.get("code")
        error = request.query.get("error")
        state = request.query.get("state", "")
        user_id = await consume_spotify_oauth_state(request.app.get("redis"), state)
        if not user_id:
            return aiohttp_web.Response(text="Bad or expired OAuth state", status=400)

        if error or not code:
            try:
                await bot.send_message(user_id, "❌ Авторизация Spotify отменена.")
            except Exception:
                pass
            return aiohttp_web.Response(text=_SPOTIFY_CALLBACK_HTML_ERR, content_type="text/html")

        _pending_spotify_codes[user_id] = code
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎵 Загрузить лайки", callback_data="spotify:load_liked_auto")],
            [InlineKeyboardButton(text="← Назад", callback_data="spotify:to_menu")],
        ])
        try:
            sent = await bot.send_message(
                user_id,
                "✅ <b>Авторизация прошла успешно!</b>\n\nНажми кнопку для загрузки лайков.",
                parse_mode="HTML",
                reply_markup=kb,
            )
            set_active_msg(user_id, sent.message_id)
        except Exception as e:
            log.warning("Failed to notify user %d after Spotify OAuth: %s", user_id, e)

        return aiohttp_web.Response(text=_SPOTIFY_CALLBACK_HTML_OK, content_type="text/html")

    return handler


_SC_PROXY_REDIS_KEY = "sc:proxies"

_PROXY_SCHEMES = ("http://", "https://", "socks4://", "socks5://")


def _normalize_proxy_url(raw: str) -> str | None:
    """Normalize a free-form proxy string to a valid scheme://... URL.

    Accepts:
      - Already valid:   http://user:pass@host:port, socks5://host:port, …
      - Missing slashes: socks5:host:port  →  socks5://host:port
      - No scheme:       host:port         →  http://host:port
                         user:pass@host:port →  http://user:pass@host:port
    Returns None if the string cannot be interpreted as a proxy URL.
    """
    url = raw.strip()
    if not url:
        return None

    # Already has a recognised scheme
    if any(url.startswith(s) for s in _PROXY_SCHEMES):
        parsed = urlparse(url)
        return url if parsed.hostname else None

    # Scheme present but missing the double-slash (e.g. socks5:host:1080)
    for scheme in ("socks5", "socks4", "https", "http"):
        if url.lower().startswith(scheme + ":") and not url.startswith(scheme + "://"):
            candidate = f"{scheme}://{url[len(scheme) + 1:]}"
            parsed = urlparse(candidate)
            return candidate if parsed.hostname else None

    # No scheme: bare host:port or user:pass@host:port
    # Require at least one colon or an @-sign so we don't accept random strings
    if ":" in url or "@" in url:
        candidate = f"http://{url}"
        parsed = urlparse(candidate)
        return candidate if parsed.hostname else None

    return None


async def _test_proxy_url(proxy_url: str) -> tuple[bool, str]:
    """Test a proxy by fetching api.ipify.org through it. Returns (ok, detail)."""
    import aiohttp
    from urllib.parse import urlparse
    safe, reason = await is_safe_proxy_url(proxy_url)
    if not safe:
        return False, reason
    try:
        if proxy_url.lower().startswith("socks"):
            from aiohttp_socks import ProxyConnector
            connector = ProxyConnector.from_url(proxy_url)
            async with aiohttp.ClientSession(connector=connector) as s:
                async with s.get("https://api.ipify.org", timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status == 200:
                        return True, f"OK — exit IP: {(await resp.text()).strip()}"
                    return False, f"HTTP {resp.status}"
        else:
            # aiohttp does NOT auto-extract credentials from proxy URL — pass them separately
            parsed = urlparse(proxy_url)
            proxy_auth = None
            if parsed.username:
                proxy_auth = aiohttp.BasicAuth(parsed.username, parsed.password or "")
                clean_url = f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
            else:
                clean_url = proxy_url
            async with aiohttp.ClientSession() as s:
                async with s.get(
                    "https://api.ipify.org",
                    proxy=clean_url,
                    proxy_auth=proxy_auth,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status == 200:
                        return True, f"OK — exit IP: {(await resp.text()).strip()}"
                    return False, f"HTTP {resp.status}"
    except Exception as e:
        return False, str(e)[:120]


def _proxy_short_label(url: str) -> str:
    """Extract host:port from proxy URL for display."""
    from urllib.parse import urlparse
    try:
        p = urlparse(url)
        return f"{p.hostname}:{p.port}" if p.port else (p.hostname or url[:30])
    except Exception:
        return url[:30]


async def _load_proxies_from_redis(redis) -> list[dict]:
    raw = await redis.get(_SC_PROXY_REDIS_KEY)
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    return []


async def _save_proxies_to_redis(redis, proxies: list[dict]) -> None:
    await redis.set(_SC_PROXY_REDIS_KEY, json.dumps(proxies))


async def _init_sc_proxies(redis) -> None:
    """Seed Redis proxy list from SC_PROXIES env if Redis list is empty, then load into runtime."""
    from bot.handlers import common as hcommon
    proxies = await _load_proxies_from_redis(redis)
    if not proxies and settings.SC_PROXIES:
        # First run: import env proxies into Redis
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        proxies = [
            {"url": p.strip(), "added_at": now, "last_test_at": None,
             "last_test_ok": None, "last_test_detail": None}
            for p in settings.SC_PROXIES.split(",") if p.strip()
        ]
        await _save_proxies_to_redis(redis, proxies)
        log.info("SC proxies: seeded %d proxies from env into Redis", len(proxies))
    # Apply to runtime
    urls = [p["url"] for p in proxies]
    hcommon._sc_proxies[:] = urls
    log.info("SC proxies loaded: %d proxies", len(urls))


async def _check_sc_cookies_task(bot: Bot) -> None:
    """Check SC cookie validity at startup and every 24 h. Alert admin if cookies look expired."""
    from core import sc_downloader
    from core.sc_downloader import SCBanError
    import http.cookiejar

    if not settings.SC_COOKIE_FILE or not settings.ADMIN_ID:
        return

    # Small delay so bot is fully running before the check
    await asyncio.sleep(15)

    while True:
        try:
            # Step 1: parse cookie file
            jar = http.cookiejar.MozillaCookieJar()
            jar.load(settings.SC_COOKIE_FILE, ignore_discard=True, ignore_expires=True)
            oauth_cookies = [c for c in jar if c.name == "oauth_token"]
            if not oauth_cookies:
                await bot.send_message(
                    settings.ADMIN_ID,
                    "⚠️ <b>SC cookies: oauth_token не найден</b>\n\n"
                    f"Файл <code>{settings.SC_COOKIE_FILE}</code> загружен, но cookie "
                    f"<code>oauth_token</code> отсутствует.\n"
                    "Скорее всего куки устарели — нужно обновить.",
                    parse_mode="HTML",
                )
                log.warning("SC cookie healthcheck: oauth_token missing")
            else:
                # Step 2: test actual search
                try:
                    results = await sc_downloader.search("billie eilish", max_results=5)
                    if results:
                        log.info("SC cookie healthcheck: OK")
                    else:
                        # No results might mean cookies are expired (SC blocks scraping)
                        log.warning("SC cookie healthcheck: search returned empty — cookies might be stale")
                        await bot.send_message(
                            settings.ADMIN_ID,
                            "⚠️ <b>SC cookies: тест-поиск вернул пустой результат</b>\n\n"
                            "Возможно куки устарели — SoundCloud не возвращает результаты.\n"
                            "Рекомендуется обновить <code>sc_cookies.txt</code>.",
                            parse_mode="HTML",
                        )
                except SCBanError:
                    log.info("SC cookie healthcheck: IP ban detected, skipping cookie alert")
                except Exception as e:
                    log.warning("SC cookie healthcheck search error: %s", e)
        except FileNotFoundError:
            log.warning("SC cookie healthcheck: file not found: %s", settings.SC_COOKIE_FILE)
            try:
                await bot.send_message(
                    settings.ADMIN_ID,
                    f"⚠️ <b>SC cookies: файл не найден</b>\n\n"
                    f"<code>{settings.SC_COOKIE_FILE}</code> не существует.",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        except Exception as e:
            log.warning("SC cookie healthcheck failed: %s", e)

        await asyncio.sleep(86400)  # repeat every 24 h


# ── Proxy API handlers ────────────────────────────────────────────────────────

async def _api_network_status(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    from bot.handlers import common as hcommon
    status = dict(hcommon.get_network_status())
    if status.get("active_proxy"):
        status["active_proxy"] = mask_proxy_url(status["active_proxy"])
    if status.get("yt_active_proxy"):
        status["yt_active_proxy"] = mask_proxy_url(status["yt_active_proxy"])
    return aiohttp_web.Response(
        text=json.dumps(status),
        content_type="application/json",
    )


async def _api_proxies_get(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    redis = request.app["redis"]
    from bot.handlers import common as hcommon
    proxies = await _load_proxies_from_redis(redis)
    active_sc_url = hcommon._sc_proxies[hcommon._sc_proxy_index] if (
        0 <= hcommon._sc_proxy_index < len(hcommon._sc_proxies)
    ) else None
    active_yt_url = hcommon._sc_proxies[hcommon._yt_proxy_index] if (
        0 <= hcommon._yt_proxy_index < len(hcommon._sc_proxies)
    ) else None
    result = []
    for i, p in enumerate(proxies):
        result.append({
            **p,
            "url": mask_proxy_url(p["url"]),
            "active": p["url"] == active_sc_url,
            "active_sc": p["url"] == active_sc_url,
            "active_yt": p["url"] == active_yt_url,
            "index": i,
        })
    return aiohttp_web.Response(text=json.dumps(result), content_type="application/json")


async def _api_proxies_add(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text='{"error":"CSRF check failed"}', content_type="application/json")
    try:
        body = await request.json()
        url = (body.get("url") or "").strip()
    except Exception:
        return aiohttp_web.Response(status=400, text="Invalid JSON")

    url = _normalize_proxy_url(url) or ""
    if not url:
        return aiohttp_web.Response(status=422, text="Invalid proxy URL")
    safe, reason = await is_safe_proxy_url(url)
    if not safe:
        return aiohttp_web.Response(status=422, text=reason)

    redis = request.app["redis"]
    bot: Bot = request.app["bot"]
    from bot.handlers import common as hcommon

    proxies = await _load_proxies_from_redis(redis)
    if any(p["url"] == url for p in proxies):
        return aiohttp_web.Response(status=409, text="Proxy already exists")

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    entry = {"url": url, "added_at": now, "last_test_at": None,
             "last_test_ok": None, "last_test_detail": None}
    proxies.append(entry)
    await _save_proxies_to_redis(redis, proxies)

    # Update runtime list
    hcommon._sc_proxies.append(url)
    masked = mask_proxy_url(url)
    log.info("SC proxy added via dashboard: %s", masked)

    # Notify admin
    try:
        await bot.send_message(
            settings.ADMIN_ID,
            f"🔌 <b>Новый SC прокси добавлен через дашборд</b>\n\n"
            f"<code>{masked}</code>\n"
            f"Метка: <b>{_proxy_short_label(url)}</b>",
            parse_mode="HTML",
        )
    except Exception as e:
        log.warning("Failed to notify admin about new proxy: %s", e)

    return aiohttp_web.Response(
        text=json.dumps({**entry, "url": masked}),
        content_type="application/json",
        status=201,
    )


async def _api_proxies_delete(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text='{"error":"CSRF check failed"}', content_type="application/json")
    try:
        idx = int(request.match_info["idx"])
    except (KeyError, ValueError):
        return aiohttp_web.Response(status=400, text="Invalid index")

    redis = request.app["redis"]
    from bot.handlers import common as hcommon
    from core import sc_downloader

    proxies = await _load_proxies_from_redis(redis)
    if idx < 0 or idx >= len(proxies):
        return aiohttp_web.Response(status=404, text="Proxy not found")

    removed = proxies.pop(idx)
    await _save_proxies_to_redis(redis, proxies)

    # Rebuild runtime list and reset active proxy to avoid stale index
    hcommon._sc_proxies[:] = [p["url"] for p in proxies]
    hcommon._sc_proxy_index = -1
    sc_downloader.set_active_proxy("")
    hcommon.cancel_recovery_check()
    masked = mask_proxy_url(removed["url"])
    log.info("SC proxy removed via dashboard: %s", masked)

    return aiohttp_web.Response(text=json.dumps({"removed": masked}), content_type="application/json")


async def _api_proxies_test(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text='{"error":"CSRF check failed"}', content_type="application/json")
    try:
        idx = int(request.match_info["idx"])
    except (KeyError, ValueError):
        return aiohttp_web.Response(status=400, text="Invalid index")

    redis = request.app["redis"]
    proxies = await _load_proxies_from_redis(redis)
    if idx < 0 or idx >= len(proxies):
        return aiohttp_web.Response(status=404, text="Proxy not found")

    url = proxies[idx]["url"]
    ok, detail = await _test_proxy_url(url)

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    proxies[idx]["last_test_at"] = now
    proxies[idx]["last_test_ok"] = ok
    proxies[idx]["last_test_detail"] = detail
    await _save_proxies_to_redis(redis, proxies)

    log.info("SC proxy test [%d] %s: ok=%s detail=%s", idx, mask_proxy_url(url), ok, detail)
    return aiohttp_web.Response(
        text=json.dumps({"ok": ok, "detail": detail}),
        content_type="application/json",
    )


# ── Moderation API — Bans ─────────────────────────────────────────────────

async def _api_bans_get(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    data = await db.get_banned_users()
    return aiohttp_web.Response(
        text=json.dumps(data, default=str), content_type="application/json"
    )


async def _api_bans_add(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text='{"error":"CSRF check failed"}', content_type="application/json")
    try:
        body     = await request.json()
        username = (body.get("username") or "").strip().lstrip("@") or None
        reason   = (body.get("reason") or "").strip() or None
        try:
            user_id = int(body.get("user_id") or 0)
        except (ValueError, TypeError):
            user_id = 0
    except Exception:
        return aiohttp_web.Response(status=400, text="Invalid JSON")

    if user_id <= 0:
        if not username:
            return aiohttp_web.Response(status=422, text="Укажите user_id или username")
        resolved = await db.resolve_user_id_by_username(username)
        if not resolved:
            return aiohttp_web.Response(
                status=404,
                text=f"Пользователь @{username} не найден в базе. Используйте числовой ID.",
            )
        user_id = resolved

    await db.ban_user(user_id, username, reason)
    log.info("Dashboard: banned user %d (@%s)", user_id, username)
    return aiohttp_web.Response(
        text=json.dumps({"user_id": user_id, "username": username, "reason": reason}),
        content_type="application/json", status=201,
    )


async def _api_bans_delete(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text='{"error":"CSRF check failed"}', content_type="application/json")
    try:
        user_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return aiohttp_web.Response(status=400, text="Invalid user_id")
    await db.unban_user(user_id)
    log.info("Dashboard: unbanned user %d", user_id)
    return aiohttp_web.Response(
        text=json.dumps({"unbanned": user_id}), content_type="application/json"
    )


# ── Moderation API — Batch Whitelist ──────────────────────────────────────

async def _api_batch_wl_get(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    data = await db.get_batch_whitelist()
    return aiohttp_web.Response(
        text=json.dumps(data, default=str), content_type="application/json"
    )


async def _api_batch_wl_add(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text='{"error":"CSRF check failed"}', content_type="application/json")
    try:
        body     = await request.json()
        username = (body.get("username") or "").strip().lstrip("@") or None
        try:
            user_id = int(body.get("user_id") or 0)
        except (ValueError, TypeError):
            user_id = 0
    except Exception:
        return aiohttp_web.Response(status=400, text="Invalid JSON")

    if user_id <= 0:
        if not username:
            return aiohttp_web.Response(status=422, text="Укажите username")
        resolved = await db.resolve_user_id_by_username(username)
        if not resolved:
            return aiohttp_web.Response(
                status=404,
                text=f"Пользователь @{username} не найден в базе. Сначала пользователь должен написать боту.",
            )
        user_id = resolved

    await db.add_batch_whitelist(user_id, username)
    log.info("Dashboard: added batch whitelist user %d (@%s)", user_id, username)
    return aiohttp_web.Response(
        text=json.dumps({"user_id": user_id, "username": username}),
        content_type="application/json", status=201,
    )


async def _api_batch_wl_delete(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text='{"error":"CSRF check failed"}', content_type="application/json")
    try:
        user_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return aiohttp_web.Response(status=400, text="Invalid user_id")
    await db.remove_batch_whitelist(user_id)
    log.info("Dashboard: removed batch whitelist user %d", user_id)
    return aiohttp_web.Response(
        text=json.dumps({"removed": user_id}), content_type="application/json"
    )


# ── Moderation API — Batch Access Requests ────────────────────────────────

async def _api_batch_requests_get(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    data = await db.get_pending_requests()
    return aiohttp_web.Response(
        text=json.dumps(data, default=str), content_type="application/json"
    )


async def _api_batch_requests_resolve(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text='{"error":"CSRF check failed"}', content_type="application/json")
    action = request.match_info.get("action", "")
    if action not in ("approve", "reject"):
        return aiohttp_web.Response(status=400, text="action must be approve or reject")
    try:
        req_id = int(request.match_info["req_id"])
    except (KeyError, ValueError):
        return aiohttp_web.Response(status=400, text="Invalid req_id")

    req = await db.get_request_by_id(req_id)
    if not req:
        return aiohttp_web.Response(status=404, text="Request not found")
    if req["status"] != "pending":
        return aiohttp_web.Response(status=409, text="Request already resolved")

    status = "approved" if action == "approve" else "rejected"
    await db.resolve_batch_request(req_id, status)

    bot: Bot = request.app["bot"]
    name = f"@{req['username']}" if req.get("username") else f"ID {req['user_id']}"

    if action == "approve":
        await db.add_batch_whitelist(req["user_id"], req.get("username"))
        try:
            await bot.send_message(
                req["user_id"],
                "✅ Твой запрос на batch-скачивание <b>одобрен</b>! Можешь начинать.",
                parse_mode="HTML",
            )
        except Exception as e:
            log.warning("Failed to notify user %d on approve: %s", req["user_id"], e)
    else:
        try:
            await bot.send_message(
                req["user_id"],
                "❌ Твой запрос на batch-скачивание был <b>отклонён</b>.",
                parse_mode="HTML",
            )
        except Exception as e:
            log.warning("Failed to notify user %d on reject: %s", req["user_id"], e)

    log.info("Dashboard: batch request %d %sd — user %s", req_id, action, name)
    return aiohttp_web.Response(
        text=json.dumps({"request_id": req_id, "status": status, "user": name}),
        content_type="application/json",
    )

# Cookie API handlers

def _json_cookies_to_netscape(raw: str) -> str:
    """Convert JSON cookie array (browser extension export) to Netscape HTTP Cookie File format."""
    import json as _json
    data = _json.loads(raw)
    if not isinstance(data, list):
        data = [data]
    lines = ["# Netscape HTTP Cookie File", ""]
    for c in data:
        domain = c.get("domain", "")
        flag = "TRUE" if domain.startswith(".") else "FALSE"
        path = c.get("path", "/")
        secure = "TRUE" if c.get("secure", False) else "FALSE"
        expiry = int(c.get("expirationDate", c.get("expires", 0)) or 0)
        name = c.get("name", "")
        value = c.get("value", "")
        lines.append(f"{domain}\t{flag}\t{path}\t{secure}\t{expiry}\t{name}\t{value}")
    return "\n".join(lines) + "\n"


async def _api_cookies_get(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    result = {}
    for key, path in [("sc", settings.SC_COOKIE_FILE), ("yt", settings.YT_COOKIE_FILE)]:
        if not path:
            result[key] = {"path": None, "content": None, "mtime": None, "error": "Not configured"}
            continue
        try:
            mtime = None
            content_text = ""
            if os.path.exists(path):
                mtime = datetime.fromtimestamp(
                    os.path.getmtime(path), tz=timezone.utc
                ).isoformat(timespec="seconds")
                content_text = await asyncio.to_thread(_read_text_file, path)
            result[key] = {"path": path, "content": content_text, "mtime": mtime}
        except Exception as e:
            result[key] = {"path": path, "content": None, "mtime": None, "error": str(e)[:120]}
    return aiohttp_web.Response(text=json.dumps(result), content_type="application/json")


def _write_text_file(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(content)


async def _api_cookies_post(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text='{"error":"CSRF check failed"}', content_type="application/json")
    source = request.match_info["source"]
    if source not in ("sc", "yt"):
        return aiohttp_web.Response(status=404)
    path = settings.SC_COOKIE_FILE if source == "sc" else settings.YT_COOKIE_FILE
    if not path:
        return aiohttp_web.Response(status=422, text=f"{source.upper()}_COOKIE_FILE is not configured")
    try:
        body = await request.json()
        new_content = body.get("content", "")
    except Exception:
        return aiohttp_web.Response(status=400, text="Invalid JSON")
    # Auto-convert JSON cookie arrays (browser extension exports) to Netscape format
    stripped = new_content.strip()
    converted = False
    if stripped.startswith("[") or stripped.startswith("{"):
        try:
            new_content = _json_cookies_to_netscape(stripped)
            converted = True
            log.info("Cookie file: JSON format detected, auto-converted to Netscape: source=%s", source)
        except Exception as e:
            return aiohttp_web.Response(status=400, text=f"Failed to parse JSON cookies: {e}")
    try:
        await asyncio.to_thread(_write_text_file, path, new_content)
        mtime = datetime.fromtimestamp(
            os.path.getmtime(path), tz=timezone.utc
        ).isoformat(timespec="seconds")
        log.info("Cookie file updated via dashboard: source=%s path=%s converted_from_json=%s", source, path, converted)
    except Exception as e:
        return aiohttp_web.Response(status=500, text=f"Failed to write cookie file: {e}")
    return aiohttp_web.Response(
        text=json.dumps({"ok": True, "path": path, "mtime": mtime, "converted_from_json": converted}),
        content_type="application/json",
    )



# ── Mini App player ──────────────────────────────────────────────────────

async def _miniapp_handler(request: aiohttp_web.Request) -> aiohttp_web.Response:
    """Serve the Mini App SPA index.html."""
    index = os.path.join(_MINIAPP_DIR, "index.html")
    if not os.path.exists(index):
        return aiohttp_web.Response(text="Mini App not built yet", status=404)
    html = await asyncio.to_thread(_read_text_file, index)
    return aiohttp_web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


async def _api_player_session(request: aiohttp_web.Request) -> aiohttp_web.Response:
    """Exchange Telegram initData header for an HttpOnly player_session cookie."""
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    redis = request.app.get("redis")
    if redis is None:
        return aiohttp_web.Response(status=503, text='{"error":"storage_unavailable"}', content_type="application/json")
    sid = await create_player_session(redis, user_id)
    https = is_https_request(request)
    resp = aiohttp_web.Response(text='{"ok":true}', content_type="application/json")
    resp.set_cookie(
        PLAYER_SESSION_COOKIE, sid,
        max_age=PLAYER_SESSION_TTL,
        httponly=True,
        secure=https,
        samesite="None" if https else "Lax",
        path="/",
    )
    return resp


async def _api_player_tracks(request: aiohttp_web.Request) -> aiohttp_web.Response:
    """Return track history for the authenticated Mini App user."""
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    try:
        limit = min(int(request.query.get("limit", 500)), 1000)
    except ValueError:
        limit = 500
    tracks = await db.get_user_track_history(user_id, limit)
    return aiohttp_web.Response(
        text=json.dumps(tracks), content_type="application/json"
    )


def _mime_from_path(path: str) -> str:
    """Detect audio MIME type from file extension."""
    ext = os.path.splitext(path)[1].lower()
    return {
        ".ogg": "audio/ogg",
        ".oga": "audio/ogg",
        ".opus": "audio/ogg; codecs=opus",
        ".mp3": "audio/mpeg",
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
        ".flac": "audio/flac",
        ".wav": "audio/wav",
        ".webm": "audio/webm",
    }.get(ext, "audio/mpeg")


def _proxy_stream_headers(upstream_headers: "dict", fallback_mime: str, range_header: str) -> dict:
    """Build response headers for a proxied stream, preserving 206 semantics."""
    ct = upstream_headers.get("Content-Type", fallback_mime)
    headers: dict = {
        "Content-Type": ct,
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
    }
    for h in ("Content-Length", "Content-Range"):
        if h in upstream_headers:
            headers[h] = upstream_headers[h]
    return headers


async def _bg_upload_to_minio(file_id: str, bot: "Bot", local_path: str | None = None) -> None:
    """Upload track to MinIO and persist object_key so subsequent streams skip Telegram entirely.

    If local_path is given and exists on disk, uploads directly.
    Otherwise re-downloads from Telegram into a temp file (works with local bot API cache).
    """
    if file_id in _minio_uploading:
        return
    _minio_uploading.add(file_id)
    import tempfile as _tmpmod
    import os as _bos
    from utils import s3 as _s3
    from utils import db as _db
    _tmp_path: str | None = None
    try:
        if await _db.get_object_key(file_id):
            return  # already cached; another concurrent request beat us
        path_to_upload = local_path if (local_path and _bos.path.exists(local_path)) else None
        if path_to_upload is None:
            tg_file = await bot.get_file(file_id)
            with _tmpmod.NamedTemporaryFile(suffix=".mp3", delete=False) as _tmp:
                _tmp_path = _tmp.name
            await bot.download_file(tg_file.file_path, destination=_tmp_path)
            path_to_upload = _tmp_path
        key = await _s3.upload_if_needed(path_to_upload)
        await _db.save_object_key(file_id, key)
        log.info("bg_upload_to_minio: cached file_id=...%s key=%s", file_id[-8:], key)
    except Exception as _e:
        log.warning("bg_upload_to_minio failed file_id=...%s: %s", file_id[-8:], _e)
    finally:
        _minio_uploading.discard(file_id)
        if _tmp_path:
            try:
                _bos.unlink(_tmp_path)
            except Exception:
                pass


async def _api_player_stream(request: aiohttp_web.Request) -> aiohttp_web.StreamResponse:
    """Stream audio file by file_id. Resolves via MinIO, Local Bot API, or Telegram CDN.
    Supports HTTP Range requests (required by Safari/WebKit on iOS).
    """
    user_id, err = await authenticate_player_request(request, allow_query_tma=True, media=True)
    if err is not None:
        return err

    file_id = request.match_info["file_id"]
    if not await db.user_owns_file(user_id, file_id):
        return aiohttp_web.Response(status=403, text='{"error":"forbidden"}', content_type="application/json")

    # Fast path: stream directly from MinIO if object_key exists
    _stream_resp: aiohttp_web.StreamResponse | None = None
    try:
        from botocore.exceptions import ClientError as _S3ClientError
        from utils.db import get_object_key as _get_obj_key
        from utils import s3 as _s3
        _obj_key = await _get_obj_key(file_id)
        if _obj_key:
            _range = request.headers.get("Range", "")
            _get_kwargs = {"Bucket": _s3.settings.MINIO_BUCKET, "Key": _obj_key}
            if _range:
                _get_kwargs["Range"] = _range
            try:
                _s3_resp = await asyncio.to_thread(_s3._client().get_object, **_get_kwargs)
            except _S3ClientError as _ce:
                code = str(_ce.response.get("Error", {}).get("Code", ""))
                http_code = _ce.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if code == "InvalidRange" or http_code == 416:
                    return aiohttp_web.Response(status=416)
                raise
            _body = _s3_resp["Body"]
            try:
                _status = 206 if ("ContentRange" in _s3_resp or _range) else 200
                _hdrs = {
                    "Content-Type": _s3_resp.get("ContentType") or "audio/mpeg",
                    "Accept-Ranges": "bytes",
                    "Cache-Control": "no-cache",
                }
                if "ContentRange" in _s3_resp:
                    _hdrs["Content-Range"] = _s3_resp["ContentRange"]
                if "ContentLength" in _s3_resp:
                    _hdrs["Content-Length"] = str(_s3_resp["ContentLength"])
                _stream_resp = aiohttp_web.StreamResponse(status=_status, headers=_hdrs)
                await _stream_resp.prepare(request)
                while True:
                    _chunk = await asyncio.to_thread(_body.read, 65536)
                    if not _chunk:
                        break
                    await _stream_resp.write(_chunk)
                return _stream_resp
            except (ConnectionResetError, asyncio.CancelledError):
                return _stream_resp
            finally:
                try:
                    await asyncio.to_thread(_body.close)
                except Exception:
                    pass
    except Exception as _s3_err:
        if _stream_resp is not None and _stream_resp.prepared:
            # Client aborted mid-stream — never fall through to Telegram on an already-started response.
            return _stream_resp
        log.warning("MinIO stream failed for file_id=%s: %s — falling back", file_id, _s3_err)

    bot: Bot = request.app["bot"]
    range_header = request.headers.get("Range", "")

    import aiohttp as _aiohttp

    tg_file = None
    e = None
    log.info("DIAG stream request: file_id=%s range=%r", file_id, range_header)
    for _attempt in range(6):
        try:
            log.info("DIAG calling bot.get_file attempt %d/6: file_id=%s", _attempt + 1, file_id)
            tg_file = await bot.get_file(file_id)
            log.info("DIAG bot.get_file returned: file_path=%r file_size=%r", tg_file.file_path if tg_file else None, tg_file.file_size if tg_file else None)
            break
        except Exception as _ge:
            e = _ge
            if "temporarily unavailable" in str(_ge).lower() and "wrong file_id" not in str(_ge).lower() and _attempt < 5:
                log.info("player stream get_file temporarily unavailable, retry %d/5", _attempt + 1)
                await asyncio.sleep(2)
            else:
                log.warning("player stream get_file failed after %d attempts: %s", _attempt + 1, _ge)
                break
    # Recovery: if Local Bot API rejected the file_id as stale, forward the original
    # message to obtain a fresh file_id, update the DB, and retry.
    if tg_file is None and "wrong file_id" in str(e).lower():
        _recovery_user = user_id
        if _recovery_user:
            _msg_id = await db.get_track_message_id(_recovery_user, file_id)
            if _msg_id:
                log.info("file_id recovery: forwarding msg_id=%s user=%s", _msg_id, _recovery_user)
                try:
                    _fwd = await bot.forward_message(
                        chat_id=_recovery_user,
                        from_chat_id=_recovery_user,
                        message_id=_msg_id,
                    )
                    _audio_obj = _fwd.audio or _fwd.document or _fwd.voice or None
                    _new_fid = _audio_obj.file_id if _audio_obj else None
                    if _new_fid:
                        await db.update_track_file_id(_recovery_user, file_id, _new_fid)
                        file_id = _new_fid
                        log.info("file_id recovery: new file_id=%s, retrying get_file", file_id)
                        try:
                            tg_file = await bot.get_file(file_id)
                            log.info("file_id recovery: get_file OK file_path=%r", tg_file.file_path)
                        except Exception as _re:
                            log.warning("file_id recovery: get_file still failed: %s", _re)
                            tg_file = None
                    else:
                        log.warning("file_id recovery: forwarded message has no audio/document")
                    try:
                        await bot.delete_message(chat_id=_recovery_user, message_id=_fwd.message_id)
                    except Exception:
                        pass
                except Exception as _re:
                    log.warning("file_id recovery: forward failed: %s", _re)
            else:
                log.warning("file_id recovery: no message_id in DB for file_id=%s", file_id)
            # Both recovery paths failed — track is permanently gone; purge from DB
            if tg_file is None:
                await db.delete_track_from_history(_recovery_user, file_id)
                log.info("dead track purged from DB: user=%s file_id=%s", _recovery_user, file_id)
                return aiohttp_web.Response(status=410, text="Track permanently unavailable")

    if tg_file is None:
        # Fallback 1: cloud Telegram API getFile → CDN stream (local Bot API may not have file cached)
        try:
            req_headers = {"Range": range_header} if range_header else {}
            async with _aiohttp.ClientSession(timeout=_aiohttp.ClientTimeout(total=60)) as sess:
                async with sess.get(
                    f"https://api.telegram.org/bot{settings.BOT_TOKEN}/getFile?file_id={file_id}"
                ) as r:
                    if r.status == 200:
                        data = await r.json()
                        if data.get("ok") and data["result"].get("file_path"):
                            cloud_path = data["result"]["file_path"]
                            cdn_url = f"https://api.telegram.org/file/bot{settings.BOT_TOKEN}/{cloud_path}"
                            async with sess.get(cdn_url, headers=req_headers) as upstream:
                                if upstream.status in (200, 206):
                                    mime = _mime_from_path(cloud_path)
                                    resp = aiohttp_web.StreamResponse(
                                        status=upstream.status,
                                        headers=_proxy_stream_headers(upstream.headers, mime, range_header),
                                    )
                                    await resp.prepare(request)
                                    async for chunk in upstream.content.iter_chunked(65536):
                                        await resp.write(chunk)
                                    return resp
                                log.warning("player stream cloud CDN returned %s", upstream.status)
        except Exception as ce:
            log.warning("player stream cloud fallback failed: %s", ce)
        # Fallback 2: Pyrogram proxy for migrated tracks
        if user_id:
            msg_id = await db.get_track_message_id(user_id, file_id)
            proxy_url = f"http://127.0.0.1:8991/stream/{file_id}"
            if msg_id:
                proxy_url += f"?msg={msg_id}&chat={user_id}"
            try:
                req_headers = {"Range": range_header} if range_header else {}
                async with _aiohttp.ClientSession(timeout=_aiohttp.ClientTimeout(total=60)) as sess:
                    async with sess.get(proxy_url, headers=req_headers) as upstream:
                        ct = upstream.headers.get("Content-Type", "")
                        _cl = int(upstream.headers.get("Content-Length", "0") or "0")
                        log.info("player stream pyrogram proxy: status=%s ct=%r cl=%s", upstream.status, ct, _cl)
                        if upstream.status in (200, 206) and ct.startswith("audio/") and _cl > 0:
                            resp = aiohttp_web.StreamResponse(
                                status=upstream.status,
                                headers=_proxy_stream_headers(upstream.headers, ct, range_header),
                            )
                            await resp.prepare(request)
                            async for chunk in upstream.content.iter_chunked(65536):
                                await resp.write(chunk)
                            return resp
                        if _cl == 0:
                            log.warning("player stream pyrogram proxy: empty body (cl=0), skipping")
            except Exception as pe:
                log.warning("player stream pyrogram proxy failed: %s", pe)
        return aiohttp_web.Response(status=404)

    file_path = tg_file.file_path or ""
    log.info("player stream: file_id=%s file_path=%r local_api_url=%r", file_id, file_path, settings.LOCAL_API_URL)

    # Resolve relative Local Bot API path (e.g. "music/file_49.mp3") to absolute
    # via mounted tg-bot-api data volume — avoids CDN URL expiry and broken HTTP file serving.
    if file_path and not file_path.startswith("/"):
        _abs = f"/var/lib/telegram-bot-api/{settings.BOT_TOKEN}/{file_path}"
        _exists = os.path.exists(_abs)
        _readable = os.access(_abs, os.R_OK) if _exists else False
        log.info("player stream: abs_path=%r exists=%s readable=%s", _abs, _exists, _readable)
        if not _exists:
            # bot.get_file() triggers Local Bot API to download the file from Telegram cloud.
            # The file may not be on disk immediately — poll until it appears or timeout.
            _deadline = asyncio.get_event_loop().time() + 30.0
            log.info("player stream: cold-start wait begin for %r (30s timeout)", _abs)
            while asyncio.get_event_loop().time() < _deadline:
                await asyncio.sleep(0.5)
                if os.path.exists(_abs) and os.access(_abs, os.R_OK):
                    _exists = True
                    _readable = True
                    _sz = os.path.getsize(_abs) if os.path.exists(_abs) else -1
                    log.info("DIAG cold-start resolved: path=%r size_bytes=%d", _abs, _sz)
                    break
            if not _exists:
                log.warning("DIAG cold-start TIMEOUT: path=%r — file never appeared after 30s", _abs)
        if _exists:
            file_path = _abs

    # Local Bot API: absolute disk path
    # os.access check: tg-bot-api may create files with 640 perms (not readable by botuser)
    # → fall through to LOCAL_API_URL proxy which the tg-bot-api server can serve itself
    # Local Bot API with is_local=True returns absolute disk path.
    # Extract relative part so proxy/CDN URLs are built correctly.
    _rel_path = file_path
    if file_path.startswith("/"):
        _token_prefix = f"/var/lib/telegram-bot-api/{settings.BOT_TOKEN}/"
        if file_path.startswith(_token_prefix):
            _rel_path = file_path[len(_token_prefix):]
            log.info("player stream: rel_path=%r", _rel_path)

    if file_path.startswith("/") and os.path.exists(file_path) and os.access(file_path, os.R_OK):
        _spawn_bg_task(_bg_upload_to_minio(file_id, bot, file_path))
        import aiofiles
        mime = _mime_from_path(file_path)
        file_size = os.stat(file_path).st_size

        # Parse Range header for iOS Safari / WebKit
        if range_header and range_header.startswith("bytes="):
            range_spec = range_header[6:]
            start_str, _, end_str = range_spec.partition("-")
            try:
                start = int(start_str) if start_str else 0
                end = int(end_str) if end_str else file_size - 1
            except ValueError:
                return aiohttp_web.Response(status=416)
            end = min(end, file_size - 1)
            if start > end or start < 0:
                return aiohttp_web.Response(status=416)
            length = end - start + 1
            resp = aiohttp_web.StreamResponse(status=206, headers={
                "Content-Type": mime,
                "Content-Length": str(length),
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-cache",
            })
            await resp.prepare(request)
            async with aiofiles.open(file_path, "rb") as f:
                await f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = await f.read(min(65536, remaining))
                    if not chunk:
                        break
                    await resp.write(chunk)
                    remaining -= len(chunk)
            return resp

        resp = aiohttp_web.StreamResponse(headers={
            "Content-Type": mime,
            "Content-Length": str(file_size),
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-cache",
        })
        await resp.prepare(request)
        async with aiofiles.open(file_path, "rb") as f:
            while chunk := await f.read(65536):
                await resp.write(chunk)
        return resp

    # Local Bot API: relative path — proxy via local API HTTP server
    if settings.LOCAL_API_URL and file_path:
        local_url = f"{settings.LOCAL_API_URL}/file/bot{settings.BOT_TOKEN}/{_rel_path}"
        try:
            req_headers = {"Range": range_header} if range_header else {}
            async with _aiohttp.ClientSession(timeout=_aiohttp.ClientTimeout(total=60)) as sess:
                async with sess.get(local_url, headers=req_headers) as upstream:
                    if upstream.status in (200, 206):
                        mime = _mime_from_path(file_path)
                        resp = aiohttp_web.StreamResponse(
                            status=upstream.status,
                            headers=_proxy_stream_headers(upstream.headers, mime, range_header),
                        )
                        await resp.prepare(request)
                        async for chunk in upstream.content.iter_chunked(65536):
                            await resp.write(chunk)
                        _spawn_bg_task(_bg_upload_to_minio(file_id, bot))
                        return resp
        except Exception as e:
            log.warning("player stream local proxy failed: %s", e)

    # Regular Telegram CDN: proxy through server — fetch() in Web Audio API cannot
    # follow cross-origin 302 redirects (CORS: api.telegram.org has no ACAO header).
    cdn_url = f"https://api.telegram.org/file/bot{settings.BOT_TOKEN}/{_rel_path}"
    try:
        req_headers = {"Range": range_header} if range_header else {}
        async with _aiohttp.ClientSession(timeout=_aiohttp.ClientTimeout(total=60)) as sess:
            async with sess.get(cdn_url, headers=req_headers) as upstream:
                if upstream.status in (200, 206):
                    mime = _mime_from_path(file_path)
                    resp = aiohttp_web.StreamResponse(
                        status=upstream.status,
                        headers=_proxy_stream_headers(upstream.headers, mime, range_header),
                    )
                    await resp.prepare(request)
                    async for chunk in upstream.content.iter_chunked(65536):
                        await resp.write(chunk)
                    return resp
                log.warning("player stream CDN returned %s", upstream.status)
    except Exception as e:
        log.warning("player stream CDN proxy failed: %s", e)
    return aiohttp_web.Response(status=502)



async def _api_player_delete(request: aiohttp_web.Request) -> aiohttp_web.Response:
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    file_id = request.match_info['file_id']
    await db.delete_track_from_history(user_id, file_id)
    return aiohttp_web.Response(text='{"ok":true}', content_type='application/json')


async def _api_player_update_meta(request: aiohttp_web.Request) -> aiohttp_web.Response:
    """Update custom title, artist, or cover for a track in the Mini App player."""
    import uuid, pathlib, time as _time
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    file_id = request.match_info["file_id"]
    if not await db.user_owns_file(user_id, file_id):
        return aiohttp_web.Response(status=403, text='{"error":"forbidden"}', content_type="application/json")
    custom_title: str | None = None
    custom_artist: str | None = None
    custom_cover_path: str | None = None
    ts: int | None = None
    content_type = request.content_type or ""
    if "multipart" in content_type:
        covers_dir = pathlib.Path("/app/miniapp_dist/covers")
        covers_dir.mkdir(parents=True, exist_ok=True)
        reader = await request.multipart()
        async for part in reader:
            name = part.name or ""
            _MAX_FIELD = 500
            _MAX_COVER = 5 * 1024 * 1024  # 5 MB
            if name == "title":
                raw = await part.read(decode=True)
                custom_title = raw.decode("utf-8", errors="replace").strip()[:_MAX_FIELD] or None
            elif name == "artist":
                raw = await part.read(decode=True)
                custom_artist = raw.decode("utf-8", errors="replace").strip()[:_MAX_FIELD] or None
            elif name == "cover":
                data = await part.read(decode=False)
                if len(data) > _MAX_COVER:
                    log.warning("cover upload too large: %d bytes from user %s", len(data), user_id)
                    continue
                # Validate magic bytes: JPEG = FF D8 FF, PNG = 89 50 4E 47
                if not (data[:3] == b'\xff\xd8\xff' or data[:4] == b'\x89PNG'):
                    log.warning("cover upload rejected (invalid magic bytes) from user %s", user_id)
                    continue
                safe_fid = file_id[:20].replace("/", "_").replace("\\", "_").replace(".", "_")
                fname = f"{user_id}_{safe_fid}_{uuid.uuid4().hex[:8]}.jpg"
                await asyncio.to_thread((covers_dir / fname).write_bytes, data)
                custom_cover_path = fname
                ts = int(_time.time())
    else:
        try:
            body = await request.json()
        except Exception:
            body = {}
        _MAX_FIELD = 500
        v = body.get("title")
        if v is not None:
            custom_title = str(v).strip()[:_MAX_FIELD] or None
        v = body.get("artist")
        if v is not None:
            custom_artist = str(v).strip()[:_MAX_FIELD] or None
    await db.update_track_custom_meta(
        user_id, file_id,
        custom_title=custom_title,
        custom_artist=custom_artist,
        custom_cover_path=custom_cover_path,
    )
    result: dict = {"ok": True}
    if ts is not None:
        result["ts"] = ts
    return aiohttp_web.Response(text=json.dumps(result), content_type="application/json")


async def _api_player_thumb(request: aiohttp_web.Request) -> aiohttp_web.Response:
    """Proxy thumbnail image for a track by file_id (never leaks BOT_TOKEN via redirect)."""
    user_id, err = await authenticate_player_request(request, allow_query_tma=True, media=True)
    if err is not None:
        return err
    file_id = request.match_info["file_id"]
    # fid query param carries the audio file_id when thumb_id is used as the path segment
    audio_file_id = request.query.get("fid") or file_id

    owns_audio = await db.user_owns_file(user_id, audio_file_id)
    owns_file = owns_audio if file_id == audio_file_id else await db.user_owns_file(user_id, file_id)
    if not (owns_audio or owns_file):
        return aiohttp_web.Response(status=403, text='{"error":"forbidden"}', content_type="application/json")

    # Serve custom cover if the user uploaded one for this track
    _custom = await db.get_track_custom_cover(user_id, audio_file_id)
    if _custom:
        import pathlib as _pl
        _cf = _pl.Path("/app/miniapp_dist/covers") / _pl.Path(_custom).name
        if _cf.exists():
            cover_bytes = await asyncio.to_thread(_cf.read_bytes)
            return aiohttp_web.Response(
                body=cover_bytes,
                content_type="image/jpeg",
                headers={"Cache-Control": "no-store, no-cache"},
            )
        else:
            log.warning("Custom cover file missing on disk: %s (user=%s track=%s)", _cf, user_id, audio_file_id)

    bot: Bot = request.app["bot"]
    try:
        tg_file = await bot.get_file(file_id)
    except Exception as e:
        log.warning("player thumb get_file failed: %s", e)
        msg_id = await db.get_track_message_id(user_id, audio_file_id)
        proxy_url = f"http://127.0.0.1:8991/thumb/{file_id}"
        if msg_id:
            proxy_url += f"?msg={msg_id}&chat={user_id}"
        import aiohttp as _aiohttp
        try:
            async with _aiohttp.ClientSession(timeout=_aiohttp.ClientTimeout(total=30)) as sess:
                async with sess.get(proxy_url) as upstream:
                    if upstream.status == 200:
                        data = await upstream.read()
                        ct = upstream.headers.get("Content-Type", "image/jpeg")
                        return aiohttp_web.Response(body=data, content_type=ct,
                            headers={"Cache-Control": "public, max-age=86400"})
        except Exception as pe:
            log.warning("player thumb pyrogram proxy failed: %s", pe)
        return aiohttp_web.Response(status=404)
    file_path = tg_file.file_path or ""
    if file_path.startswith("/") and os.path.exists(file_path) and os.access(file_path, os.R_OK):
        import aiofiles
        async with aiofiles.open(file_path, "rb") as f:
            data = await f.read()
        return aiohttp_web.Response(body=data, content_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"})
    if settings.LOCAL_API_URL and file_path:
        local_url = f"{settings.LOCAL_API_URL}/file/bot{settings.BOT_TOKEN}/{file_path}"
        import aiohttp as _aiohttp
        try:
            async with _aiohttp.ClientSession(timeout=_aiohttp.ClientTimeout(total=30)) as sess:
                async with sess.get(local_url) as upstream:
                    if upstream.status == 200:
                        data = await upstream.read()
                        ct = upstream.headers.get("Content-Type", "image/jpeg")
                        return aiohttp_web.Response(body=data, content_type=ct,
                            headers={"Cache-Control": "public, max-age=86400"})
        except Exception as e:
            log.warning("player thumb proxy failed: %s", e)
    if file_path:
        cdn_url = f"https://api.telegram.org/file/bot{settings.BOT_TOKEN}/{file_path.lstrip('/')}"
        import aiohttp as _aiohttp
        try:
            async with _aiohttp.ClientSession(timeout=_aiohttp.ClientTimeout(sock_connect=10, sock_read=20)) as sess:
                async with sess.get(cdn_url) as upstream:
                    if upstream.status == 200:
                        data = await upstream.read()
                        ct = upstream.headers.get("Content-Type", "image/jpeg")
                        return aiohttp_web.Response(body=data, content_type=ct,
                            headers={"Cache-Control": "public, max-age=86400"})
        except Exception as e:
            log.warning("player thumb CDN proxy failed: %s", e)
    return aiohttp_web.Response(status=404)

# ── System API ────────────────────────────────────────────────────────────

async def _api_system(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)

    db_stats = await db.get_system_stats()

    redis = request.app.get("redis")
    redis_info: dict = {}
    if redis:
        try:
            info = await redis.info("memory")
            server_info = await redis.info("server")
            stats_info  = await redis.info("stats")
            keycount = await redis.dbsize()
            redis_info = {
                "used_memory_human": info.get("used_memory_human", "?"),
                "used_memory_peak_human": info.get("used_memory_peak_human", "?"),
                "uptime_in_seconds": server_info.get("uptime_in_seconds", 0),
                "redis_version": server_info.get("redis_version", "?"),
                "keyspace_hits":   stats_info.get("keyspace_hits", 0),
                "keyspace_misses": stats_info.get("keyspace_misses", 0),
                "total_keys": keycount,
            }
        except Exception as e:
            redis_info = {"error": str(e)[:120]}

    uptime_seconds = int(time.time() - _startup_time) if _startup_time else 0

    return aiohttp_web.Response(
        text=json.dumps({
            "db":     db_stats,
            "redis":  redis_info,
            "uptime_seconds": uptime_seconds,
        }, default=str),
        content_type="application/json",
    )


async def _daily_digest_task(bot: Bot) -> None:
    """Send a daily stats digest to admin at 09:00 MSK."""
    from zoneinfo import ZoneInfo
    MSK = ZoneInfo("Europe/Moscow")
    if not settings.ADMIN_ID:
        return
    while True:
        now = datetime.now(MSK)
        target = now.replace(hour=9, minute=0, second=0, microsecond=0)
        if now >= target:
            target = target + timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            s = await db.get_daily_digest_stats()
            if not s:
                continue
            date_str = datetime.now(MSK).strftime("%d.%m.%Y")
            top_lines = ""
            if s.get("top_users"):
                top_lines = "\n\n<b>Топ пользователей:</b>\n"
                for i, u in enumerate(s["top_users"], 1):
                    uname = f"@{u['username']}" if u["username"] else "?"
                    top_lines += f"  {i}. {uname} — {u['tracks']} треков\n"
            text = (
                f"📊 <b>Дайджест за {date_str}</b>\n\n"
                f"👤 Пользователей: <b>{s['users']}</b>\n"
                f"🎵 Скачано треков: <b>{s['tracks']}</b>\n"
                f"📦 Батч-сессий: <b>{s['batches']}</b>\n"
                f"📋 Экспортировано: <b>{s['exported']}</b>\n"
                f"❌ Ошибок: <b>{s['errors']}</b>"
                + top_lines
            )
            await bot.send_message(settings.ADMIN_ID, text, parse_mode="HTML")
        except Exception as e:
            log.warning("daily_digest_task failed: %s", e)


_AUDIO_EXTENSIONS = frozenset({".mp3", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".flac", ".wav", ".webm"})
_GC_MAX_AGE_SECONDS = 86400   # 24 h
_GC_INTERVAL_SECONDS = 21600  # 6 h


async def _audio_gc_task() -> None:
    """Delete Local Bot API audio files older than 24 h every 6 h to prevent disk exhaustion."""
    gc_root = f"/var/lib/telegram-bot-api/{settings.BOT_TOKEN}"
    await asyncio.sleep(300)  # wait 5 min after startup before first run
    while True:
        if not os.path.isdir(gc_root):
            log.info("audio_gc: root dir not found (%s) — skipping", gc_root)
            await asyncio.sleep(_GC_INTERVAL_SECONDS)
            continue
        now = time.time()
        deleted = 0
        freed = 0
        errors = 0
        try:
            for dirpath, _dirs, files in os.walk(gc_root):
                for fname in files:
                    if os.path.splitext(fname)[1].lower() not in _AUDIO_EXTENSIONS:
                        continue
                    fpath = os.path.join(dirpath, fname)
                    try:
                        st = os.stat(fpath)
                        age = now - st.st_mtime
                        if age > _GC_MAX_AGE_SECONDS:
                            freed += st.st_size
                            os.remove(fpath)
                            deleted += 1
                    except Exception as e:
                        log.warning("audio_gc: failed to remove %s: %s", fpath, e)
                        errors += 1
        except Exception as e:
            log.warning("audio_gc: walk error: %s", e)
        log.info("audio_gc: deleted=%d freed=%.1fMB errors=%d", deleted, freed / 1_048_576, errors)
        await asyncio.sleep(_GC_INTERVAL_SECONDS)


def _build_storage():
    """Connect to Redis for FSM storage. Raises on failure — no silent fallback."""
    import redis as redis_sync
    r = redis_sync.from_url(settings.REDIS_URL, socket_connect_timeout=2)
    r.ping()
    r.close()
    storage = RedisStorage.from_url(settings.REDIS_URL)
    log.info("FSM storage: Redis (%s)", settings.REDIS_URL)
    return storage


async def _miniapp_asset(req: aiohttp_web.Request) -> aiohttp_web.Response:
    fname = req.match_info["filename"]
    target = resolve_asset_path(os.path.join(_MINIAPP_DIR, "assets"), fname)
    if target is None:
        return aiohttp_web.Response(status=404)
    ct = "application/javascript" if fname.endswith(".js") else ("text/css" if fname.endswith(".css") else "application/octet-stream")
    data = await asyncio.to_thread(_read_bytes_file, str(target))
    return aiohttp_web.Response(
        body=data,
        content_type=ct,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


def _validate_webhook_config() -> None:
    if settings.WEBHOOK_URL and not settings.WEBHOOK_SECRET.strip():
        raise RuntimeError("WEBHOOK_SECRET must be set when WEBHOOK_URL is enabled")


async def main() -> None:
    global _startup_time
    _startup_time = time.time()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    _validate_webhook_config()

    if settings.POSTGRES_URL:
        try:
            await db.init_pool(settings.POSTGRES_URL)
        except Exception as e:
            log.error("Failed to connect to PostgreSQL: %s — event logging will be unavailable", e)
    else:
        log.warning("POSTGRES_URL not set — event logging disabled")

    session = AiohttpSession(
        api=TelegramAPIServer.from_base(settings.LOCAL_API_URL, is_local=True) if settings.LOCAL_API_URL else PRODUCTION,
        proxy=settings.SC_PROXY or None,
        timeout=600,  # 10 min — SC download via proxy can be slow
    )
    bot = Bot(token=settings.BOT_TOKEN, session=session)
    dp = Dispatcher(storage=_build_storage())
    dp.update.outer_middleware(DeduplicateUpdateMiddleware(settings.REDIS_URL))
    dp.message.middleware(BanMiddleware())
    dp.callback_query.middleware(BanMiddleware())
    dp.message.middleware(ThrottlingMiddleware(rate_limit=0.7))
    dp.callback_query.middleware(ThrottlingMiddleware(rate_limit=0.7))
    dp.callback_query.middleware(StaleButtonMiddleware())
    dp.callback_query.middleware(CallbackAnswerMiddleware())
    dp.include_router(router)

    await bot.set_my_commands([
        BotCommand(command="start", description="Как пользоваться без меню"),
        BotCommand(command="faq", description="FAQ и обратная связь"),
        BotCommand(command="mystats", description="Моя статистика"),
    ])
    # Shared async Redis client (proxy manager + other dashboard APIs)
    import redis.asyncio as aioredis
    _redis = aioredis.from_url(settings.REDIS_URL, decode_responses=True)

    # Initialise SC proxy list from Redis (seeds from env SC_PROXIES on first run)
    await _init_sc_proxies(_redis)

    # Initialize MinIO bucket + CORS
    from utils import s3 as _s3_startup
    await _s3_startup.setup()

    runner: aiohttp_web.AppRunner | None = None
    need_server = bool(
        (settings.SPOTIFY_CLIENT_ID and settings.SPOTIFY_CALLBACK_PORT)
        or settings.WEBHOOK_URL
        or settings.DASHBOARD_TOKEN
    )
    if need_server:
        web_app = aiohttp_web.Application(
            middlewares=[security_headers_middleware],
            client_max_size=8 * 1024 * 1024,
        )
        web_app["bot"]   = bot
        web_app["redis"] = _redis
        web_app["storage"] = dp.storage

        if settings.SPOTIFY_CLIENT_ID and settings.SPOTIFY_CALLBACK_PORT:
            web_app.router.add_get("/spotify/callback", _make_spotify_callback(bot))
            log.info("Spotify OAuth callback registered at /spotify/callback")

        web_app.router.add_get("/health", _health)

        if settings.DASHBOARD_TOKEN:
            web_app.router.add_get("/dashboard",         _dashboard_handler)
            web_app.router.add_get("/dashboard/login",   _dashboard_login_get)
            web_app.router.add_post("/dashboard/login",  _dashboard_login_post)
            web_app.router.add_post("/dashboard/logout", _dashboard_logout)
            web_app.router.add_get("/api/stats",        _api_stats)
            web_app.router.add_get("/api/cache",        _api_cache)
            web_app.router.add_get("/api/events",       _api_events)
            web_app.router.add_get("/api/chart",        _api_chart)
            web_app.router.add_get("/api/batch_live",   _api_batch_live)
            web_app.router.add_get("/api/users",        _api_users)
            web_app.router.add_get("/api/renames",      _api_renames)
            web_app.router.add_get("/api/ws",           _ws_handler)
            web_app.router.add_get("/api/network-status",       _api_network_status)
            web_app.router.add_get("/api/proxies",              _api_proxies_get)
            web_app.router.add_post("/api/proxies",             _api_proxies_add)
            web_app.router.add_delete("/api/proxies/{idx}",     _api_proxies_delete)
            web_app.router.add_post("/api/proxies/{idx}/test",  _api_proxies_test)
            # Moderation — bans
            web_app.router.add_get("/api/bans",                 _api_bans_get)
            web_app.router.add_post("/api/bans",                _api_bans_add)
            web_app.router.add_delete("/api/bans/{user_id}",    _api_bans_delete)
            # Moderation — batch whitelist
            web_app.router.add_get("/api/batch-whitelist",              _api_batch_wl_get)
            web_app.router.add_post("/api/batch-whitelist",             _api_batch_wl_add)
            web_app.router.add_delete("/api/batch-whitelist/{user_id}", _api_batch_wl_delete)
            # Moderation — batch access requests
            web_app.router.add_get("/api/batch-requests",                          _api_batch_requests_get)
            web_app.router.add_post("/api/batch-requests/{req_id}/{action}",       _api_batch_requests_resolve)
            # Cookie file management
            web_app.router.add_get("/api/cookies",              _api_cookies_get)
            web_app.router.add_post("/api/cookies/{source}",    _api_cookies_post)
            # System stats
            web_app.router.add_get("/api/system",               _api_system)
            log.info("Dashboard registered at /dashboard")

        # Mini App player (public — auth via Telegram initData / session cookie)
        web_app.router.add_get("/player",  _miniapp_handler)
        web_app.router.add_get("/player/", _miniapp_handler)
        web_app.router.add_get("/player/assets/{filename}", _miniapp_asset)
        web_app.router.add_post("/api/player/session",         _api_player_session)
        web_app.router.add_get("/api/player/tracks",           _api_player_tracks)
        web_app.router.add_get("/api/player/stream/{file_id}", _api_player_stream)
        web_app.router.add_get("/api/player/thumb/{file_id}",  _api_player_thumb)
        web_app.router.add_delete("/api/player/tracks/{file_id}", _api_player_delete)
        web_app.router.add_post("/api/player/tracks/{file_id}/meta", _api_player_update_meta)
        web_app.router.add_post("/api/player/import/start",         _api_player_import_start)
        log.info("Mini App player registered at /player")

        if settings.WEBHOOK_URL:
            webhook_path = "/bot/webhook"

            async def _set_webhook_with_retry() -> None:
                wh_url = f"{settings.WEBHOOK_URL.rstrip('/')}{webhook_path}"
                for attempt in range(12):
                    try:
                        await bot.set_webhook(
                            url=wh_url,
                            secret_token=settings.WEBHOOK_SECRET,
                            allowed_updates=["message", "callback_query", "inline_query", "chosen_inline_result"],
                            drop_pending_updates=False,
                        )
                        log.info("Webhook set: %s (attempt %d)", wh_url, attempt + 1)
                        return
                    except Exception as _err:
                        log.warning("set_webhook attempt %d failed: %s — retry in 15s", attempt + 1, _err)
                        await asyncio.sleep(15)
                log.error("set_webhook failed after 12 attempts — bot will not receive webhook updates")

            _spawn_bg_task(_set_webhook_with_retry())
            SimpleRequestHandler(
                dispatcher=dp,
                bot=bot,
                secret_token=settings.WEBHOOK_SECRET,
            ).register(web_app, path=webhook_path)
            log.info("Webhook mode: %s%s", settings.WEBHOOK_URL, webhook_path)

        runner = aiohttp_web.AppRunner(web_app)
        await runner.setup()
        site = aiohttp_web.TCPSite(runner, "0.0.0.0", settings.SPOTIFY_CALLBACK_PORT)
        await site.start()
        log.info("HTTP server started on port %d", settings.SPOTIFY_CALLBACK_PORT)

    await detect_and_store_server_ip()
    if db._pool:
        await db.cleanup_old_batch_live()
    _spawn_bg_task(_check_sc_cookies_task(bot))
    _spawn_bg_task(_daily_digest_task(bot))
    _spawn_bg_task(_audio_gc_task())
    log.info("Bot started")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass

    try:
        if settings.WEBHOOK_URL:
            await stop_event.wait()
        else:
            await dp.start_polling(bot, allowed_updates=["message", "callback_query", "inline_query", "chosen_inline_result"])
    finally:
        log.info("Shutting down gracefully…")
        for task in list(_bg_tasks):
            task.cancel()
        if _bg_tasks:
            await asyncio.gather(*list(_bg_tasks), return_exceptions=True)
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception as exc:
                log.warning("HTTP runner cleanup error: %s", exc)
        for closer in (bot.session.close, dp.storage.close, _redis.aclose, db.close_pool):
            try:
                await closer()
            except Exception as exc:
                log.warning("Shutdown cleanup error (%s): %s", closer, exc)
        log.info("Shutdown complete")


if __name__ == "__main__":
    asyncio.run(main())
