"""Cross-platform metadata resolution without mandatory paid API keys.

Resolves single track URLs and public album/playlist URLs from:
- Spotify (spotipy API with anonymous open.spotify.com/embed fallback)
- Deezer (public api.deezer.com + deezer.page.link redirects)
- Apple Music (public itunes.apple.com/lookup)
- Yandex Music (ym_source / bot token / anonymous client fallback)
"""
import asyncio
import json
import logging
import re
import urllib.parse
import urllib.request
from typing import Any

from config import settings
from core.spotify_source import SpotifySource, _parse_spotify_item, fetch_spotify_embed_sync
from core.ym_source import YandexMusicSource

log = logging.getLogger(__name__)

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

_RE_DEEZER = re.compile(r"deezer\.com/(?:[a-z]{2}/)?(track|album|playlist)/(\d+)")
_RE_DEEZER_SHORT = re.compile(r"deezer\.page\.link/[^\s]+")
_RE_APPLE_TRACK_PARAM = re.compile(r"music\.apple\.com/(?:([a-z]{2})/)?(?:album|song)/[^?\s]+/[0-9]+.*[?&]i=(\d+)")
_RE_APPLE_SONG = re.compile(r"music\.apple\.com/(?:([a-z]{2})/)?song/[^/\s]+/(\d+)")
_RE_APPLE_ALBUM = re.compile(r"music\.apple\.com/(?:([a-z]{2})/)?album/[^/\s]+/(\d+)")
_RE_YM_TRACK = re.compile(r"music\.yandex\.(?:ru|com)/album/(\d+)/track/(\d+)")


def _http_get_json_sync(url: str, timeout: int = 10) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _resolve_redirect_sync(url: str, timeout: int = 8) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.geturl()


def _normalize_url(url: str) -> str:
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        return "https://" + url
    return url


# ── Deezer ────────────────────────────────────────────────────────────────────

def _deezer_track_sync(track_id: str) -> dict:
    data = _http_get_json_sync(f"https://api.deezer.com/track/{track_id}")
    if data.get("error"):
        raise ValueError(data["error"].get("message", "Deezer track error"))
    artist = (data.get("artist") or {}).get("name") or ""
    title = data.get("title") or ""
    duration = int(data["duration"]) if data.get("duration") else None
    return {"artist": artist, "title": title, "duration": duration}


def _deezer_collection_sync(kind: str, col_id: str) -> tuple[str, list[dict]]:
    data = _http_get_json_sync(f"https://api.deezer.com/{kind}/{col_id}")
    if data.get("error"):
        raise ValueError(data["error"].get("message", f"Deezer {kind} error"))
    title = data.get("title") or f"Deezer {kind}"
    tracks_obj = data.get("tracks") or {}
    items = list(tracks_obj.get("data") or [])
    next_url = tracks_obj.get("next")
    while next_url and len(items) < 1000:
        page = _http_get_json_sync(next_url)
        items.extend(page.get("data") or [])
        next_url = page.get("next")

    tracks: list[dict] = []
    for item in items:
        t_title = (item.get("title") or "").strip()
        t_artist = ((item.get("artist") or {}).get("name") or "").strip()
        if t_title:
            tracks.append({
                "artist": t_artist,
                "title": t_title,
                "duration": int(item["duration"]) if item.get("duration") else None,
            })
    return title, tracks


# ── Apple Music / iTunes Lookup ───────────────────────────────────────────────

def _apple_lookup_sync(item_id: str, country: str = "us", entity: str = "") -> list[dict]:
    params = {"id": item_id, "country": country or "us"}
    if entity:
        params["entity"] = entity
        params["limit"] = "200"
    url = "https://itunes.apple.com/lookup?" + urllib.parse.urlencode(params)
    data = _http_get_json_sync(url)
    return data.get("results") or []


def _apple_track_sync(track_id: str, country: str = "us") -> dict:
    results = _apple_lookup_sync(track_id, country=country)
    if not results and country != "us":
        results = _apple_lookup_sync(track_id, country="us")
    for r in results:
        if r.get("wrapperType") == "track" or r.get("kind") == "song":
            dur_ms = r.get("trackTimeMillis")
            return {
                "artist": (r.get("artistName") or "").strip(),
                "title": (r.get("trackName") or "").strip(),
                "duration": int(dur_ms // 1000) if dur_ms else None,
            }
    raise ValueError("Трек не найден в Apple Music.")


def _apple_album_sync(album_id: str, country: str = "us") -> tuple[str, list[dict]]:
    results = _apple_lookup_sync(album_id, country=country, entity="song")
    if len(results) <= 1 and country != "us":
        results = _apple_lookup_sync(album_id, country="us", entity="song")
    if not results:
        raise ValueError("Альбом не найден в Apple Music.")
    album_title = "Apple Music Album"
    tracks: list[dict] = []
    for r in results:
        if r.get("wrapperType") == "collection":
            album_title = r.get("collectionName") or album_title
        elif r.get("wrapperType") == "track" or r.get("kind") == "song":
            t_title = (r.get("trackName") or "").strip()
            t_artist = (r.get("artistName") or "").strip()
            dur_ms = r.get("trackTimeMillis")
            if t_title:
                tracks.append({
                    "artist": t_artist,
                    "title": t_title,
                    "duration": int(dur_ms // 1000) if dur_ms else None,
                })
    return album_title, tracks


# ── Yandex Music single track ─────────────────────────────────────────────────

def _ym_track_sync(album_id: str, track_id: str, token: str = "") -> dict:
    from yandex_music import Client

    client = Client(token).init() if token else Client().init()
    fetched = client.tracks([f"{track_id}:{album_id}"])
    if not fetched:
        fetched = client.tracks([track_id])
    if not fetched or fetched[0] is None:
        raise ValueError("Трек Яндекс Музыки не найден.")
    t = fetched[0]
    artist = ", ".join(a.name for a in t.artists) if t.artists else ""
    dur_ms = getattr(t, "duration_ms", None)
    return {
        "artist": artist,
        "title": t.title or "",
        "duration": int(dur_ms // 1000) if dur_ms else None,
    }


# ── Public async entry points ─────────────────────────────────────────────────

async def resolve_track_url(url: str, *, ym_token: str = "") -> dict:
    """Resolve a single-track URL (Spotify/Apple/Deezer/YM) to {'artist', 'title', 'duration'}."""
    norm = _normalize_url(url)

    if _RE_DEEZER_SHORT.search(norm):
        norm = await asyncio.to_thread(_resolve_redirect_sync, norm)

    sp = _parse_spotify_item(norm)
    if sp and sp[0] == "track":
        src = SpotifySource(settings.SPOTIFY_CLIENT_ID, settings.SPOTIFY_CLIENT_SECRET)
        return await src.get_track(norm)

    m_dz = _RE_DEEZER.search(norm)
    if m_dz and m_dz.group(1) == "track":
        return await asyncio.to_thread(_deezer_track_sync, m_dz.group(2))

    m_ap = _RE_APPLE_TRACK_PARAM.search(norm)
    if m_ap:
        return await asyncio.to_thread(_apple_track_sync, m_ap.group(2), m_ap.group(1) or "us")

    m_as = _RE_APPLE_SONG.search(norm)
    if m_as:
        return await asyncio.to_thread(_apple_track_sync, m_as.group(2), m_as.group(1) or "us")

    m_ym = _RE_YM_TRACK.search(norm)
    if m_ym:
        token = settings.YM_BOT_TOKEN or ym_token
        return await asyncio.to_thread(_ym_track_sync, m_ym.group(1), m_ym.group(2), token)

    raise ValueError("Неподдерживаемая ссылка на трек.")


async def resolve_collection_url(url: str) -> tuple[str, list[dict]]:
    """Resolve an external album/playlist URL (Deezer / Apple Music / Spotify) to (title, tracks)."""
    norm = _normalize_url(url)

    if _RE_DEEZER_SHORT.search(norm):
        norm = await asyncio.to_thread(_resolve_redirect_sync, norm)

    m_dz = _RE_DEEZER.search(norm)
    if m_dz and m_dz.group(1) in ("album", "playlist"):
        return await asyncio.to_thread(_deezer_collection_sync, m_dz.group(1), m_dz.group(2))

    m_aa = _RE_APPLE_ALBUM.search(norm)
    if m_aa:
        return await asyncio.to_thread(_apple_album_sync, m_aa.group(2), m_aa.group(1) or "us")

    sp = _parse_spotify_item(norm)
    if sp:
        src = SpotifySource(settings.SPOTIFY_CLIENT_ID, settings.SPOTIFY_CLIENT_SECRET)
        return await src.get_playlist(norm)

    raise ValueError("Неподдерживаемая ссылка на альбом или плейлист.")
