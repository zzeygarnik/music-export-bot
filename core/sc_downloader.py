import asyncio
import glob
import logging
import os
import re
import subprocess
import time
import uuid
from dataclasses import dataclass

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


def _is_youtube_url(url: str) -> bool:
    return any(h in url for h in ("youtube.com", "youtu.be", "music.youtube.com"))


def _is_soundcloud_url(url: str) -> bool:
    return any(h in url for h in ("soundcloud.com", "on.soundcloud.com", "snd.sc"))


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
    """Return yt-dlp cookiefile option for YouTube (prefers YT_COOKIE_FILE, falls back to SC_COOKIE_FILE)."""
    f = settings.YT_COOKIE_FILE or settings.SC_COOKIE_FILE
    return {"cookiefile": f} if f else {}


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

    # extract_flat breaks scsearch (entries come back without webpage_url).
    # Without it yt-dlp fully resolves each result — slower but reliable.
    ban_logger = _BanCapturingLogger()
    opts = {
        "quiet": False,
        "no_warnings": False,
        "noplaylist": False,
        "ignoreerrors": True,
        "logger": ban_logger,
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

    # With ignoreerrors=True yt-dlp swallows 403/429 and returns None — detect via logger
    if ban_logger.has_ban():
        ban_msg = next(m for m in ban_logger.captured if _is_ban_error(m))
        raise SCBanError(f"Ban detected during {platform.upper()} search: {ban_msg}")

    if not info:
        log.warning("%s search: extract_info returned None for query=%r", platform.upper(), query)
        return []

    entries = info.get("entries") or []
    if not entries:
        log.warning("%s search: no entries for query=%r, info keys=%s", platform.upper(), query, list(info.keys()))
        return []

    results: list[SCResult] = []
    for entry in entries:
        if not entry:
            continue
        url = entry.get("webpage_url") or entry.get("url") or ""
        if not url:
            log.debug("%s search: entry without url, title=%r", platform.upper(), entry.get("title"))
            continue
        results.append(SCResult(
            url=url,
            title=entry.get("title") or "",
            artist=entry.get("uploader") or entry.get("channel") or "",
            duration=int(entry.get("duration") or 0),
        ))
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
            if _is_ban_error(str(e)) or idx == len(attempts) - 1:
                if _is_ban_error(str(e)):
                    _raise_ban_or_geo(str(e), e)
                raise
            log.info("YT extraction without cookies failed (%s), retrying with yt_cookies", e)


def _download_sync(url: str, output_template: str) -> tuple[str, dict]:
    # No FFmpegExtractAudio — SoundCloud already serves mp3/m4a natively.
    # Re-encoding adds CPU time and inflates file size without quality gain.
    # For YouTube: prefer format 140 (native m4a/128kbps) — WebM/Opus breaks
    # seeking on iOS Telegram. m4a is always seekable.
    is_yt = _is_youtube_url(url)
    yt_audio_format = "140/bestaudio[ext=m4a]/bestaudio/best" if is_yt else "bestaudio/best"
    base_opts = {
        "quiet": True,
        "no_warnings": True,
        "format": yt_audio_format,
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


async def download(url: str, user_id: int) -> tuple[str, dict]:
    """Download audio from url, return (file_path, metadata). Retries once on failure."""
    last_exc: Exception | None = None
    for attempt in range(2):
        output_template = f"/tmp/sc_{user_id}_{uuid.uuid4().hex[:12]}"
        try:
            ext, meta = await asyncio.to_thread(_download_sync, url, output_template)
            path = f"{output_template}.{ext}"
            thumbnail_url = meta.pop("thumbnail_url", "")
            meta = await asyncio.to_thread(_fix_metadata_sync, path, meta)
            cover_path = await _embed_cover_async(path, thumbnail_url)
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

    return {"artist": artist, "title": title, "duration": meta.get("duration", 0)}


def _embed_cover_sync(path: str, cover_bytes: bytes) -> None:
    """Embed cover art into audio file using mutagen. Silent on failure."""
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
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
                data=cover_bytes,
            ))
            tags.save(path)
        elif ext in ("m4a", "mp4"):
            from mutagen.mp4 import MP4, MP4Cover
            audio = MP4(path)
            audio["covr"] = [MP4Cover(cover_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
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
