"""YouTube Music studio catalog search via ytmusicapi (unauthenticated public search)."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from core.sc_downloader import SCResult

log = logging.getLogger(__name__)

_ytmusic_client: Any = None
_ytmusic_unavailable: bool = False
_RE_DURATION = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$")


def _parse_duration_seconds(item: dict) -> int:
    raw_sec = item.get("duration_seconds")
    if raw_sec is not None:
        try:
            sec = int(raw_sec)
            if sec > 0:
                return sec
        except (TypeError, ValueError):
            pass
    raw_str = (item.get("duration") or "").strip()
    m = _RE_DURATION.match(raw_str)
    if m:
        h = int(m.group(1) or 0)
        mins = int(m.group(2))
        secs = int(m.group(3))
        return h * 3600 + mins * 60 + secs
    return 0


def _get_client() -> Any | None:
    global _ytmusic_client, _ytmusic_unavailable
    if _ytmusic_unavailable:
        return None
    if _ytmusic_client is not None:
        return _ytmusic_client
    try:
        from ytmusicapi import YTMusic
        _ytmusic_client = YTMusic()
        return _ytmusic_client
    except Exception as exc:
        log.warning("ytmusicapi unavailable, disabling YTMusic search: %s", exc)
        _ytmusic_unavailable = True
        return None


def _search_songs_sync(query: str, max_results: int = 5) -> list[SCResult]:
    client = _get_client()
    if client is None:
        return []
    try:
        items = client.search(query, filter="songs", limit=max_results) or []
    except Exception as exc:
        log.warning("YTMusic search failed query=%r: %s", query, exc)
        return []

    results: list[SCResult] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        vid = (item.get("videoId") or "").strip()
        title = (item.get("title") or "").strip()
        if not vid or not title:
            continue
        artists = [
            (a.get("name") or "").strip()
            for a in (item.get("artists") or [])
            if isinstance(a, dict) and (a.get("name") or "").strip()
        ]
        artist = ", ".join(artists)
        duration = _parse_duration_seconds(item)
        results.append(SCResult(
            url=f"https://music.youtube.com/watch?v={vid}",
            title=title,
            artist=artist,
            duration=duration,
        ))
        if len(results) >= max_results:
            break
    log.info("YTM search query=%r → %d results", query, len(results))
    return results


async def search_ytmusic(query: str, max_results: int = 5) -> list[SCResult]:
    """Search YouTube Music studio song catalog asynchronously."""
    return await asyncio.to_thread(_search_songs_sync, query, max_results)
