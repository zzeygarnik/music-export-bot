"""Mini App static serving and player API endpoints (tracks, metadata, favorites, playlists)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import re
import time as _time
import uuid

from aiohttp import web as aiohttp_web

from bot.handlers.import_router import _api_player_import_start
from config import settings
from utils import db
from web.security import (
    PLAYER_SESSION_COOKIE,
    PLAYER_SESSION_TTL,
    PWA_SESSION_TTL,
    authenticate_player_request,
    consume_player_magic_token,
    create_player_magic_token,
    create_player_session,
    is_https_request,
    resolve_asset_path,
)
from web.streaming import _api_player_stream, _api_player_thumb

log = logging.getLogger(__name__)

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_MINIAPP_DIR = os.path.join(_PROJECT_ROOT, "miniapp_dist")
_RE_HASHED_ASSET = re.compile(r"\.[A-Za-z0-9_-]{6,}\.(?:js|css|woff2?|svg|png|jpg|webp)$")


def _read_text_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _read_bytes_file(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


async def _miniapp_handler(request: aiohttp_web.Request) -> aiohttp_web.Response:
    """Serve the Mini App SPA index.html (always no-store so updates apply immediately)."""
    index = os.path.join(_MINIAPP_DIR, "index.html")
    if not os.path.exists(index):
        return aiohttp_web.Response(text="Mini App not built yet", status=404)
    html = await asyncio.to_thread(_read_text_file, index)
    return aiohttp_web.Response(
        text=html,
        content_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


async def _miniapp_asset(req: aiohttp_web.Request) -> aiohttp_web.Response:
    fname = req.match_info["filename"]
    target = resolve_asset_path(os.path.join(_MINIAPP_DIR, "assets"), fname)
    if target is None:
        return aiohttp_web.Response(status=404)
    if fname.endswith(".js"):
        ct = "application/javascript"
    elif fname.endswith(".css"):
        ct = "text/css"
    elif fname.endswith(".svg"):
        ct = "image/svg+xml"
    elif fname.endswith(".woff2"):
        ct = "font/woff2"
    else:
        ct = "application/octet-stream"
    data = await asyncio.to_thread(_read_bytes_file, str(target))
    cache_hdr = (
        "public, max-age=31536000, immutable"
        if _RE_HASHED_ASSET.search(fname)
        else "no-cache, no-store, must-revalidate"
    )
    return aiohttp_web.Response(body=data, content_type=ct, headers={"Cache-Control": cache_hdr})


_PWA_LINK_EXPIRED_HTML = """\
<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>ZGRNK Music — Ссылка устарела</title>
<style>
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         background:#0d0d14; color:#e4e1ec; font-family:system-ui,-apple-system,sans-serif; padding:24px; }
  .card { max-width:340px; width:100%; background:#1b1b22; border:1px solid rgba(255,255,255,.1);
          border-radius:20px; padding:28px 24px; text-align:center; }
  h1 { margin:0 0 10px; font-size:18px; color:#ddb7ff; }
  p { margin:0; font-size:14px; color:#cfc2d6; line-height:1.5; }
</style>
</head>
<body>
  <div class="card">
    <h1>Ссылка устарела</h1>
    <p>Одноразовая ссылка для входа уже использована или истекла. Открой плеер в Telegram-боте и нажми кнопку снова.</p>
  </div>
</body>
</html>"""


async def _miniapp_manifest(request: aiohttp_web.Request) -> aiohttp_web.Response:
    path = os.path.join(_MINIAPP_DIR, "manifest.webmanifest")
    if not os.path.exists(path):
        return aiohttp_web.Response(status=404)
    data = await asyncio.to_thread(_read_bytes_file, path)
    return aiohttp_web.Response(
        body=data,
        content_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


async def _miniapp_sw(request: aiohttp_web.Request) -> aiohttp_web.Response:
    path = os.path.join(_MINIAPP_DIR, "sw.js")
    if not os.path.exists(path):
        return aiohttp_web.Response(status=404)
    data = await asyncio.to_thread(_read_bytes_file, path)
    return aiohttp_web.Response(
        body=data,
        content_type="application/javascript",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Service-Worker-Allowed": "/player/",
        },
    )


async def _miniapp_icon(request: aiohttp_web.Request) -> aiohttp_web.Response:
    fname = request.match_info["filename"]
    target = resolve_asset_path(os.path.join(_MINIAPP_DIR, "icons"), fname)
    if target is None:
        return aiohttp_web.Response(status=404)
    ct = "image/png" if fname.endswith(".png") else ("image/svg+xml" if fname.endswith(".svg") else "application/octet-stream")
    data = await asyncio.to_thread(_read_bytes_file, str(target))
    return aiohttp_web.Response(
        body=data,
        content_type=ct,
        headers={"Cache-Control": "public, max-age=604800"},
    )


def _public_base_url(request: aiohttp_web.Request) -> str:
    if settings.WEBHOOK_URL:
        return settings.WEBHOOK_URL.rstrip("/")
    scheme = "https" if is_https_request(request) else request.scheme
    return f"{scheme}://{request.host}"


async def _api_player_magic(request: aiohttp_web.Request) -> aiohttp_web.Response:
    """Issue a 3-minute single-use login URL for opening/installing the standalone PWA in Chrome/Safari."""
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    redis = request.app.get("redis")
    if redis is None:
        return aiohttp_web.Response(
            status=503, text='{"error":"storage_unavailable"}', content_type="application/json"
        )
    token = await create_player_magic_token(redis, user_id)
    url = f"{_public_base_url(request)}/player/auth?token={token}"
    return aiohttp_web.Response(
        text=json.dumps({"ok": True, "url": url}),
        content_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


async def _player_magic_auth(request: aiohttp_web.Request) -> aiohttp_web.Response:
    """Consume single-use magic token, set a 90-day HttpOnly PWA cookie, and redirect to /player/."""
    token = (request.query.get("token") or "").strip()
    redis = request.app.get("redis")
    user_id = await consume_player_magic_token(redis, token)
    if not user_id:
        return aiohttp_web.Response(
            status=400,
            text=_PWA_LINK_EXPIRED_HTML,
            content_type="text/html",
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )
    if user_id != settings.ADMIN_ID and await db.is_banned(user_id):
        return aiohttp_web.Response(status=403, text="Forbidden")

    sid = await create_player_session(redis, user_id, ttl=PWA_SESSION_TTL, pwa=True)
    https = is_https_request(request)
    resp = aiohttp_web.HTTPFound(
        "/player/",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
    resp.set_cookie(
        PLAYER_SESSION_COOKIE,
        sid,
        max_age=PWA_SESSION_TTL,
        httponly=True,
        secure=https,
        samesite="Lax",
        path="/",
    )
    raise resp


async def _api_player_session(request: aiohttp_web.Request) -> aiohttp_web.Response:
    """Exchange Telegram initData header for an HttpOnly player_session cookie."""
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    redis = request.app.get("redis")
    if redis is None:
        return aiohttp_web.Response(
            status=503, text='{"error":"storage_unavailable"}', content_type="application/json"
        )
    sid = await create_player_session(redis, user_id)
    https = is_https_request(request)
    resp = aiohttp_web.Response(text='{"ok":true}', content_type="application/json")
    resp.set_cookie(
        PLAYER_SESSION_COOKIE,
        sid,
        max_age=PLAYER_SESSION_TTL,
        httponly=True,
        secure=https,
        samesite="None" if https else "Lax",
        path="/",
    )
    return resp


async def _api_player_tracks(request: aiohttp_web.Request) -> aiohttp_web.Response:
    """Return deduplicated track history (with is_favorite) for the authenticated user."""
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    try:
        limit = max(1, min(int(request.query.get("limit", 500)), 1000))
    except ValueError:
        limit = 500
    tracks = await db.get_user_track_history(user_id, limit)
    resp = aiohttp_web.Response(text=json.dumps(tracks), content_type="application/json")
    # Refresh browser cookie lifetime for active standalone PWA users (sliding 90-day cookie)
    if not request.headers.get("X-Tg-Init-Data") and request.cookies.get(PLAYER_SESSION_COOKIE):
        https = is_https_request(request)
        resp.set_cookie(
            PLAYER_SESSION_COOKIE,
            request.cookies[PLAYER_SESSION_COOKIE],
            max_age=PWA_SESSION_TTL,
            httponly=True,
            secure=https,
            samesite="Lax",
            path="/",
        )
    return resp


async def _api_player_delete(request: aiohttp_web.Request) -> aiohttp_web.Response:
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    file_id = request.match_info["file_id"]
    await db.delete_track_from_history(user_id, file_id)
    return aiohttp_web.Response(text='{"ok":true}', content_type="application/json")


async def _api_player_update_meta(request: aiohttp_web.Request) -> aiohttp_web.Response:
    """Update custom title, artist, or cover for a track in the Mini App player."""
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
    max_field = 500
    max_cover = 5 * 1024 * 1024

    if "multipart" in content_type:
        covers_dir = pathlib.Path("/app/miniapp_dist/covers")
        covers_dir.mkdir(parents=True, exist_ok=True)
        reader = await request.multipart()
        async for part in reader:
            name = part.name or ""
            if name == "title":
                raw = await part.read(decode=True)
                custom_title = raw.decode("utf-8", errors="replace").strip()[:max_field] or None
            elif name == "artist":
                raw = await part.read(decode=True)
                custom_artist = raw.decode("utf-8", errors="replace").strip()[:max_field] or None
            elif name == "cover":
                data = await part.read(decode=False)
                if len(data) > max_cover:
                    log.warning("cover upload too large: %d bytes from user %s", len(data), user_id)
                    continue
                if not (data[:3] == b"\xff\xd8\xff" or data[:4] == b"\x89PNG"):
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
        v = body.get("title")
        if v is not None:
            custom_title = str(v).strip()[:max_field] or None
        v = body.get("artist")
        if v is not None:
            custom_artist = str(v).strip()[:max_field] or None

    await db.update_track_custom_meta(
        user_id,
        file_id,
        custom_title=custom_title,
        custom_artist=custom_artist,
        custom_cover_path=custom_cover_path,
    )
    result: dict = {"ok": True}
    if ts is not None:
        result["ts"] = ts
    return aiohttp_web.Response(text=json.dumps(result), content_type="application/json")


# ── Favorites API ─────────────────────────────────────────────────────────

async def _api_player_favorite_add(request: aiohttp_web.Request) -> aiohttp_web.Response:
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    file_id = request.match_info["file_id"]
    if not await db.user_owns_file(user_id, file_id):
        return aiohttp_web.Response(status=403, text='{"error":"forbidden"}', content_type="application/json")
    ok = await db.set_track_favorite(user_id, file_id, True)
    if not ok:
        return aiohttp_web.Response(status=500, text='{"error":"db_error"}', content_type="application/json")
    return aiohttp_web.Response(text='{"ok":true,"is_favorite":true}', content_type="application/json")


async def _api_player_favorite_remove(request: aiohttp_web.Request) -> aiohttp_web.Response:
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    file_id = request.match_info["file_id"]
    ok = await db.set_track_favorite(user_id, file_id, False)
    if not ok:
        return aiohttp_web.Response(status=500, text='{"error":"db_error"}', content_type="application/json")
    return aiohttp_web.Response(text='{"ok":true,"is_favorite":false}', content_type="application/json")


# ── Playlists API ─────────────────────────────────────────────────────────

def _clean_playlist_name(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    name = raw.strip()
    if not name or len(name) > 80:
        return None
    return name


async def _api_player_playlists_get(request: aiohttp_web.Request) -> aiohttp_web.Response:
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    playlists = await db.get_user_playlists(user_id)
    return aiohttp_web.Response(text=json.dumps(playlists), content_type="application/json")


async def _api_player_playlists_create(request: aiohttp_web.Request) -> aiohttp_web.Response:
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    try:
        body = await request.json()
    except Exception:
        return aiohttp_web.Response(status=400, text='{"error":"invalid_json"}', content_type="application/json")
    name = _clean_playlist_name(body.get("name") if isinstance(body, dict) else None)
    if not name:
        return aiohttp_web.Response(status=422, text='{"error":"invalid_name"}', content_type="application/json")
    pl = await db.create_user_playlist(user_id, name)
    if not pl:
        return aiohttp_web.Response(status=500, text='{"error":"db_error"}', content_type="application/json")
    return aiohttp_web.Response(status=201, text=json.dumps(pl), content_type="application/json")


async def _api_player_playlists_rename(request: aiohttp_web.Request) -> aiohttp_web.Response:
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    try:
        playlist_id = int(request.match_info["playlist_id"])
    except (KeyError, ValueError):
        return aiohttp_web.Response(status=400, text='{"error":"invalid_playlist_id"}', content_type="application/json")
    try:
        body = await request.json()
    except Exception:
        return aiohttp_web.Response(status=400, text='{"error":"invalid_json"}', content_type="application/json")
    name = _clean_playlist_name(body.get("name") if isinstance(body, dict) else None)
    if not name:
        return aiohttp_web.Response(status=422, text='{"error":"invalid_name"}', content_type="application/json")
    updated = await db.rename_user_playlist(user_id, playlist_id, name)
    if not updated:
        return aiohttp_web.Response(status=404, text='{"error":"not_found"}', content_type="application/json")
    return aiohttp_web.Response(text=json.dumps({"ok": True, "id": playlist_id, "name": name}), content_type="application/json")


async def _api_player_playlists_delete(request: aiohttp_web.Request) -> aiohttp_web.Response:
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    try:
        playlist_id = int(request.match_info["playlist_id"])
    except (KeyError, ValueError):
        return aiohttp_web.Response(status=400, text='{"error":"invalid_playlist_id"}', content_type="application/json")
    deleted = await db.delete_user_playlist(user_id, playlist_id)
    if not deleted:
        return aiohttp_web.Response(status=404, text='{"error":"not_found"}', content_type="application/json")
    return aiohttp_web.Response(text='{"ok":true}', content_type="application/json")


async def _api_player_playlist_tracks_add(request: aiohttp_web.Request) -> aiohttp_web.Response:
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    try:
        playlist_id = int(request.match_info["playlist_id"])
    except (KeyError, ValueError):
        return aiohttp_web.Response(status=400, text='{"error":"invalid_playlist_id"}', content_type="application/json")
    try:
        body = await request.json()
        file_id = str(body.get("file_id") or "").strip() if isinstance(body, dict) else ""
    except Exception:
        return aiohttp_web.Response(status=400, text='{"error":"invalid_json"}', content_type="application/json")
    if not file_id:
        return aiohttp_web.Response(status=422, text='{"error":"missing_file_id"}', content_type="application/json")
    if not await db.user_owns_file(user_id, file_id):
        return aiohttp_web.Response(status=403, text='{"error":"forbidden"}', content_type="application/json")
    added = await db.add_track_to_playlist(user_id, playlist_id, file_id)
    if not added:
        return aiohttp_web.Response(status=404, text='{"error":"playlist_not_found"}', content_type="application/json")
    return aiohttp_web.Response(status=201, text='{"ok":true}', content_type="application/json")


async def _api_player_playlist_tracks_remove(request: aiohttp_web.Request) -> aiohttp_web.Response:
    user_id, err = await authenticate_player_request(request, allow_query_tma=False)
    if err is not None:
        return err
    try:
        playlist_id = int(request.match_info["playlist_id"])
    except (KeyError, ValueError):
        return aiohttp_web.Response(status=400, text='{"error":"invalid_playlist_id"}', content_type="application/json")
    file_id = request.match_info["file_id"]
    await db.remove_track_from_playlist(user_id, playlist_id, file_id)
    return aiohttp_web.Response(text='{"ok":true}', content_type="application/json")


def register_player_routes(web_app: aiohttp_web.Application) -> None:
    web_app.router.add_get("/player", _miniapp_handler)
    web_app.router.add_get("/player/", _miniapp_handler)
    web_app.router.add_get("/player/auth", _player_magic_auth)
    web_app.router.add_get("/player/manifest.webmanifest", _miniapp_manifest)
    web_app.router.add_get("/player/sw.js", _miniapp_sw)
    web_app.router.add_get("/player/icons/{filename}", _miniapp_icon)
    web_app.router.add_get("/player/assets/{filename}", _miniapp_asset)
    web_app.router.add_post("/api/player/session", _api_player_session)
    web_app.router.add_post("/api/player/magic", _api_player_magic)
    web_app.router.add_get("/api/player/tracks", _api_player_tracks)
    web_app.router.add_get("/api/player/stream/{file_id}", _api_player_stream, allow_head=True)
    web_app.router.add_get("/api/player/thumb/{file_id}", _api_player_thumb)
    web_app.router.add_delete("/api/player/tracks/{file_id}", _api_player_delete)
    web_app.router.add_post("/api/player/tracks/{file_id}/meta", _api_player_update_meta)
    web_app.router.add_post("/api/player/favorites/{file_id}", _api_player_favorite_add)
    web_app.router.add_delete("/api/player/favorites/{file_id}", _api_player_favorite_remove)
    web_app.router.add_get("/api/player/playlists", _api_player_playlists_get)
    web_app.router.add_post("/api/player/playlists", _api_player_playlists_create)
    web_app.router.add_patch("/api/player/playlists/{playlist_id}", _api_player_playlists_rename)
    web_app.router.add_delete("/api/player/playlists/{playlist_id}", _api_player_playlists_delete)
    web_app.router.add_post("/api/player/playlists/{playlist_id}/tracks", _api_player_playlist_tracks_add)
    web_app.router.add_delete("/api/player/playlists/{playlist_id}/tracks/{file_id}", _api_player_playlist_tracks_remove)
    web_app.router.add_post("/api/player/import/start", _api_player_import_start)
