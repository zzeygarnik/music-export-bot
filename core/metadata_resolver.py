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
from core.spotify_source import SpotifySource, _parse_spotify_item

log = logging.getLogger(__name__)

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

_RE_DEEZER = re.compile(r"deezer\.com/(?:[a-z]{2}/)?(track|album|playlist)/(\d+)")
_RE_DEEZER_SHORT = re.compile(r"(?:deezer\.page\.link|link\.deezer\.com)/[^\s]+")
_RE_SPOTIFY_SHORT = re.compile(r"spotify\.link/[^\s]+")
_RE_APPLE_TRACK_PARAM = re.compile(r"music\.apple\.com/(?:([a-z]{2})/)?(?:album|song)/(?:[^?\s]+/)?[0-9]+.*[?&]i=(\d+)")
_RE_APPLE_SONG = re.compile(r"music\.apple\.com/(?:([a-z]{2})/)?song/(?:[^/\s]+/)?(\d+)")
_RE_APPLE_ALBUM = re.compile(r"music\.apple\.com/(?:([a-z]{2})/)?album/(?:[^/\s]+/)?(\d+)")
_RE_YM_TRACK = re.compile(r"music\.yandex\.(?:ru|com)(?:/album/(\d+))?/track/(\d+)")

_VARIANT_KEYWORDS = (
    "slowed", "reverb", "nightcore", "8d", "sped up", "karaoke",
    "instrumental", "remix", "bootleg", "mashup", "live", "acoustic",
    "cover", "concert", "mix", "edit", "tribute",
)
_RE_VARIANT_KEYWORD = re.compile(
    r"(?<!\w)(?:" + "|".join(re.escape(k) for k in _VARIANT_KEYWORDS) + r")(?!\w)",
    re.IGNORECASE,
)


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
    album_obj = data.get("album") or {}
    cover_url = album_obj.get("cover_xl") or album_obj.get("cover_big") or ""
    return {"artist": artist, "title": title, "duration": duration, "cover_url": cover_url}


def _deezer_collection_sync(kind: str, col_id: str) -> tuple[str, list[dict]]:
    data = _http_get_json_sync(f"https://api.deezer.com/{kind}/{col_id}")
    if data.get("error"):
        raise ValueError(data["error"].get("message", f"Deezer {kind} error"))
    title = data.get("title") or f"Deezer {kind}"
    col_cover = data.get("cover_xl") or data.get("cover_big") or ""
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
        album_obj = item.get("album") or {}
        t_cover = album_obj.get("cover_xl") or album_obj.get("cover_big") or col_cover
        if t_title:
            tracks.append({
                "artist": t_artist,
                "title": t_title,
                "duration": int(item["duration"]) if item.get("duration") else None,
                "cover_url": t_cover,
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
            art = (r.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
            return {
                "artist": (r.get("artistName") or "").strip(),
                "title": (r.get("trackName") or "").strip(),
                "duration": int(dur_ms // 1000) if dur_ms else None,
                "cover_url": art,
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
            art = (r.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
            if t_title:
                tracks.append({
                    "artist": t_artist,
                    "title": t_title,
                    "duration": int(dur_ms // 1000) if dur_ms else None,
                    "cover_url": art,
                })
    return album_title, tracks


# ── Yandex Music single track ─────────────────────────────────────────────────

def _extract_meta_content(body: str, key: str) -> str:
    import html as _html
    m = re.search(
        rf'<meta[^>]+(?:property|name)=["\']{re.escape(key)}["\'][^>]+content=(["\'])(.*?)\1',
        body,
        re.DOTALL,
    )
    if not m:
        m = re.search(
            rf'<meta[^>]+content=(["\'])(.*?)\1[^>]+(?:property|name)=["\']{re.escape(key)}["\']',
            body,
            re.DOTALL,
        )
    return _html.unescape(m.group(2)).strip() if m else ""


def _ym_track_ssr_sync(album_id: str, track_id: str) -> dict:
    """Fetch public Yandex Music track metadata + 1000x1000 cover via TelegramBot SSR OpenGraph."""
    path = f"/album/{album_id}/track/{track_id}" if album_id else f"/track/{track_id}"
    headers = {"User-Agent": "TelegramBot (like TwitterBot)", "Accept-Language": "ru-RU,ru;q=0.9"}

    last_err: Exception | None = None
    for domain in ("music.yandex.com", "music.yandex.ru"):
        try:
            req = urllib.request.Request(f"https://{domain}{path}", headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                body = resp.read().decode("utf-8", errors="ignore")
            title = _extract_meta_content(body, "og:title")
            og_desc = _extract_meta_content(body, "og:description")
            if not title or "Яндекс Музыка" in title or "•" not in og_desc:
                continue
            artist = og_desc.split("•", 1)[0].strip()
            cover_url = _extract_meta_content(body, "og:image")
            duration: int | None = None
            m_dur_ms = re.search(r'durationMs["\']?\s*:\s*(\d+)', body)
            if m_dur_ms:
                duration = int(int(m_dur_ms.group(1)) // 1000)
            else:
                meta_desc = _extract_meta_content(body, "description")
                m_mmss = re.search(r"(\d{1,2}):(\d{2})", meta_desc)
                if m_mmss:
                    duration = int(m_mmss.group(1)) * 60 + int(m_mmss.group(2))
            return {
                "artist": artist,
                "title": title,
                "duration": duration,
                "cover_url": cover_url,
            }
        except Exception as e:
            last_err = e

    raise ValueError(f"Не удалось получить метаданные трека Яндекс Музыки: {last_err or 'empty'}")


def _ym_track_sync(album_id: str, track_id: str, token: str = "") -> dict:
    if token:
        try:
            from yandex_music import Client

            client = Client(token).init()
            ref = f"{track_id}:{album_id}" if album_id else track_id
            fetched = [t for t in (client.tracks([ref]) or []) if t is not None]
            if not fetched and album_id:
                fetched = [t for t in (client.tracks([track_id]) or []) if t is not None]
            if fetched:
                t = fetched[0]
                artist = ", ".join(a.name for a in t.artists) if t.artists else ""
                dur_ms = getattr(t, "duration_ms", None)
                cover_uri = getattr(t, "cover_uri", None) or (
                    getattr(t.albums[0], "cover_uri", None) if t.albums else None
                )
                return {
                    "artist": artist,
                    "title": t.title or "",
                    "duration": int(dur_ms // 1000) if dur_ms else None,
                    "cover_url": f"https://{cover_uri.replace('%%', '600x600')}" if cover_uri else "",
                }
        except Exception as e:
            log.warning("YM API track fetch failed (%s), falling back to SSR OpenGraph", e)

    return _ym_track_ssr_sync(album_id, track_id)


# ── Public async entry points ─────────────────────────────────────────────────

async def resolve_track_url(url: str, *, ym_token: str = "") -> dict:
    """Resolve a single-track URL (Spotify/Apple/Deezer/YM) to {'artist', 'title', 'duration'}."""
    norm = _normalize_url(url)

    if _RE_DEEZER_SHORT.search(norm) or _RE_SPOTIFY_SHORT.search(norm):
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
        return await asyncio.to_thread(_ym_track_sync, m_ym.group(1) or "", m_ym.group(2), token)

    raise ValueError("Неподдерживаемая ссылка на трек.")


async def resolve_collection_url(url: str) -> tuple[str, list[dict]]:
    """Resolve an external album/playlist URL (Deezer / Apple Music / Spotify) to (title, tracks)."""
    norm = _normalize_url(url)

    if _RE_DEEZER_SHORT.search(norm) or _RE_SPOTIFY_SHORT.search(norm):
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


def _pick_metadata_hit(query: str, candidates: list[dict]) -> dict | None:
    from rapidfuzz import fuzz

    q_low = query.lower().strip()
    is_single_word = len(q_low.split()) == 1
    best_item: dict | None = None
    best_score = 0.0
    for c in candidates:
        full = f"{c['artist']} {c['title']}".lower().strip()
        if not full:
            continue
        title_low = (c.get("title") or "").lower().strip()
        artist_low = (c.get("artist") or "").lower().strip()
        if is_single_word:
            score = max(
                fuzz.ratio(q_low, title_low),
                fuzz.ratio(q_low, artist_low) * 0.9,
                fuzz.token_sort_ratio(q_low, full),
            )
        else:
            score = max(
                fuzz.token_sort_ratio(q_low, full),
                fuzz.token_set_ratio(q_low, full) * 0.9,
            )
        if _RE_VARIANT_KEYWORD.search(full) and not _RE_VARIANT_KEYWORD.search(q_low):
            score -= 25.0
        if score > best_score:
            best_score = score
            best_item = c
    if best_item and best_score >= 68.0:
        return best_item
    return None


def _search_deezer_sync(query: str) -> list[dict]:
    url = "https://api.deezer.com/search?" + urllib.parse.urlencode({"q": query, "limit": 5})
    data = _http_get_json_sync(url, timeout=4)
    out: list[dict] = []
    for item in (data.get("data") or []):
        title = (item.get("title") or "").strip()
        artist = ((item.get("artist") or {}).get("name") or "").strip()
        album = item.get("album") or {}
        cover = album.get("cover_xl") or album.get("cover_big") or ""
        if artist and title:
            out.append({
                "artist": artist,
                "title": title,
                "duration": int(item["duration"]) if item.get("duration") else None,
                "cover_url": cover,
            })
    return out


def _search_itunes_sync(query: str) -> list[dict]:
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode({
        "term": query, "media": "music", "entity": "song", "limit": 5,
    })
    data = _http_get_json_sync(url, timeout=4)
    out: list[dict] = []
    for item in (data.get("results") or []):
        title = (item.get("trackName") or "").strip()
        artist = (item.get("artistName") or "").strip()
        dur_ms = item.get("trackTimeMillis")
        cover = (item.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
        if artist and title:
            out.append({
                "artist": artist,
                "title": title,
                "duration": int(dur_ms // 1000) if dur_ms else None,
                "cover_url": cover,
            })
    return out


async def enrich_query_metadata(query: str) -> dict | None:
    """Resolve canonical artist/title/duration/cover_url for a free-text song query.

    Uses Deezer Public Search first (~250ms), falling back to iTunes Search.
    Skips queries requesting edits/remixes (slowed/reverb/remix/live/etc.) so
    custom versions aren't normalized back to the studio cut.
    """
    q = (query or "").strip()
    if len(q) < 3 or "http://" in q or "https://" in q:
        return None
    if _RE_VARIANT_KEYWORD.search(q):
        return None

    for fetcher in (_search_deezer_sync, _search_itunes_sync):
        try:
            candidates = await asyncio.wait_for(asyncio.to_thread(fetcher, q), timeout=4.0)
            hit = _pick_metadata_hit(q, candidates)
            if hit:
                return hit
        except Exception as e:
            log.debug("enrich_query_metadata %s failed query=%r: %s", fetcher.__name__, q, e)
    return None
