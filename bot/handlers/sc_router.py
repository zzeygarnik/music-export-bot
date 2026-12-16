"""Facade combining SC/YT search, batch, and delivery sub-routers with backwards-compatible exports."""
from __future__ import annotations

from aiogram import Router

from utils import s3 as _s3
from .common import _cancel_events
from .sc.batch import (
    _BATCH_INNER_CONCURRENCY,
    _BATCH_PREFETCH,
    _batch_progress_ids,
    _process_queue,
    _run_batch_download,
    _take_batch_approval,
    _try_start_or_queue,
    router as _batch_router,
)
from .sc.delivery import (
    _TrackFetchResult,
    _fetch_track,
    _is_fuzzy_cache_match,
    _safe_audio_filename,
    _sc_download_and_send,
    _sc_is_disabled_for,
    _send_as_zip,
    _strip_artist_prefix,
    remember_delivered_track,
)
from .sc.search import (
    _CHAT_SEARCH_STATES,
    _run_search_after_cache,
    _send_chat_cache,
    chat_search_router,
    router as _search_router,
    run_chat_search,
    show_chat_choices,
)

router = Router()
router.include_router(_batch_router)
router.include_router(_search_router)

__all__ = [
    "router",
    "chat_search_router",
    "_BATCH_INNER_CONCURRENCY",
    "_BATCH_PREFETCH",
    "_batch_progress_ids",
    "_cancel_events",
    "_s3",
    "_TrackFetchResult",
    "_strip_artist_prefix",
    "_is_fuzzy_cache_match",
    "_sc_is_disabled_for",
    "_safe_audio_filename",
    "_fetch_track",
    "_process_queue",
    "_try_start_or_queue",
    "_take_batch_approval",
    "_run_batch_download",
    "_sc_download_and_send",
    "_send_as_zip",
    "remember_delivered_track",
    "_run_search_after_cache",
    "_send_chat_cache",
    "show_chat_choices",
    "run_chat_search",
    "_CHAT_SEARCH_STATES",
]
