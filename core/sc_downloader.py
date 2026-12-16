import asyncio
import glob
import logging
import os
import subprocess
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit

from config import settings

log = logging.getLogger(__name__)


class SCBanError(Exception):
    """Raised when the error indicates an IP ban or rate-limit (not a per-track access error)."""


class GeoBlockError(SCBanError):
    """Raised when a YouTube video is geo-blocked in the server's country."""


# Active proxy for SC downloads; empty string = use server's main IP.
# Managed externally by bot/handlers/common.py proxy rotation logic.
_active_proxy: str = ""
# Active proxy for YouTube downloads; independent from SC proxy.
_yt_active_proxy: str = ""


def set_active_proxy(proxy: str) -> None:
    global _active_proxy
    _active_proxy = proxy


def get_active_proxy() -> str:
    return _active_proxy


def set_yt_active_proxy(proxy: str) -> None:
    global _yt_active_proxy
    _yt_active_proxy = proxy


def get_yt_active_proxy() -> str:
    return _yt_active_proxy


def _proxy_opts() -> dict:
    """Return yt-dlp proxy option based on the currently active SC proxy."""
    proxy = _active_proxy
    return {"proxy": proxy} if proxy else {}


_YT_HOSTS = frozenset({"youtube.com", "youtu.be", "music.youtube.com", "m.youtube.com"})
_SC_HOSTS = frozenset({"soundcloud.com", "on.soundcloud.com", "m.soundcloud.com", "snd.sc"})


def _url_host(url: str) -> str:
    if not url:
        return ""
    candidate = url if "://" in url else f"https://{url}"
    try:
        host = (urlsplit(candidate).hostname or "").lower()
    except ValueError:
        return ""
    return host.removeprefix("www.")


def _is_youtube_url(url: str) -> bool:
    host = _url_host(url)
    return host in _YT_HOSTS or host.endswith(".youtube.com")


def _is_soundcloud_url(url: str) -> bool:
    host = _url_host(url)
    return host in _SC_HOSTS or host.endswith(".soundcloud.com")


def _is_yt_bot_check(msg: str) -> bool:
    low = msg.lower()
    return (
        "sign in to confirm you're not a bot" in low
        or "sign in to confirm you\u2019re not a bot" in low
    )


def _url_proxy_opts(url: str = "") -> dict:
    """Return correct proxy opts based on URL platform: SC proxy for SC, YT proxy for YT."""
    if url and _is_youtube_url(url):
        return {"proxy": _yt_active_proxy} if _yt_active_proxy else {}
    if not url or _is_soundcloud_url(url):
        return _proxy_opts()
    return {}


def _is_geo_error(msg: str) -> bool:
    """Return True if the error is a geo-restriction (video not available in server's country)."""
    msg_low = msg.lower()
    return (
        "not available in your country" in msg_low
        or "not made this video available in your country" in msg_low
        or "this video is not available in your country" in msg_low
        or "blocked it in your country" in msg_low
    )


def _is_ban_error(msg: str) -> bool:
    """Return True if the yt-dlp error looks like an IP ban, rate-limit, or geo-block."""
    msg_low = msg.lower()
    # 429 = rate limiting, almost certainly IP-based
    if "http error 429" in msg_low or "too many requests" in msg_low:
        return True
    # 403 on the *webpage* (not on the track audio itself) = likely IP ban
    if "unable to download webpage" in msg_low and "403" in msg_low:
        return True
    # Geo-restriction → try proxy
    if _is_geo_error(msg):
        return True
    return False


def _raise_ban_or_geo(err_str: str, original: Exception) -> None:
    """Raise GeoBlockError for geo-blocks, SCBanError for other bans."""
    if _is_geo_error(err_str):
        raise GeoBlockError(err_str) from original
    raise SCBanError(err_str) from original


def _cookie_opts() -> dict:
    """Return yt-dlp cookiefile option if SC_COOKIE_FILE is configured."""
    return {"cookiefile": settings.SC_COOKIE_FILE} if settings.SC_COOKIE_FILE else {}


def _yt_cookie_opts() -> dict:
    """Return yt-dlp cookiefile option for YouTube (never falls back to SoundCloud cookies)."""
    return {"cookiefile": settings.YT_COOKIE_FILE} if settings.YT_COOKIE_FILE else {}


def _yt_js_opts() -> dict:
    """Return js_runtimes option for YouTube to enable node-based JS challenge solving."""
    return {"js_runtimes": {"node": {}}}


@dataclass
class SCResult:
    url: str
    title: str
    artist: str
    duration: int  # seconds


class _BanCapturingLogger:
    """Custom yt-dlp logger that captures error/warning messages for ban detection.

    With ignoreerrors=True, yt-dlp swallows DownloadError internally and never raises —
    so we must intercept the printed messages to detect IP bans.
    """
    def __init__(self) -> None:
        self.captured: list[str] = []

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        self.captured.append(msg)

    def error(self, msg: str) -> None:
        self.captured.append(msg)

    def has_ban(self) -> bool:
        return any(_is_ban_error(m) for m in self.captured)


def _search_sync(query: str, max_results: int = 5, platform: str = "sc") -> list[SCResult]:
    import yt_dlp  # lazy import — optional dep

    # extract_flat="in_playlist" makes ytsearch 10-20x faster (~0.5s instead of ~12s)
    # while preserving id/title/uploader/duration; scsearch still needs full extraction
    # because flat SC entries omit webpage_url.
    ban_logger = _BanCapturingLogger()
    opts = {
        "quiet": False,
        "no_warnings": False,
        "noplaylist": False,
        "ignoreerrors": True,
        "socket_timeout": 15,
        "logger": ban_logger,
        **({"extract_flat": "in_playlist"} if platform == "yt" else {}),
        **(_proxy_opts() if platform == "sc" else ({"proxy": _yt_active_proxy} if _yt_active_proxy else {})),
        **(_cookie_opts() if platform == "sc" else {}),
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"{platform}search{max_results}:{query}", download=False)
    except yt_dlp.utils.DownloadError as e:
        if _is_ban_error(str(e)):
            _raise_ban_or_geo(str(e), e)
        raise

    entries = (info.get("entries") or []) if info else []
    results: list[SCResult] = []
    for entry in entries:
        if not entry:
            continue
        url = entry.get("webpage_url") or entry.get("url") or entry.get("id") or ""
        if not url:
            log.debug("%s search: entry without url, title=%r", platform.upper(), entry.get("title"))
            continue
        if platform == "yt" and not url.startswith("http"):
            url = f"https://www.youtube.com/watch?v={url}"
        results.append(SCResult(
            url=url,
            title=entry.get("title") or "",
            artist=entry.get("uploader") or entry.get("channel") or "",
            duration=int(entry.get("duration") or 0),
        ))

    # Only treat logger ban/geo errors as fatal if we got ZERO usable results —
    # a single geo-blocked video in ytsearch5 must not discard the other 4 tracks.
    if not results and ban_logger.has_ban():
        ban_msg = next(m for m in ban_logger.captured if _is_ban_error(m))
        _raise_ban_or_geo(f"Ban detected during {platform.upper()} search: {ban_msg}", SCBanError(ban_msg))

    if not info:
        log.warning("%s search: extract_info returned None for query=%r", platform.upper(), query)
        return []
    if not results:
        log.warning("%s search: no entries for query=%r, info keys=%s", platform.upper(), query, list(info.keys()))
        return []

    log.info("%s search query=%r → %d results", platform.upper(), query, len(results))
    return results


def _yt_extract_with_cookie_fallback(
    url: str,
    base_opts: dict,
    *,
    download: bool,
) -> dict | None:
    """Run yt-dlp extract_info; for YouTube try without cookies first to avoid SABR-only accounts,
    falling back to YT cookies if anonymous extraction fails (e.g. age/bot check)."""
    import yt_dlp

    is_yt = _is_youtube_url(url)
    is_sc = _is_soundcloud_url(url)
    cookie_opts = _yt_cookie_opts() if is_yt else (_cookie_opts() if is_sc else {})
    if is_yt:
        attempts = [{}, cookie_opts] if cookie_opts else [{}]
    elif is_sc:
        attempts = [cookie_opts] if cookie_opts else [{}]
    else:
        attempts = [{}]

    for idx, extra_opts in enumerate(attempts):
        try:
            with yt_dlp.YoutubeDL({**base_opts, **extra_opts}) as ydl:
                return ydl.extract_info(url, download=download)
        except yt_dlp.utils.DownloadError as e:
            err_str = str(e)
            is_last = idx == len(attempts) - 1
            if _is_ban_error(err_str):
                _raise_ban_or_geo(err_str, e)
            if is_last:
                if is_yt and _is_yt_bot_check(err_str):
                    raise SCBanError(err_str) from e
                raise
            log.info("YT extraction without cookies failed (%s), retrying with yt_cookies", e)


def _download_sync(url: str, output_template: str) -> tuple[str, dict]:
    # Prefer native mp3/m4a streams without unnecessary re-encoding:
    # - YouTube: format 140 (native m4a/128k AAC) is seekable on iOS Telegram & Safari.
    # - SoundCloud: prefer mp3/m4a (128k/160k) over 64k hls_opus.
    is_yt = _is_youtube_url(url)
    is_sc = _is_soundcloud_url(url)
    if is_yt:
        audio_format = "140/bestaudio[ext=m4a]/bestaudio/best"
    elif is_sc:
        audio_format = "bestaudio[ext=mp3]/bestaudio[ext=m4a]/bestaudio/best"
    else:
        audio_format = "bestaudio/best"
    base_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 15,
        "format": audio_format,
        "outtmpl": output_template + ".%(ext)s",
        **_url_proxy_opts(url),
        **(_yt_js_opts() if is_yt else {}),
    }
    info = _yt_extract_with_cookie_fallback(url, base_opts, download=True)

    ext = (info.get("ext") or "mp3") if info else "mp3"
    meta: dict = {}
    if info:
        meta["title"] = info.get("title") or ""
        meta["artist"] = info.get("uploader") or info.get("channel") or ""
        meta["duration"] = int(info.get("duration") or 0)
        meta["thumbnail_url"] = info.get("thumbnail") or ""
    return ext, meta


def _extract_url_info_sync(url: str) -> dict:
    # extract_flat="in_playlist" → single tracks fully resolved, playlist entries flattened
    is_yt = _is_youtube_url(url)
    base_opts = {
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 15,
        "extract_flat": "in_playlist",
        **({"format": "140/bestaudio[ext=m4a]/bestaudio/best"} if is_yt else {}),
        **_url_proxy_opts(url),
        **(_yt_js_opts() if is_yt else {}),
    }
    info = _yt_extract_with_cookie_fallback(url, base_opts, download=False)
    return info or {}


async def search(query: str, max_results: int = 5) -> list[SCResult]:
    """Search SoundCloud, return up to max_results SCResult objects."""
    return await asyncio.to_thread(_search_sync, query, max_results, "sc")


async def search_youtube(query: str, max_results: int = 5) -> list[SCResult]:
    """Search YouTube, return up to max_results SCResult objects."""
    return await asyncio.to_thread(_search_sync, query, max_results, "yt")


def _cleanup_download_artifacts(output_template: str) -> None:
    """Remove any audio, .part, remux, or cover files produced for output_template."""
    for p in glob.glob(f"{output_template}*"):
        try:
            os.remove(p)
        except OSError:
            pass


def _transcode_to_m4a_sync(path: str) -> str:
    """Convert non-iOS-seekable WebM/Opus fallback streams to faststart M4A (AAC 128k)."""
    out_path = path.rsplit(".", 1)[0] + ".m4a"
    try:
        r = subprocess.run(
            [
                "ffmpeg", "-y", "-i", path, "-vn",
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart", out_path,
            ],
            capture_output=True,
            timeout=120,
        )
        if r.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            try:
                os.remove(path)
            except OSError:
                pass
            return out_path
        log.warning("ffmpeg webm->m4a transcode failed: %s", r.stderr.decode(errors="replace")[-300:])
    except Exception as e:
        log.warning("ffmpeg webm->m4a transcode error for %s: %s", path, e)
    if os.path.exists(out_path):
        try:
            os.remove(out_path)
        except OSError:
            pass
    return path


async def download(url: str, user_id: int, *, skip_cover: bool = False) -> tuple[str, dict]:
    """Download audio from url, return (file_path, metadata). Retries once on failure."""
    last_exc: Exception | None = None
    is_yt = _is_youtube_url(url)
    for attempt in range(2):
        output_template = f"/tmp/sc_{user_id}_{uuid.uuid4().hex[:12]}"
        try:
            ext, meta = await asyncio.to_thread(_download_sync, url, output_template)
            path = f"{output_template}.{ext}"
            if is_yt and ext.lower() in ("webm", "opus"):
                path = await asyncio.to_thread(_transcode_to_m4a_sync, path)
            thumbnail_url = meta.pop("thumbnail_url", "")
            meta = await asyncio.to_thread(_fix_metadata_sync, path, meta)
            cover_path = "" if skip_cover else await _embed_cover_async(path, thumbnail_url)
            meta["cover_path"] = cover_path
            return path, meta
        except asyncio.CancelledError:
            _cleanup_download_artifacts(output_template)
            raise
        except SCBanError:
            _cleanup_download_artifacts(output_template)
            raise  # don't retry ban errors — proxy rotation logic handles retries
        except Exception as e:
            _cleanup_download_artifacts(output_template)
            last_exc = e
            if attempt == 0:
                log.warning("Download attempt 1 failed url=%s: %s — retrying in 3s", url, e)
                await asyncio.sleep(3)
    raise last_exc  # type: ignore[misc]


def _remux_mp3_sync(path: str) -> None:
    """
    Remux MP3 in-place via ffmpeg to add Xing/Info VBR header (TOC).
    Without it iOS Telegram cannot seek backwards in VBR MP3 files.
    Silently skips if ffmpeg is unavailable or fails.
    """
    tmp = path + ".remux.mp3"
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-i", path, "-c:a", "copy", "-write_xing", "1", tmp],
            capture_output=True,
            timeout=60,
        )
        if r.returncode == 0:
            os.replace(tmp, path)
        else:
            log.debug("ffmpeg remux non-zero: %s", r.stderr.decode(errors="replace")[-300:])
    except FileNotFoundError:
        pass  # ffmpeg not available
    except Exception as e:
        log.debug("ffmpeg remux failed %s: %s", path, e)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _fix_metadata_sync(path: str, meta: dict) -> dict:
    """
    Read embedded tags from the downloaded file, fix artist/title if needed,
    write corrected tags back. Returns updated meta dict.
    """
    artist = (meta.get("artist") or "").strip()
    title = (meta.get("title") or "").strip()
    duration = int(meta.get("duration") or 0)

    try:
        import mutagen
        audio = mutagen.File(path, easy=True)
        if audio is not None:
            tag_artist = ((audio.get("artist") or [""])[0] or "").strip()
            tag_title = ((audio.get("title") or [""])[0] or "").strip()
            if tag_title:
                title = tag_title
            if tag_artist:
                artist = tag_artist
            if duration <= 0 and getattr(audio, "info", None) and getattr(audio.info, "length", 0):
                duration = int(round(audio.info.length))
    except Exception:
        pass

    # If artist is still missing but title looks like "Artist - Title", split it
    if not artist and " - " in title:
        left, right = title.split(" - ", 1)
        artist = left.strip()
        title = right.strip()

    # Write corrected tags back to file
    if artist or title:
        try:
            import mutagen
            audio = mutagen.File(path, easy=True)
            if audio is not None:
                if title:
                    audio["title"] = title
                if artist:
                    audio["artist"] = artist
                audio.save()
        except Exception:
            pass

    # Remux MP3 to add Xing/Info VBR header — enables backward seeking on iOS Telegram
    if path.lower().endswith(".mp3"):
        _remux_mp3_sync(path)

    return {"artist": artist, "title": title, "duration": duration}


def _normalize_jpeg_sync(image_bytes: bytes) -> bytes:
    """Convert arbitrary image bytes (WebP, PNG, etc.) into valid RGB JPEG for tag embedding."""
    if not image_bytes:
        return image_bytes
    # Already a JPEG (SOI marker FF D8 FF)
    if image_bytes[:3] == b"\xff\xd8\xff":
        return image_bytes
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        return buf.getvalue()
    except Exception:
        return image_bytes


def _embed_cover_sync(path: str, cover_bytes: bytes) -> None:
    """Embed cover art into audio file using mutagen as valid JPEG. Silent on failure."""
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    jpeg_bytes = _normalize_jpeg_sync(cover_bytes)
    try:
        if ext == "mp3":
            from mutagen.id3 import ID3, APIC
            from mutagen.id3 import error as ID3Error
            try:
                tags = ID3(path)
            except ID3Error:
                tags = ID3()
            tags.delall("APIC")
            tags.add(APIC(
                encoding=3,
                mime="image/jpeg",
                type=3,
                desc="Cover",
                data=jpeg_bytes,
            ))
            tags.save(path)
        elif ext in ("m4a", "mp4"):
            from mutagen.mp4 import MP4, MP4Cover
            audio = MP4(path)
            audio["covr"] = [MP4Cover(jpeg_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
            audio.save()
    except Exception as e:
        log.debug("Cover embed failed for %s: %s", path, e)


async def _embed_cover_async(path: str, thumbnail_url: str) -> str:
    """Fetch thumbnail URL, embed as cover art, save as temp jpg. Returns cover jpg path or ''."""
    if not thumbnail_url:
        return ""
    cover_path = ""
    try:
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.get(
                thumbnail_url,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 200:
                    cover_bytes = await resp.read()
                    await asyncio.to_thread(_embed_cover_sync, path, cover_bytes)
                    cover_path = path.rsplit(".", 1)[0] + "_cover.jpg"
                    try:
                        resized = await asyncio.to_thread(resize_for_telegram_sync, cover_bytes)
                        await asyncio.to_thread(_write_bytes_sync, cover_path, resized)
                    except Exception:
                        cover_path = ""
    except Exception as e:
        log.debug("Cover fetch/embed failed url=%s path=%s: %s", thumbnail_url, path, e)
    return cover_path


def _write_tags_sync(path: str, artist: str, title: str) -> None:
    try:
        import mutagen
        audio = mutagen.File(path, easy=True)
        if audio is not None:
            if title:
                audio["title"] = title
            if artist:
                audio["artist"] = artist
            audio.save()
    except Exception:
        pass


async def apply_canonical_metadata(
    path: str,
    artist: str,
    title: str,
    *,
    cover_url: str = "",
    existing_cover_path: str = "",
) -> str:
    """Write canonical artist/title tags and prefer official square cover_url if available."""
    if artist or title:
        await asyncio.to_thread(_write_tags_sync, path, artist, title)
    if cover_url:
        new_cover = await _embed_cover_async(path, cover_url)
        if new_cover:
            if existing_cover_path and existing_cover_path != new_cover and os.path.exists(existing_cover_path):
                try:
                    os.remove(existing_cover_path)
                except OSError:
                    pass
            return new_cover
    return existing_cover_path


def _write_bytes_sync(path: str, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)


def resize_for_telegram_sync(image_bytes: bytes) -> bytes:
    """Resize image to max 320×320 JPEG ≤200KB — required for Telegram thumbnail= param (iOS strict)."""
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        img.thumbnail((320, 320), Image.LANCZOS)
        quality = 85
        while True:
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality)
            if buf.tell() <= 200 * 1024 or quality <= 30:
                return buf.getvalue()
            quality -= 10
    except Exception:
        return image_bytes


def _check_main_ip_sync() -> bool:
    """Probe SoundCloud via main IP (no proxy). Returns True only if search succeeds without ban."""
    import yt_dlp
    ban_logger = _BanCapturingLogger()
    opts = {
        "quiet": True,
        "no_warnings": False,
        "noplaylist": True,
        "ignoreerrors": True,
        "socket_timeout": 10,
        "logger": ban_logger,
        # intentionally no proxy — testing main IP regardless of _active_proxy
        **_cookie_opts(),
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info("scsearch1:test", download=False)
    except Exception as exc:
        log.warning("SC main IP probe failed with exception: %s", exc)
        return False
    if ban_logger.has_ban() or not info:
        return False
    entries = [e for e in (info.get("entries") or []) if e]
    return bool(entries)


async def check_main_ip() -> bool:
    """Async wrapper for _check_main_ip_sync."""
    return await asyncio.to_thread(_check_main_ip_sync)


async def extract_url_info(url: str) -> dict:
    """
    Inspect a URL without downloading.
    Returns {"type": "track", "result": SCResult}
          or {"type": "playlist", "title": str, "entries": list[SCResult]}
    Raises ValueError on unsupported URL or extraction failure.
    Supports SoundCloud and YouTube / YouTube Music URLs.
    """
    raw = await asyncio.to_thread(_extract_url_info_sync, url)
    if not raw:
        raise ValueError("No info returned for URL")

    if raw.get("entries") is not None:
        entries: list[SCResult] = []
        for e in (raw.get("entries") or []):
            if not e:
                continue
            track_url = e.get("webpage_url") or e.get("url") or ""
            # extract_flat returns bare video ID (e.g. "dQw4w9WgXcQ") for YT playlists.
            # Without "youtube.com" in the URL, _is_youtube_url() returns False →
            # wrong format/cookies/proxy → yt-dlp picks "best" (video) instead of audio.
            if track_url and not track_url.startswith("http") and _is_youtube_url(url):
                track_url = f"https://www.youtube.com/watch?v={track_url}"
            if not track_url:
                continue
            entries.append(SCResult(
                url=track_url,
                title=e.get("title") or "",
                artist=e.get("uploader") or e.get("channel") or "",
                duration=int(e.get("duration") or 0),
            ))
        return {
            "type": "playlist",
            "title": raw.get("title") or raw.get("playlist_title") or "плейлист",
            "entries": entries,
        }
    else:
        return {
            "type": "track",
            "result": SCResult(
                url=url,
                title=raw.get("title") or "",
                artist=raw.get("uploader") or raw.get("channel") or "",
                duration=int(raw.get("duration") or 0),
            ),
        }
