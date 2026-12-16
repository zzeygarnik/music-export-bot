"""Audio & thumbnail streaming endpoints for the Mini App player."""
from __future__ import annotations

import asyncio
import logging
import os
import pathlib
import tempfile

import aiofiles
import aiohttp
from aiohttp import web as aiohttp_web
from aiogram import Bot

from config import settings
from utils import db
from web.background import _spawn_bg_task
from web.http_client import http_session_ctx
from web.security import authenticate_player_request

log = logging.getLogger(__name__)

_minio_uploading: set[str] = set()
_STREAM_CHUNK_SIZE = 262144  # 256 KiB per read (cuts thread-hops 4x vs 64 KiB)
_STREAM_CACHE_CONTROL = "private, max-age=604800, immutable"


class InvalidRangeError(ValueError):
    """Raised when an HTTP Range header is malformed or unsatisfiable."""


def parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse an HTTP `Range: bytes=...` header into inclusive (start, end).

    Returns None when no usable Range header is present (or multi-range, which
    falls back to a full 200 response per RFC 9110). Raises InvalidRangeError
    when the range is malformed or unsatisfiable (caller returns 416 with
    `Content-Range: bytes */<file_size>`).
    """
    if not range_header:
        return None
    raw = range_header.strip()
    if not raw.lower().startswith("bytes="):
        return None
    spec = raw[6:].strip()
    if not spec:
        raise InvalidRangeError("empty byte range")
    if "," in spec:
        # Multi-range responses require multipart/byteranges; serve full 200 instead.
        return None
    if file_size <= 0:
        raise InvalidRangeError("empty file")

    start_str, sep, end_str = spec.partition("-")
    if not sep:
        raise InvalidRangeError("missing hyphen in byte range")
    start_str = start_str.strip()
    end_str = end_str.strip()

    if not start_str and not end_str:
        raise InvalidRangeError("empty start and end")

    try:
        if not start_str:
            # Suffix byte range: bytes=-500 -> last 500 bytes
            suffix = int(end_str)
            if suffix <= 0:
                raise InvalidRangeError("non-positive suffix range")
            start = max(0, file_size - suffix)
            end = file_size - 1
            return start, end

        start = int(start_str)
        if start < 0 or start >= file_size:
            raise InvalidRangeError("start out of bounds")
        if end_str:
            end = int(end_str)
            if end < start:
                raise InvalidRangeError("end before start")
            end = min(end, file_size - 1)
        else:
            end = file_size - 1
        return start, end
    except ValueError as exc:
        if isinstance(exc, InvalidRangeError):
            raise
        raise InvalidRangeError("non-integer byte range") from exc


def _mime_from_path(path: str) -> str:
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


def _sniff_audio_mime(head: bytes, fallback: str) -> str:
    """Detect real audio container MIME from leading magic bytes.

    Legacy MinIO uploads and extension-less Local Bot API files often carry
    Content-Type: audio/mpeg even when the payload is an MP4/M4A container
    (ftyp...), forcing browsers to probe/re-sniff before decoding.
    """
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return "audio/mp4"
    if head.startswith(b"OggS"):
        return "audio/ogg"
    if head.startswith(b"fLaC"):
        return "audio/flac"
    if len(head) >= 12 and head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return "audio/wav"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    if head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "audio/mpeg"
    return fallback


def _proxy_stream_headers(upstream_headers: dict, fallback_mime: str, range_header: str = "") -> dict:
    ct = upstream_headers.get("Content-Type", fallback_mime)
    headers: dict = {
        "Content-Type": ct,
        "Accept-Ranges": "bytes",
        "Cache-Control": _STREAM_CACHE_CONTROL,
    }
    for h in ("Content-Length", "Content-Range"):
        if h in upstream_headers:
            headers[h] = upstream_headers[h]
    return headers


async def _bg_upload_to_minio(file_id: str, bot: Bot, local_path: str | None = None) -> None:
    """Upload track to MinIO and persist object_key so subsequent streams skip Telegram."""
    if file_id in _minio_uploading:
        return
    _minio_uploading.add(file_id)
    from utils import s3 as _s3

    _tmp_path: str | None = None
    try:
        if await db.get_object_key(file_id):
            return
        path_to_upload = local_path if (local_path and os.path.exists(local_path)) else None
        if path_to_upload is None:
            tg_file = await bot.get_file(file_id)
            ext = os.path.splitext(tg_file.file_path or "")[1] or ".mp3"
            with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as _tmp:
                _tmp_path = _tmp.name
            await bot.download_file(tg_file.file_path, destination=_tmp_path)
            path_to_upload = _tmp_path
        key = await _s3.upload_if_needed(path_to_upload)
        await db.save_object_key(file_id, key)
        log.info("bg_upload_to_minio: cached file_id=...%s key=%s", file_id[-8:], key)
    except Exception as _e:
        log.warning("bg_upload_to_minio failed file_id=...%s: %s", file_id[-8:], _e)
    finally:
        _minio_uploading.discard(file_id)
        if _tmp_path:
            try:
                os.unlink(_tmp_path)
            except Exception:
                pass


async def _api_player_stream(request: aiohttp_web.Request) -> aiohttp_web.StreamResponse:
    """Stream (GET) or probe (HEAD) audio by file_id via MinIO, Local Bot API, or Telegram CDN."""
    user_id, err = await authenticate_player_request(request, allow_query_tma=False, media=True)
    if err is not None:
        return err

    file_id = request.match_info["file_id"]
    if not await db.user_owns_file(user_id, file_id):
        return aiohttp_web.Response(status=403, text='{"error":"forbidden"}', content_type="application/json")

    is_head = request.method == "HEAD"
    range_header = request.headers.get("Range", "")

    # Fast path: MinIO object storage
    _stream_resp: aiohttp_web.StreamResponse | None = None
    try:
        from botocore.exceptions import ClientError as _S3ClientError
        from utils import s3 as _s3

        _obj_key = await db.get_object_key(file_id)
        if _obj_key:
            client = _s3._client()
            if is_head:
                try:
                    head = await asyncio.to_thread(
                        client.head_object, Bucket=_s3.settings.MINIO_BUCKET, Key=_obj_key
                    )
                except _S3ClientError as _ce:
                    http_code = _ce.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                    if http_code == 404:
                        raise
                    return aiohttp_web.Response(status=http_code or 502)
                hdrs = {
                    "Content-Type": head.get("ContentType") or "audio/mpeg",
                    "Accept-Ranges": "bytes",
                    "Cache-Control": _STREAM_CACHE_CONTROL,
                }
                if "ContentLength" in head:
                    hdrs["Content-Length"] = str(head["ContentLength"])
                return aiohttp_web.Response(status=200, headers=hdrs)

            _get_kwargs = {"Bucket": _s3.settings.MINIO_BUCKET, "Key": _obj_key}
            if range_header:
                _get_kwargs["Range"] = range_header
            try:
                _s3_resp = await asyncio.to_thread(client.get_object, **_get_kwargs)
            except _S3ClientError as _ce:
                code = str(_ce.response.get("Error", {}).get("Code", ""))
                http_code = _ce.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if code == "InvalidRange" or http_code == 416:
                    return aiohttp_web.Response(status=416)
                raise
            _body = _s3_resp["Body"]
            try:
                _content_range = _s3_resp.get("ContentRange", "")
                _status = 206 if (_content_range or range_header) else 200
                _raw_ct = _s3_resp.get("ContentType") or "audio/mpeg"
                _first_chunk: bytes | None = None
                if not _content_range or _content_range.startswith("bytes 0-"):
                    _first_chunk = await asyncio.to_thread(_body.read, _STREAM_CHUNK_SIZE)
                    if _first_chunk:
                        _raw_ct = _sniff_audio_mime(_first_chunk, _raw_ct)
                _hdrs = {
                    "Content-Type": _raw_ct,
                    "Accept-Ranges": "bytes",
                    "Cache-Control": _STREAM_CACHE_CONTROL,
                }
                if _content_range:
                    _hdrs["Content-Range"] = _content_range
                if "ContentLength" in _s3_resp:
                    _hdrs["Content-Length"] = str(_s3_resp["ContentLength"])
                _stream_resp = aiohttp_web.StreamResponse(status=_status, headers=_hdrs)
                await _stream_resp.prepare(request)
                if _first_chunk:
                    await _stream_resp.write(_first_chunk)
                if _first_chunk is None or _first_chunk:
                    while True:
                        _chunk = await asyncio.to_thread(_body.read, _STREAM_CHUNK_SIZE)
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
            return _stream_resp
        log.warning("MinIO stream failed for file_id=%s: %s — falling back", file_id, _s3_err)

    bot: Bot = request.app["bot"]
    tg_file = None
    last_err = None
    for _attempt in range(6):
        try:
            tg_file = await bot.get_file(file_id)
            break
        except Exception as _ge:
            last_err = _ge
            if "temporarily unavailable" in str(_ge).lower() and "wrong file_id" not in str(_ge).lower() and _attempt < 5:
                log.info("player stream get_file temporarily unavailable, retry %d/5", _attempt + 1)
                await asyncio.sleep(2)
            else:
                log.warning("player stream get_file failed after %d attempts: %s", _attempt + 1, _ge)
                break

    # Recovery for stale Local Bot API file_id
    if tg_file is None and "wrong file_id" in str(last_err).lower():
        _msg_id = await db.get_track_message_id(user_id, file_id)
        if _msg_id:
            try:
                _fwd = await bot.forward_message(
                    chat_id=user_id,
                    from_chat_id=user_id,
                    message_id=_msg_id,
                )
                _audio_obj = _fwd.audio or _fwd.document or _fwd.voice or None
                _new_fid = _audio_obj.file_id if _audio_obj else None
                if _new_fid:
                    await db.update_track_file_id(user_id, file_id, _new_fid)
                    file_id = _new_fid
                    try:
                        tg_file = await bot.get_file(file_id)
                    except Exception as _re:
                        log.warning("file_id recovery: get_file still failed: %s", _re)
                        tg_file = None
                try:
                    await bot.delete_message(chat_id=user_id, message_id=_fwd.message_id)
                except Exception:
                    pass
            except Exception as _re:
                log.warning("file_id recovery: forward failed: %s", _re)
        if tg_file is None:
            await db.delete_track_from_history(user_id, file_id)
            log.info("dead track purged from DB: user=%s file_id=%s", user_id, file_id)
            return aiohttp_web.Response(status=410, text="Track permanently unavailable")

    if tg_file is None:
        req_headers = {"Range": range_header} if range_header else {}
        try:
            async with http_session_ctx(request.app) as sess:
                async with sess.get(
                    f"https://api.telegram.org/bot{settings.BOT_TOKEN}/getFile?file_id={file_id}"
                ) as r:
                    if r.status == 200:
                        data = await r.json()
                        if data.get("ok") and data["result"].get("file_path"):
                            cloud_path = data["result"]["file_path"]
                            cdn_url = f"https://api.telegram.org/file/bot{settings.BOT_TOKEN}/{cloud_path}"
                            if is_head:
                                async with sess.head(cdn_url) as upstream:
                                    if upstream.status in (200, 206):
                                        mime = _mime_from_path(cloud_path)
                                        return aiohttp_web.Response(
                                            status=upstream.status,
                                            headers=_proxy_stream_headers(upstream.headers, mime),
                                        )
                            async with sess.get(cdn_url, headers=req_headers) as upstream:
                                if upstream.status in (200, 206):
                                    mime = _mime_from_path(cloud_path)
                                    hdrs = _proxy_stream_headers(upstream.headers, mime, range_header)
                                    if is_head:
                                        return aiohttp_web.Response(status=upstream.status, headers=hdrs)
                                    resp = aiohttp_web.StreamResponse(status=upstream.status, headers=hdrs)
                                    await resp.prepare(request)
                                    async for chunk in upstream.content.iter_chunked(65536):
                                        await resp.write(chunk)
                                    return resp
        except Exception as ce:
            log.warning("player stream cloud fallback failed: %s", ce)

        msg_id = await db.get_track_message_id(user_id, file_id)
        proxy_url = f"http://127.0.0.1:8991/stream/{file_id}"
        if msg_id:
            proxy_url += f"?msg={msg_id}&chat={user_id}"
        try:
            async with http_session_ctx(request.app) as sess:
                async with sess.get(proxy_url, headers=req_headers) as upstream:
                    ct = upstream.headers.get("Content-Type", "")
                    _cl = int(upstream.headers.get("Content-Length", "0") or "0")
                    if upstream.status in (200, 206) and ct.startswith("audio/") and _cl > 0:
                        hdrs = _proxy_stream_headers(upstream.headers, ct, range_header)
                        if is_head:
                            return aiohttp_web.Response(status=upstream.status, headers=hdrs)
                        resp = aiohttp_web.StreamResponse(status=upstream.status, headers=hdrs)
                        await resp.prepare(request)
                        async for chunk in upstream.content.iter_chunked(65536):
                            await resp.write(chunk)
                        return resp
        except Exception as pe:
            log.warning("player stream pyrogram proxy failed: %s", pe)
        return aiohttp_web.Response(status=404)

    file_path = tg_file.file_path or ""
    if file_path and not file_path.startswith("/"):
        _abs = f"/var/lib/telegram-bot-api/{settings.BOT_TOKEN}/{file_path}"
        if os.path.exists(_abs):
            file_path = _abs
        else:
            _deadline = asyncio.get_running_loop().time() + 15.0
            while asyncio.get_running_loop().time() < _deadline:
                await asyncio.sleep(0.25)
                if os.path.exists(_abs):
                    file_path = _abs
                    break

    _rel_path = file_path
    if file_path.startswith("/"):
        _token_prefix = f"/var/lib/telegram-bot-api/{settings.BOT_TOKEN}/"
        if file_path.startswith(_token_prefix):
            _rel_path = file_path[len(_token_prefix):]
        if os.path.exists(file_path) and not os.access(file_path, os.R_OK):
            log.warning("player stream local file not readable by uid=%d gids=%s: %s", os.getuid(), os.getgroups(), file_path)

    if file_path.startswith("/") and os.path.exists(file_path) and os.access(file_path, os.R_OK):
        if not is_head:
            _spawn_bg_task(_bg_upload_to_minio(file_id, bot, file_path))
        mime = _mime_from_path(file_path)
        file_size = os.stat(file_path).st_size

        try:
            byte_range = parse_byte_range(range_header, file_size)
        except InvalidRangeError:
            return aiohttp_web.Response(
                status=416,
                headers={"Content-Range": f"bytes */{file_size}"},
            )

        if byte_range is not None:
            start, end = byte_range
            length = end - start + 1
            if is_head:
                hdrs = {
                    "Content-Type": mime,
                    "Content-Length": str(length),
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Accept-Ranges": "bytes",
                    "Cache-Control": _STREAM_CACHE_CONTROL,
                }
                return aiohttp_web.Response(status=206, headers=hdrs)
            async with aiofiles.open(file_path, "rb") as f:
                await f.seek(start)
                remaining = length
                first_chunk = b""
                if start == 0 and remaining > 0:
                    first_chunk = await f.read(min(_STREAM_CHUNK_SIZE, remaining))
                    if first_chunk:
                        mime = _sniff_audio_mime(first_chunk, mime)
                        remaining -= len(first_chunk)
                hdrs = {
                    "Content-Type": mime,
                    "Content-Length": str(length),
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Accept-Ranges": "bytes",
                    "Cache-Control": _STREAM_CACHE_CONTROL,
                }
                resp = aiohttp_web.StreamResponse(status=206, headers=hdrs)
                await resp.prepare(request)
                if first_chunk:
                    await resp.write(first_chunk)
                while remaining > 0:
                    chunk = await f.read(min(_STREAM_CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    await resp.write(chunk)
                    remaining -= len(chunk)
            return resp

        if is_head:
            hdrs = {
                "Content-Type": mime,
                "Content-Length": str(file_size),
                "Accept-Ranges": "bytes",
                "Cache-Control": _STREAM_CACHE_CONTROL,
            }
            return aiohttp_web.Response(status=200, headers=hdrs)
        async with aiofiles.open(file_path, "rb") as f:
            first_chunk = await f.read(_STREAM_CHUNK_SIZE)
            if first_chunk:
                mime = _sniff_audio_mime(first_chunk, mime)
            hdrs = {
                "Content-Type": mime,
                "Content-Length": str(file_size),
                "Accept-Ranges": "bytes",
                "Cache-Control": _STREAM_CACHE_CONTROL,
            }
            resp = aiohttp_web.StreamResponse(headers=hdrs)
            await resp.prepare(request)
            if first_chunk:
                await resp.write(first_chunk)
                while chunk := await f.read(_STREAM_CHUNK_SIZE):
                    await resp.write(chunk)
        return resp

    req_headers = {"Range": range_header} if range_header else {}
    if settings.LOCAL_API_URL and file_path:
        local_url = f"{settings.LOCAL_API_URL}/file/bot{settings.BOT_TOKEN}/{_rel_path}"
        try:
            async with http_session_ctx(request.app) as sess:
                async with sess.get(local_url, headers=req_headers) as upstream:
                    if upstream.status in (200, 206):
                        mime = _mime_from_path(file_path)
                        hdrs = _proxy_stream_headers(upstream.headers, mime, range_header)
                        if is_head:
                            return aiohttp_web.Response(status=upstream.status, headers=hdrs)
                        resp = aiohttp_web.StreamResponse(status=upstream.status, headers=hdrs)
                        await resp.prepare(request)
                        async for chunk in upstream.content.iter_chunked(65536):
                            await resp.write(chunk)
                        _spawn_bg_task(_bg_upload_to_minio(file_id, bot))
                        return resp
        except Exception as e:
            log.warning("player stream local proxy failed: %s", e)

    cdn_url = f"https://api.telegram.org/file/bot{settings.BOT_TOKEN}/{_rel_path}"
    try:
        async with http_session_ctx(request.app) as sess:
            async with sess.get(cdn_url, headers=req_headers) as upstream:
                if upstream.status in (200, 206):
                    mime = _mime_from_path(file_path)
                    hdrs = _proxy_stream_headers(upstream.headers, mime, range_header)
                    if is_head:
                        return aiohttp_web.Response(status=upstream.status, headers=hdrs)
                    resp = aiohttp_web.StreamResponse(status=upstream.status, headers=hdrs)
                    await resp.prepare(request)
                    async for chunk in upstream.content.iter_chunked(65536):
                        await resp.write(chunk)
                    return resp
                log.warning("player stream CDN returned %s", upstream.status)
    except Exception as e:
        log.warning("player stream CDN proxy failed: %s", e)
    return aiohttp_web.Response(status=502)


async def _api_player_thumb(request: aiohttp_web.Request) -> aiohttp_web.Response:
    """Proxy thumbnail image for a track by file_id (never leaks BOT_TOKEN via redirect)."""
    user_id, err = await authenticate_player_request(request, allow_query_tma=False, media=True)
    if err is not None:
        return err
    file_id = request.match_info["file_id"]
    audio_file_id = request.query.get("fid") or file_id

    owns_audio = await db.user_owns_file(user_id, audio_file_id)
    owns_file = owns_audio if file_id == audio_file_id else await db.user_owns_file(user_id, file_id)
    if not (owns_audio or owns_file):
        return aiohttp_web.Response(status=403, text='{"error":"forbidden"}', content_type="application/json")

    _custom = await db.get_track_custom_cover(user_id, audio_file_id)
    if _custom:
        _cf = pathlib.Path("/app/miniapp_dist/covers") / pathlib.Path(_custom).name
        if _cf.exists():
            cover_bytes = await asyncio.to_thread(_cf.read_bytes)
            return aiohttp_web.Response(
                body=cover_bytes,
                content_type="image/jpeg",
                headers={"Cache-Control": "no-store, no-cache"},
            )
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
        try:
            async with http_session_ctx(request.app, timeout=aiohttp.ClientTimeout(total=30)) as sess:
                async with sess.get(proxy_url) as upstream:
                    if upstream.status == 200:
                        data = await upstream.read()
                        ct = upstream.headers.get("Content-Type", "image/jpeg")
                        return aiohttp_web.Response(
                            body=data, content_type=ct,
                            headers={"Cache-Control": "private, max-age=86400"},
                        )
        except Exception as pe:
            log.warning("player thumb pyrogram proxy failed: %s", pe)
        return aiohttp_web.Response(status=404)

    file_path = tg_file.file_path or ""
    if file_path and not file_path.startswith("/"):
        _abs_th = f"/var/lib/telegram-bot-api/{settings.BOT_TOKEN}/{file_path}"
        if os.path.exists(_abs_th):
            file_path = _abs_th
    if file_path.startswith("/") and os.path.exists(file_path):
        if not os.access(file_path, os.R_OK):
            log.warning("player thumb local file not readable by uid=%d gids=%s: %s", os.getuid(), os.getgroups(), file_path)
        else:
            async with aiofiles.open(file_path, "rb") as f:
                data = await f.read()
            return aiohttp_web.Response(
                body=data, content_type="image/jpeg",
                headers={"Cache-Control": "private, max-age=86400"},
            )
    if settings.LOCAL_API_URL and file_path:
        local_url = f"{settings.LOCAL_API_URL}/file/bot{settings.BOT_TOKEN}/{file_path}"
        try:
            async with http_session_ctx(request.app, timeout=aiohttp.ClientTimeout(total=30)) as sess:
                async with sess.get(local_url) as upstream:
                    if upstream.status == 200:
                        data = await upstream.read()
                        ct = upstream.headers.get("Content-Type", "image/jpeg")
                        return aiohttp_web.Response(
                            body=data, content_type=ct,
                            headers={"Cache-Control": "private, max-age=86400"},
                        )
        except Exception as e:
            log.warning("player thumb proxy failed: %s", e)
    if file_path:
        cdn_url = f"https://api.telegram.org/file/bot{settings.BOT_TOKEN}/{file_path.lstrip('/')}"
        try:
            async with http_session_ctx(
                request.app, timeout=aiohttp.ClientTimeout(sock_connect=10, sock_read=20)
            ) as sess:
                async with sess.get(cdn_url) as upstream:
                    if upstream.status == 200:
                        data = await upstream.read()
                        ct = upstream.headers.get("Content-Type", "image/jpeg")
                        return aiohttp_web.Response(
                            body=data, content_type=ct,
                            headers={"Cache-Control": "private, max-age=86400"},
                        )
        except Exception as e:
            log.warning("player thumb CDN proxy failed: %s", e)
    return aiohttp_web.Response(status=404)
