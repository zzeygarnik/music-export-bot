"""Proxy management helpers and dashboard API endpoints."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from urllib.parse import urlparse

import aiohttp
from aiohttp import web as aiohttp_web
from aiogram import Bot

from config import settings
from web.security import (
    check_csrf,
    check_dashboard_auth,
    is_safe_proxy_url,
    mask_proxy_url,
)

log = logging.getLogger(__name__)

_SC_PROXY_REDIS_KEY = "sc:proxies"
_PROXY_SCHEMES = ("http://", "https://", "socks4://", "socks5://")


def _normalize_proxy_url(raw: str) -> str | None:
    """Normalize a free-form proxy string to a valid scheme://... URL."""
    url = raw.strip()
    if not url:
        return None

    if any(url.startswith(s) for s in _PROXY_SCHEMES):
        parsed = urlparse(url)
        return url if parsed.hostname else None

    for scheme in ("socks5", "socks4", "https", "http"):
        if url.lower().startswith(scheme + ":") and not url.startswith(scheme + "://"):
            candidate = f"{scheme}://{url[len(scheme) + 1:]}"
            parsed = urlparse(candidate)
            return candidate if parsed.hostname else None

    if ":" in url or "@" in url:
        candidate = f"http://{url}"
        parsed = urlparse(candidate)
        return candidate if parsed.hostname else None

    return None


async def _test_proxy_url(proxy_url: str) -> tuple[bool, str]:
    """Test a proxy by fetching api.ipify.org through it. Returns (ok, detail)."""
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
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        proxies = [
            {"url": p.strip(), "added_at": now, "last_test_at": None,
             "last_test_ok": None, "last_test_detail": None}
            for p in settings.SC_PROXIES.split(",") if p.strip()
        ]
        await _save_proxies_to_redis(redis, proxies)
        log.info("SC proxies: seeded %d proxies from env into Redis", len(proxies))
    urls = [p["url"] for p in proxies]
    hcommon._sc_proxies[:] = urls
    log.info("SC proxies loaded: %d proxies", len(urls))


async def _api_network_status(request: aiohttp_web.Request) -> aiohttp_web.Response:
    if not await check_dashboard_auth(request):
        return aiohttp_web.Response(status=401)
    from bot.handlers import common as hcommon
    status = dict(hcommon.get_network_status())
    if status.get("active_proxy"):
        status["active_proxy"] = mask_proxy_url(status["active_proxy"])
    if status.get("yt_active_proxy"):
        status["yt_active_proxy"] = mask_proxy_url(status["yt_active_proxy"])
    return aiohttp_web.Response(text=json.dumps(status), content_type="application/json")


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
    result = [
        {
            **p,
            "url": mask_proxy_url(p["url"]),
            "active": p["url"] == active_sc_url,
            "active_sc": p["url"] == active_sc_url,
            "active_yt": p["url"] == active_yt_url,
            "index": i,
        }
        for i, p in enumerate(proxies)
    ]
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

    hcommon._sc_proxies.append(url)
    masked = mask_proxy_url(url)
    log.info("SC proxy added via dashboard: %s", masked)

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


def register_proxy_routes(web_app: aiohttp_web.Application) -> None:
    web_app.router.add_get("/api/network-status", _api_network_status)
    web_app.router.add_get("/api/proxies", _api_proxies_get)
    web_app.router.add_post("/api/proxies", _api_proxies_add)
    web_app.router.add_delete("/api/proxies/{idx}", _api_proxies_delete)
    web_app.router.add_post("/api/proxies/{idx}/test", _api_proxies_test)
