"""Admin dashboard HTML, auth, stats, moderation, cookies, system, health, and Spotify OAuth."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import time
from datetime import datetime, timezone

from aiohttp import web as aiohttp_web
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.handlers.common import _pending_spotify_codes
from bot.tracker import set_active_msg
from config import settings
from utils import db
from web.background import _spawn_bg_task
from web.security import (
    DASH_SESSION_COOKIE,
    DASH_SESSION_TTL,
    check_csrf,
    check_dashboard_auth,
    consume_spotify_oauth_state,
    create_dashboard_session,
    get_client_ip,
    is_https_request,
    login_limiter,
    mask_proxy_url,
    revoke_dashboard_session,
    verify_dashboard_token,
)

log = logging.getLogger(__name__)

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DASHBOARD_DIR = os.path.join(_PROJECT_ROOT, "dashboard_web")
_startup_time: float = 0.0


def set_startup_time(ts: float) -> None:
    global _startup_time
    _startup_time = ts


def _read_text_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _write_text_file(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(content)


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


async def _health(request: aiohttp_web.Request) -> aiohttp_web.Response:
    return aiohttp_web.Response(text="ok")


async def _dashboard_handler(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        raise aiohttp_web.HTTPFound("/dashboard/login")
    html_path = os.path.join(_DASHBOARD_DIR, "index.html")
    try:
        content = await asyncio.to_thread(_read_text_file, html_path)
    except FileNotFoundError:
        return aiohttp_web.Response(text="Dashboard HTML not found", status=404)
    return aiohttp_web.Response(text=content, content_type="text/html")


async def _dashboard_login_get(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if await check_dashboard_auth(request):
        raise aiohttp_web.HTTPFound("/dashboard")
    return aiohttp_web.Response(text=_LOGIN_PAGE_HTML, content_type="text/html")


async def _notify_failed_dashboard_login(
    bot: Bot | None,
    ip: str,
    user_agent: str,
    *,
    blocked: bool,
    wait: int,
) -> None:
    if not bot or not settings.ADMIN_ID:
        return
    status_line = (
        f"🚫 IP заблокирован на <b>{wait} сек</b> (превышен лимит попыток)."
        if blocked
        else "Неверный токен доступа."
    )
    safe_ip = html.escape(ip[:64])
    safe_ua = html.escape((user_agent or "—")[:180])
    text = (
        "⚠️ <b>Неудачный вход в админку (/dashboard)</b>\n\n"
        f"IP: <code>{safe_ip}</code>\n"
        f"UA: <code>{safe_ua}</code>\n"
        f"{status_line}"
    )
    try:
        await bot.send_message(settings.ADMIN_ID, text, parse_mode="HTML")
    except Exception as exc:
        log.warning("Failed to send dashboard login alert: %s", exc)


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
            DASH_SESSION_COOKIE,
            sid,
            max_age=DASH_SESSION_TTL,
            httponly=True,
            samesite="Strict",
            secure=is_https_request(request),
            path="/",
        )
        raise response
    login_limiter.record(ip)
    blocked, wait = login_limiter.is_limited(ip)
    log.warning("Dashboard login failed ip=%s blocked=%s", ip, blocked)
    _spawn_bg_task(
        _notify_failed_dashboard_login(
            request.app.get("bot"),
            ip,
            request.headers.get("User-Agent", ""),
            blocked=blocked,
            wait=wait,
        )
    )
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
        limit = min(int(request.query.get("limit", 50)), 200)
        offset = max(int(request.query.get("offset", 0)), 0)
    except ValueError:
        limit, offset = 50, 0
    source = request.query.get("source", "")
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
        limit = min(int(request.query.get("limit", 30)), 100)
        offset = max(int(request.query.get("offset", 0)), 0)
    except ValueError:
        limit, offset = 30, 0
    data = await db.get_renames_dashboard(limit, offset)
    return aiohttp_web.Response(text=json.dumps(data, default=str), content_type="application/json")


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


# ── Moderation APIs ───────────────────────────────────────────────────────

async def _api_bans_get(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    data = await db.get_banned_users()
    return aiohttp_web.Response(text=json.dumps(data, default=str), content_type="application/json")


async def _api_bans_add(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text='{"error":"CSRF check failed"}', content_type="application/json")
    try:
        body = await request.json()
        username = (body.get("username") or "").strip().lstrip("@") or None
        reason = (body.get("reason") or "").strip() or None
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
        content_type="application/json",
        status=201,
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
    return aiohttp_web.Response(text=json.dumps({"unbanned": user_id}), content_type="application/json")


async def _api_batch_wl_get(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    data = await db.get_batch_whitelist()
    return aiohttp_web.Response(text=json.dumps(data, default=str), content_type="application/json")


async def _api_batch_wl_add(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    if not check_csrf(request):
        return aiohttp_web.Response(status=403, text='{"error":"CSRF check failed"}', content_type="application/json")
    try:
        body = await request.json()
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
        content_type="application/json",
        status=201,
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
    return aiohttp_web.Response(text=json.dumps({"removed": user_id}), content_type="application/json")


async def _api_batch_requests_get(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    data = await db.get_pending_requests()
    return aiohttp_web.Response(text=json.dumps(data, default=str), content_type="application/json")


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


# ── Cookie & System APIs ──────────────────────────────────────────────────

def _json_cookies_to_netscape(raw: str) -> str:
    data = json.loads(raw)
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
            stats_info = await redis.info("stats")
            keycount = await redis.dbsize()
            redis_info = {
                "used_memory_human": info.get("used_memory_human", "?"),
                "used_memory_peak_human": info.get("used_memory_peak_human", "?"),
                "uptime_in_seconds": server_info.get("uptime_in_seconds", 0),
                "redis_version": server_info.get("redis_version", "?"),
                "keyspace_hits": stats_info.get("keyspace_hits", 0),
                "keyspace_misses": stats_info.get("keyspace_misses", 0),
                "total_keys": keycount,
            }
        except Exception as e:
            redis_info = {"error": str(e)[:120]}

    uptime_seconds = int(time.time() - _startup_time) if _startup_time else 0
    return aiohttp_web.Response(
        text=json.dumps(
            {"db": db_stats, "redis": redis_info, "uptime_seconds": uptime_seconds},
            default=str,
        ),
        content_type="application/json",
    )


def register_dashboard_routes(web_app: aiohttp_web.Application) -> None:
    web_app.router.add_get("/dashboard", _dashboard_handler)
    web_app.router.add_get("/dashboard/login", _dashboard_login_get)
    web_app.router.add_post("/dashboard/login", _dashboard_login_post)
    web_app.router.add_post("/dashboard/logout", _dashboard_logout)
    web_app.router.add_get("/api/stats", _api_stats)
    web_app.router.add_get("/api/cache", _api_cache)
    web_app.router.add_get("/api/events", _api_events)
    web_app.router.add_get("/api/chart", _api_chart)
    web_app.router.add_get("/api/batch_live", _api_batch_live)
    web_app.router.add_get("/api/users", _api_users)
    web_app.router.add_get("/api/renames", _api_renames)
    web_app.router.add_get("/api/ws", _ws_handler)
    web_app.router.add_get("/api/bans", _api_bans_get)
    web_app.router.add_post("/api/bans", _api_bans_add)
    web_app.router.add_delete("/api/bans/{user_id}", _api_bans_delete)
    web_app.router.add_get("/api/batch-whitelist", _api_batch_wl_get)
    web_app.router.add_post("/api/batch-whitelist", _api_batch_wl_add)
    web_app.router.add_delete("/api/batch-whitelist/{user_id}", _api_batch_wl_delete)
    web_app.router.add_get("/api/batch-requests", _api_batch_requests_get)
    web_app.router.add_post("/api/batch-requests/{req_id}/{action}", _api_batch_requests_resolve)
    web_app.router.add_get("/api/cookies", _api_cookies_get)
    web_app.router.add_post("/api/cookies/{source}", _api_cookies_post)
    web_app.router.add_get("/api/system", _api_system)
