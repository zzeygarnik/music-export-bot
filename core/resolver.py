"""Unified audio provider interface, candidate scoring, and multi-source track resolver.

Cleanly separates audio resolution (cache -> direct URL -> ranked multi-provider search)
from Telegram bot handlers so new providers (e.g. YouTube Music) plug in directly.
"""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
import logging
import os
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from rapidfuzz import fuzz, utils as rf_utils

from core import sc_downloader
from core.sc_downloader import SCBanError, SCResult
from core.ytmusic_provider import search_ytmusic
from utils.db import get_cached_entry, search_cache_fuzzy


def _hcommon():
    """Lazy import avoids core -> bot.handlers circular dependency on direct core imports."""
    from bot.handlers import common
    return common

log = logging.getLogger(__name__)

_RE_LEADING_NUM = re.compile(r"^\d+[\.\)\-\s]+")
_RE_TOPIC_SUFFIX = re.compile(r"\s*[-–—]\s*topic$", re.IGNORECASE)
_RE_NOISE_BRACKETS = re.compile(
    r"\s*[\(\[](?:official\s*(?:music\s*)?video|official\s*audio|lyric\s*video|lyrics|"
    r"visualizer|audio|hd|4k|hq|mv|explicit|clean)[\)\]]",
    re.IGNORECASE,
)
_JUNK_KEYWORDS = (
    "slowed", "reverb", "nightcore", "8d audio", "8d", "sped up", "karaoke",
    "instrumental", "reaction", "teaser", "snippet", "cover", "live at", "live",
    "concert", "interview", "bass boosted", "remix", "mashup", "bootleg", "acoustic",
)
_JUNK_PATTERNS = tuple(
    (kw, re.compile(rf"(?<!\w){re.escape(kw)}(?!\w)", re.IGNORECASE))
    for kw in _JUNK_KEYWORDS
)
_LONG_MIX_HINTS = ("mix", "set", "hour", "full album", "podcast", "compilation")
_RE_RECORDING_NOISE = re.compile(
    r"\b(?:official (?:music video|video|audio)|lyric video|lyrics|visualizer|topic)\b",
    re.IGNORECASE,
)
_RE_VERSION = re.compile(
    r"\b(?:remix|mix|live|slowed|sped up|acoustic|instrumental|cover|"
    r"extended|radio edit|remaster(?:ed)?|reverb|nightcore|karaoke|demo)\b",
    re.IGNORECASE,
)


def _has_unrequested_junk(req_text: str, cand_text: str) -> bool:
    """Return True if candidate has a word-bounded junk/variant marker absent from request."""
    for _, pat in _JUNK_PATTERNS:
        if pat.search(cand_text) and not pat.search(req_text):
            return True
    return False


@dataclass
class TrackFetchResult:
    track: dict
    artist: str
    title: str
    cache_key: str | None
    path: str | None
    meta: dict
    cached_file_id: str | None
    not_found: bool = False
    cover_path: str | None = None
    sc_errors: int = 0
    yt_errors: int = 0
    provider: str = ""
    source_url: str = ""
    duration: int | None = None


def strip_artist_prefix(artist: str, title: str) -> str:
    """Strip duplicated '<artist> - ' prefix emitted by YouTube/SoundCloud titles."""
    t = title.strip()
    a = artist.strip()
    if a and t.lower().startswith(a.lower()):
        rest = t[len(a):].lstrip()
        if rest and rest[0] in ("-", "—", "–", ":"):
            stripped = rest[1:].strip()
            if stripped:
                return stripped
    return t


def _clean_text(text: str) -> str:
    s = _RE_NOISE_BRACKETS.sub("", text).strip()
    s = _RE_TOPIC_SUFFIX.sub("", s).strip()
    s = _RE_LEADING_NUM.sub("", s).strip()
    return s.lower()


def recording_text(text: str) -> str:
    """Ignore upload labels while retaining words that describe the recording."""
    text = _RE_RECORDING_NOISE.sub("", _clean_text(text))
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def _recording_signature(result: SCResult) -> tuple[str, str, tuple[str, ...]]:
    artist = recording_text(result.artist)
    title = recording_text(strip_artist_prefix(result.artist, result.title))
    if artist and title.startswith(artist + " "):
        title = title[len(artist) + 1:]
    return artist, title, tuple(sorted(_RE_VERSION.findall(title)))


def _provider_url_key(url: str) -> tuple[str, str]:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").removeprefix("www.")
    path = parsed.path.strip("/")
    if host in {"youtube.com", "music.youtube.com", "m.youtube.com", "youtu.be"}:
        video = parse_qs(parsed.query).get("v", [""])[0]
        if host == "youtu.be" or path.startswith(("shorts/", "live/")):
            video = path.split("/")[-1]
        if video:
            return "youtube.com", video
    return host, path


def _is_same_recording(first: SCResult, second: SCResult) -> bool:
    a1, t1, v1 = _recording_signature(first)
    a2, t2, v2 = _recording_signature(second)
    if t1 != t2 or v1 != v2:
        return False
    if a1 and a2 and fuzz.ratio(a1, a2) < 85:
        return False
    if first.duration and second.duration and abs(first.duration - second.duration) > 5:
        return False
    return True


def is_confident_match(
    ranked: list[tuple[float, str, SCResult]],
    artist: str,
    title: str,
    duration: int | None,
) -> bool:
    if not ranked:
        return False
    score, _, result = ranked[0]
    candidate_artist, candidate_title, _ = _recording_signature(result)
    margin_ok = (
        len(ranked) == 1
        or score - ranked[1][0] >= 8
        or _is_same_recording(result, ranked[1][2])
    )
    return (
        bool(artist and title)
        and score >= 90
        and margin_ok
        and candidate_title == recording_text(title)
        and fuzz.ratio(candidate_artist, recording_text(artist)) >= 85
        and (not duration or bool(result.duration and abs(result.duration - duration) <= max(7, duration * 0.04)))
    )


def is_duration_compatible(
    expected_duration: int | None,
    actual_duration: int | None,
    *,
    provider: str = "",
    allow_long_mix: bool = False,
) -> bool:
    """Validate candidate/file duration against expected duration and preview traps."""
    if actual_duration is None or actual_duration <= 0:
        return True
    # Reject SoundCloud Go+ 30-second previews for normal-length tracks.
    if provider == "sc" and 25 <= actual_duration <= 32 and (expected_duration is None or expected_duration >= 60):
        return False
    if expected_duration is not None and expected_duration >= 40:
        tolerance = max(25, int(expected_duration * 0.28))
        return abs(actual_duration - expected_duration) <= tolerance
    if not allow_long_mix and actual_duration > 900:
        return False
    return True


def is_fuzzy_cache_match(req_artist: str, req_title: str, hit: dict) -> bool:
    """Strict verification for playlist fuzzy cache hits (title + artist + duration)."""
    hit_artist = (hit.get("artist") or "").strip()
    hit_title = (hit.get("title") or "").strip()
    if not hit_title:
        return False

    clean_req = strip_artist_prefix(req_artist, req_title).lower()
    clean_hit = strip_artist_prefix(hit_artist, hit_title).lower()
    if fuzz.ratio(clean_req, clean_hit, processor=rf_utils.default_process) < 75:
        return False

    if req_artist and hit_artist:
        a_low = req_artist.lower()
        ha_low = hit_artist.lower()
        artist_score = max(
            fuzz.ratio(a_low, ha_low, processor=rf_utils.default_process),
            fuzz.token_set_ratio(a_low, ha_low, processor=rf_utils.default_process),
        )
        if artist_score < 75:
            return False

    return True


def score_candidate(
    req_artist: str,
    req_title: str,
    req_duration: int | None,
    cand: SCResult,
    *,
    provider: str,
) -> float | None:
    """Score a search candidate. Returns None if candidate fails hard quality gates."""
    allow_long = any(k in f"{req_artist} {req_title}".lower() for k in _LONG_MIX_HINTS)
    if not is_duration_compatible(
        req_duration, cand.duration, provider=provider, allow_long_mix=allow_long
    ):
        return None

    clean_req_title = _clean_text(strip_artist_prefix(req_artist, req_title))
    clean_req_artist = _clean_text(req_artist)
    cand_title_clean = _clean_text(strip_artist_prefix(cand.artist, cand.title))
    cand_artist_clean = _clean_text(cand.artist)

    req_full = f"{clean_req_artist} {clean_req_title}".strip()
    cand_full = f"{cand_artist_clean} {cand_title_clean}".strip()

    full_sort = fuzz.token_sort_ratio(req_full, cand_full, processor=rf_utils.default_process)
    title_sim = (
        fuzz.ratio(clean_req_title, cand_title_clean, processor=rf_utils.default_process)
        if clean_req_title else 0.0
    )
    title_in_raw = (
        fuzz.partial_ratio(clean_req_title, cand.title.lower(), processor=rf_utils.default_process)
        if (clean_req_title and len(cand.title) >= len(clean_req_title)) else 0.0
    )
    artist_sim = (
        max(
            fuzz.ratio(clean_req_artist, cand_artist_clean, processor=rf_utils.default_process),
            fuzz.token_set_ratio(clean_req_artist, cand_full, processor=rf_utils.default_process),
        )
        if clean_req_artist
        else 75.0
    )

    score = max(full_sort, title_sim * 0.65 + artist_sim * 0.35, title_in_raw * 0.6 + artist_sim * 0.4)

    # Reject completely unrelated candidates when both artist and title were specified
    if clean_req_title and title_sim < 45 and title_in_raw < 75 and full_sort < 55:
        return None

    # Duration proximity bonus
    if req_duration and cand.duration:
        delta = abs(cand.duration - req_duration)
        if delta <= 5:
            score += 15.0
        elif delta <= 15:
            score += 8.0

    # Small preference for official studio YT Music catalog entries on ties
    if provider == "ytm":
        score += 3.0

    # Penalize common unrequested variants (slowed, karaoke, remix, live, etc.) using word boundaries
    req_combined = f"{req_artist} {req_title}"
    cand_combined = f"{cand.artist} {cand.title}"
    if _has_unrequested_junk(req_combined, cand_combined):
        score -= 35.0

    if score < 50.0:
        return None
    return score


class AudioProvider(ABC):
    """Abstract search + download backend."""

    name: str

    def is_available(self) -> bool:
        return True

    @abstractmethod
    async def search(self, query: str, max_results: int = 5, *, bot: Any = None) -> list[SCResult]:
        ...

    @abstractmethod
    async def download(
        self, url: str, user_id: int, *, bot: Any = None, skip_cover: bool = False,
    ) -> tuple[str, dict]:
        ...


class YTMusicProvider(AudioProvider):
    name = "ytm"

    def is_available(self) -> bool:
        return not _hcommon().yt_circuit_open()

    async def search(self, query: str, max_results: int = 5, *, bot: Any = None) -> list[SCResult]:
        return await search_ytmusic(query, max_results=max_results)

    async def download(
        self, url: str, user_id: int, *, bot: Any = None, skip_cover: bool = False,
    ) -> tuple[str, dict]:
        return await _hcommon().download_yt_with_proxy_rotation(
            url, user_id, bot, skip_cover=skip_cover,
        )


class SoundCloudProvider(AudioProvider):
    name = "sc"

    def is_available(self) -> bool:
        return not _hcommon().sc_circuit_open()

    async def search(self, query: str, max_results: int = 5, *, bot: Any = None) -> list[SCResult]:
        return await _hcommon().search_with_proxy_rotation(query, max_results=max_results, bot=bot)

    async def download(
        self, url: str, user_id: int, *, bot: Any = None, skip_cover: bool = False,
    ) -> tuple[str, dict]:
        return await _hcommon().download_with_proxy_rotation(
            url, user_id, bot, skip_cover=skip_cover,
        )


class YouTubeProvider(AudioProvider):
    name = "yt"

    def is_available(self) -> bool:
        return not _hcommon().yt_circuit_open()

    async def search(self, query: str, max_results: int = 5, *, bot: Any = None) -> list[SCResult]:
        return await sc_downloader.search_youtube(query, max_results=max_results)

    async def download(
        self, url: str, user_id: int, *, bot: Any = None, skip_cover: bool = False,
    ) -> tuple[str, dict]:
        return await _hcommon().download_yt_with_proxy_rotation(
            url, user_id, bot, skip_cover=skip_cover,
        )


class TrackResolver:
    """Resolves a track dict through cache, direct URL, or scored multi-provider search."""

    def __init__(self, providers: list[AudioProvider] | None = None) -> None:
        self.providers = providers or [YTMusicProvider(), SoundCloudProvider(), YouTubeProvider()]

    async def search_candidates(
        self,
        query: str,
        *,
        bot: Any,
        artist: str = "",
        title: str = "",
        duration: int | None = None,
        duration_is_hint: bool = False,
        rejected_url: str = "",
    ) -> list[tuple[float, str, SCResult]]:
        """Search the available providers together and return one ranked list."""
        async def search(provider: AudioProvider) -> list[SCResult]:
            if not provider.is_available():
                return []
            try:
                return await asyncio.wait_for(
                    provider.search(query, max_results=5, bot=bot), timeout=12
                )
            except Exception as error:
                log.warning("%s search failed: %s", provider.name, error)
                return []

        groups = await asyncio.gather(*(search(provider) for provider in self.providers))
        rejected = _provider_url_key(rejected_url) if rejected_url else None
        requested_versions = set(_RE_VERSION.findall(query.lower()))
        ranked = []
        for provider, results in zip(self.providers, groups):
            for result in results:
                if not result.url or _provider_url_key(result.url) == rejected:
                    continue
                expected = None if duration_is_hint else duration
                if not is_duration_compatible(
                    expected, result.duration, provider=provider.name,
                    allow_long_mix=any(word in query.lower() for word in _LONG_MIX_HINTS),
                ):
                    continue
                score = score_candidate(artist, title or query, expected, result, provider=provider.name)
                if not title:
                    match = fuzz.token_set_ratio(
                        recording_text(query),
                        recording_text(f"{result.artist} {result.title}"),
                        processor=rf_utils.default_process,
                    )
                    if match >= 65:
                        rescue = match * 0.82
                        if provider.name == "ytm":
                            rescue += 3.0
                        if _has_unrequested_junk(query, f"{result.artist} {result.title}"):
                            rescue -= 35.0
                        if rescue >= 50.0:
                            score = max(score or 0.0, rescue)
                if score is None:
                    continue
                if requested_versions:
                    versions = set(_recording_signature(result)[2])
                    score += 12 if requested_versions <= versions else -20
                if duration_is_hint and duration and result.duration:
                    score += max(0, 10 - abs(duration - result.duration))
                ranked.append((score, provider.name, result))

        selected = []
        signatures = []
        urls = set()
        for score, provider, result in sorted(ranked, key=lambda item: item[0], reverse=True):
            url_key = _provider_url_key(result.url)
            signature = _recording_signature(result)
            if url_key in urls or any(
                signature == existing and result.duration and duration_seconds
                and abs(result.duration - duration_seconds) <= 3
                for existing, duration_seconds in signatures
            ):
                continue
            selected.append((score, provider, result))
            signatures.append((signature, result.duration))
            urls.add(url_key)
            if len(selected) == 5:
                break
        return selected

    async def _lookup_cache(
        self,
        artist: str,
        title: str,
        req_duration: int | None,
        cache_key: str | None,
        raw_cache_key: str | None,
        direct_url: str | None,
        *,
        allow_long_mix: bool = False,
    ) -> tuple[str, str, int | None] | None:
        for key in (cache_key, raw_cache_key):
            if not key:
                continue
            try:
                entry = await get_cached_entry(key)
            except Exception:
                entry = None
            if not entry or not entry.get("file_id"):
                continue
            if is_duration_compatible(
                req_duration, entry.get("duration"),
                provider=entry.get("provider", ""), allow_long_mix=allow_long_mix,
            ):
                return entry["file_id"], key, entry.get("duration")
            log.info(
                "Skipping incompatible exact cache hit key=%r cached_dur=%s req_dur=%s",
                key, entry.get("duration"), req_duration,
            )

        if cache_key and not direct_url and (artist or title):
            try:
                clean_title = strip_artist_prefix(artist, title)
                fuzzy_hits = await search_cache_fuzzy(f"{artist} {clean_title}", threshold=82)
                for hit in fuzzy_hits:
                    if not is_fuzzy_cache_match(artist, title, hit):
                        continue
                    if not is_duration_compatible(
                        req_duration, hit.get("duration"),
                        provider=hit.get("provider", ""), allow_long_mix=allow_long_mix,
                    ):
                        continue
                    return hit["file_id"], hit.get("cache_key") or cache_key, hit.get("duration")
            except Exception:
                pass
        return None

    async def resolve_for_batch(
        self,
        track: dict,
        user_id: int,
        bot: Any,
        *,
        dl_sem: asyncio.Semaphore,
        skip_cache: bool = False,
    ) -> TrackFetchResult:
        artist = (track.get("artist") or "").strip()
        title = (track.get("title") or "").strip()
        req_duration = track.get("duration")
        if req_duration is not None:
            try:
                req_duration = int(req_duration)
            except (TypeError, ValueError):
                req_duration = None
        allow_long_mix = any(k in f"{artist} {title}".lower() for k in _LONG_MIX_HINTS)
        make_key = _hcommon()._make_cache_key
        clean_title = strip_artist_prefix(artist, title)
        cache_key = make_key(artist, clean_title) if (artist or clean_title) else None
        raw_cache_key = make_key(artist, title) if (artist or title) else None
        direct_url = track.get("url")
        cover_url = (track.get("cover_url") or "").strip()

        if (cache_key or raw_cache_key) and not skip_cache:
            cached = await self._lookup_cache(
                artist, title, req_duration, cache_key, raw_cache_key, direct_url,
                allow_long_mix=allow_long_mix,
            )
            if cached:
                fid, matched_key, cached_dur = cached
                return TrackFetchResult(
                    track=track, artist=artist, title=title, cache_key=matched_key,
                    path=None, meta={}, cached_file_id=fid, duration=cached_dur or req_duration,
                )

        if direct_url:
            async with dl_sem:
                return await self._download_direct_url(
                    track, direct_url, artist, title, cache_key, user_id, bot, req_duration
                )

        query = f"{artist} {clean_title}".strip() or f"{artist} {title}".strip()
        sc_errors = 0
        yt_errors = 0

        async def _search_provider(provider: AudioProvider) -> list[tuple[float, AudioProvider, SCResult]]:
            nonlocal sc_errors, yt_errors
            if not provider.is_available():
                return []
            try:
                candidates = await asyncio.wait_for(
                    provider.search(query, max_results=5, bot=bot), timeout=15,
                )
            except Exception as e:
                log.warning("%s batch search failed '%s': %s", provider.name.upper(), query, e)
                if provider.name == "sc":
                    sc_errors += 1
                elif provider.name in ("yt", "ytm"):
                    yt_errors += 1
                return []
            scored_list: list[tuple[float, AudioProvider, SCResult]] = []
            for cand in candidates:
                s = score_candidate(artist, title, req_duration, cand, provider=provider.name)
                if s is not None:
                    scored_list.append((s, provider, cand))
            return scored_list

        # Fast-path studio catalog (ytm) when top score is clearly strong (>=88);
        # otherwise compare all available providers together so mediocre SC bootlegs
        # never beat clean studio YouTube matches.
        ytm_providers = [p for p in self.providers if p.name == "ytm"]
        other_providers = [p for p in self.providers if p.name != "ytm"]
        ranked: list[tuple[float, AudioProvider, SCResult]] = []

        if ytm_providers:
            ytm_hits = await _search_provider(ytm_providers[0])
            ranked.extend(ytm_hits)

        top_ytm_score = max((item[0] for item in ranked), default=0.0)
        if top_ytm_score < 88.0 and other_providers:
            other_groups = await asyncio.gather(*(_search_provider(p) for p in other_providers))
            for grp in other_groups:
                ranked.extend(grp)

        # Deduplicate by normalized URL keeping highest score
        deduped: list[tuple[float, AudioProvider, SCResult]] = []
        seen_urls: set[tuple[str, str]] = set()
        for item in sorted(ranked, key=lambda x: x[0], reverse=True):
            ukey = _provider_url_key(item[2].url)
            if ukey in seen_urls:
                continue
            seen_urls.add(ukey)
            deduped.append(item)

        banned_providers: set[str] = set()
        for _, provider, cand in deduped[:3]:
            if provider.name in banned_providers:
                continue
            path: str | None = None
            cover_path: str | None = None
            try:
                async with dl_sem:
                    path, meta = await asyncio.wait_for(
                        provider.download(cand.url, user_id, bot=bot, skip_cover=bool(cover_url)),
                        timeout=180,
                    )
            except SCBanError as e:
                log.warning("%s download banned '%s': %s", provider.name.upper(), query, e)
                banned_providers.add(provider.name)
                if provider.name == "sc":
                    sc_errors += 1
                elif provider.name in ("yt", "ytm"):
                    yt_errors += 1
                continue
            except Exception as e:
                log.warning("%s candidate download failed '%s' (%s): %s",
                            provider.name.upper(), query, cand.url, e)
                if provider.name == "sc":
                    sc_errors += 1
                elif provider.name in ("yt", "ytm"):
                    yt_errors += 1
                continue

            try:
                actual_dur = meta.get("duration") or cand.duration or req_duration
                if not is_duration_compatible(
                    req_duration, actual_dur, provider=provider.name, allow_long_mix=allow_long_mix,
                ):
                    log.info(
                        "Discarding downloaded preview/mismatch %s (%ss vs expected %ss): %s",
                        provider.name, actual_dur, req_duration, cand.url,
                    )
                    _cleanup_paths(path, meta.get("cover_path"))
                    continue

                cover_path = meta.pop("cover_path", "") or None
                if artist or title or cover_url:
                    cover_path = (
                        await sc_downloader.apply_canonical_metadata(
                            path,
                            artist,
                            title,
                            cover_url=cover_url,
                            existing_cover_path=cover_path or "",
                        )
                    ) or None
                return TrackFetchResult(
                    track=track, artist=artist, title=title, cache_key=cache_key,
                    path=path, meta=meta, cached_file_id=None, cover_path=cover_path,
                    sc_errors=sc_errors, yt_errors=yt_errors,
                    provider=provider.name, source_url=cand.url, duration=actual_dur,
                )
            except BaseException:
                _cleanup_paths(path, cover_path)
                raise

        return TrackFetchResult(
            track=track, artist=artist, title=title, cache_key=cache_key,
            path=None, meta={}, cached_file_id=None, not_found=True,
            sc_errors=sc_errors, yt_errors=yt_errors,
        )

    async def _download_direct_url(
        self,
        track: dict,
        direct_url: str,
        artist: str,
        title: str,
        cache_key: str | None,
        user_id: int,
        bot: Any,
        req_duration: int | None,
    ) -> TrackFetchResult:
        path: str | None = None
        cover_path: str | None = None
        cover_url = (track.get("cover_url") or "").strip()
        try:
            if sc_downloader._is_youtube_url(direct_url):
                path, meta = await asyncio.wait_for(
                    _hcommon().download_yt_with_proxy_rotation(
                        direct_url, user_id, bot, skip_cover=bool(cover_url),
                    ),
                    timeout=180,
                )
                provider = "yt"
            elif sc_downloader._is_soundcloud_url(direct_url):
                path, meta = await asyncio.wait_for(
                    _hcommon().download_with_proxy_rotation(
                        direct_url, user_id, bot, skip_cover=bool(cover_url),
                    ),
                    timeout=180,
                )
                provider = "sc"
            else:
                path, meta = await asyncio.wait_for(
                    sc_downloader.download(direct_url, user_id, skip_cover=bool(cover_url)),
                    timeout=180,
                )
                provider = "direct"
            cover_path = meta.pop("cover_path", "") or None
            if artist or title or cover_url:
                cover_path = (
                    await sc_downloader.apply_canonical_metadata(
                        path,
                        artist,
                        title,
                        cover_url=cover_url,
                        existing_cover_path=cover_path or "",
                    )
                ) or None
            return TrackFetchResult(
                track=track, artist=artist, title=title, cache_key=cache_key,
                path=path, meta=meta, cached_file_id=None, cover_path=cover_path,
                provider=provider, source_url=direct_url,
                duration=meta.get("duration") or req_duration,
            )
        except Exception as e:
            _cleanup_paths(path, cover_path)
            log.warning("Batch direct download failed '%s — %s' (%s): %s", artist, title, direct_url, e)
            yt_err = 1 if sc_downloader._is_youtube_url(direct_url) else 0
            sc_err = 1 if sc_downloader._is_soundcloud_url(direct_url) else 0
            return TrackFetchResult(
                track=track, artist=artist, title=title, cache_key=cache_key,
                path=None, meta={}, cached_file_id=None, not_found=True,
                sc_errors=sc_err, yt_errors=yt_err,
            )


def pick_best_candidate(
    query: str,
    results: list[SCResult],
    *,
    provider: str,
    min_score: float = 80.0,
    expected_duration: int | None = None,
    req_artist: str = "",
    req_title: str = "",
) -> SCResult | None:
    """Return highest-scoring duration-valid candidate if above min_score, else None."""
    best: SCResult | None = None
    best_score = -1.0
    t_arg = req_title or query
    for r in results:
        if not is_duration_compatible(expected_duration, r.duration, provider=provider):
            continue
        score = score_candidate(req_artist, t_arg, expected_duration, r, provider=provider)
        if score is None:
            continue
        if score > best_score:
            best_score = score
            best = r
    if best is not None and best_score >= min_score:
        return best
    return None


def _cleanup_paths(path: str | None, cover_path: str | None = None) -> None:
    for p in (path, cover_path):
        if p:
            try:
                os.remove(p)
            except OSError:
                pass


default_resolver = TrackResolver()
