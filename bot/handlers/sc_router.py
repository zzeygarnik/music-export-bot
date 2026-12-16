"""SCSearchFlow + SCBatchFlow handlers, plus SC delivery helpers."""
import asyncio
import dataclasses
import logging
import os
import zipfile
from collections import Counter, deque
from datetime import datetime, timezone
from html import escape
import re
from secrets import token_hex

from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.fsm.context import FSMContext

from bot.message_context import load_message_context, save_message_context
from bot.states import AudioTagFlow, ExportFlow, SCSearchFlow, SCBatchFlow, YMShareFlow, SpotifyFlow
from bot.keyboards import (
    EMPTY_KB,
    service_keyboard,
    start_keyboard,
    sc_menu_keyboard,
    sc_cancel_keyboard,
    sc_results_keyboard,
    sc_playlists_keyboard,
    sc_resume_keyboard,
    sc_resume_confirm_keyboard,
    sc_stop_keyboard,
    sc_cancel_queue_keyboard,
    sc_offer_keyboard,
    sc_after_download_keyboard,
    sc_batch_token_keyboard,
    yt_fallback_keyboard,
    cache_results_keyboard,
    track_feedback_keyboard,
    tsel_panel_keyboard,
    tsel_results_keyboard,
    tsel_selected_keyboard,
    ym_share_actions_keyboard,
    spotify_actions_keyboard,
    export_type_keyboard,
    share_source_keyboard,
)
from core.ym_source import YandexMusicSource
from core import sc_downloader
from core.sc_downloader import SCResult
from core.metadata_resolver import enrich_query_metadata
from core.resolver import (
    TrackFetchResult,
    default_resolver,
    is_confident_match,
    is_duration_compatible,
    is_fuzzy_cache_match,
    pick_best_candidate,
    recording_text,
    strip_artist_prefix,
)
from utils.event_log import log_event, update_batch_live
from utils.db import (
    delete_cached_by_hash,
    delete_cached_file_id,
    get_cached_file_id,
    get_cached_entry,
    is_batch_allowed,
    save_cached_file_id,
    save_object_key,
    search_cache_fuzzy,
)
from utils import s3 as _s3
from config import settings
from rapidfuzz import fuzz
from . import common as _hcommon
from .common import (
    _get_user_info,
    _make_cache_key,
    _progress_bar,
    _cancel_events,
    _batch_semaphore,
    _batch_queue,
    _BatchQueueItem,
    _TOKEN_GUIDE,
    _SC_MENU_TEXT,
    _SC_URL_TEXT,
    _START_TEXT,
    _show_batch_access_page,
    _SC_URL_PLAYLIST_TEXT,
    _filter_by_artist,
    has_active_batch,
    notify_admin_sc_error,
    download_with_proxy_rotation,
    download_yt_with_proxy_rotation,
    extract_yt_url_info_with_proxy_rotation,
    reset_yt_proxy,
    search_with_proxy_rotation,
    log_track_sent,
)
from bot.tracker import set_active_msg
from bot.states import ExportFlow

router = Router()
chat_search_router = Router()
log = logging.getLogger(__name__)

_CHAT_SEARCH_STATES = (
    None, ExportFlow.choosing_service, SCSearchFlow.sc_menu,
    SCSearchFlow.sc_search_results, SCSearchFlow.yt_search_results,
    SCSearchFlow.sc_cache_results, AudioTagFlow.waiting_for_field_selection,
    SCBatchFlow.sc_resume_choice, SCBatchFlow.sc_resume_confirm,
    SCBatchFlow.sc_queued, SCBatchFlow.sc_pending_approval, SCBatchFlow.sc_downloading,
)
_BATCH_OPTIONS_BACK = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="← Назад", callback_data="sc_resume:filter_back"),
]])

# ── Parallel batch download ───────────────────────────────────────────────────
# How many tracks to download simultaneously within a single batch session.
_BATCH_INNER_CONCURRENCY = 2
# Maximum number of track fetch tasks prefetched ahead of the currently sending track.
_BATCH_PREFETCH = 4
_batch_progress_ids: dict[int, int] = {}


_TrackFetchResult = TrackFetchResult
_strip_artist_prefix = strip_artist_prefix
_is_fuzzy_cache_match = is_fuzzy_cache_match


async def _fetch_track(
    track: dict,
    user_id: int,
    bot,
    *,
    dl_sem: asyncio.Semaphore,
    skip_cache: bool = False,
) -> TrackFetchResult:
    return await default_resolver.resolve_for_batch(
        track, user_id, bot, dl_sem=dl_sem, skip_cache=skip_cache
    )


# ── Queue helpers ─────────────────────────────────────────────────────────────

async def _process_queue() -> None:
    """Start the next queued batch download if a slot is available."""
    if not _batch_queue:
        return
    item = _batch_queue.pop(0)

    # Check the user is still waiting (didn't press /start)
    data = await item.state.get_data()
    if not data.get("in_batch_queue"):
        asyncio.create_task(_process_queue())
        return

    await item.state.update_data(in_batch_queue=False)

    # Notify remaining users of their new positions
    for i, queued in enumerate(_batch_queue):
        try:
            if queued.message_id:
                await queued.bot.edit_message_text(
                    chat_id=queued.chat_id,
                    message_id=queued.message_id,
                    text=f"⏳ Ты теперь <b>#{i + 1}</b> в очереди — начнём автоматически.",
                    parse_mode="HTML",
                    reply_markup=sc_cancel_queue_keyboard(),
                )
            else:
                await queued.bot.send_message(
                    queued.chat_id,
                    f"⏳ Ты теперь <b>#{i + 1}</b> в очереди.",
                    parse_mode="HTML",
                )
        except Exception:
            pass

    try:
        msg = await item.bot.send_message(
            item.chat_id,
            f"▶️ Твоя очередь! Начинаю скачивание <b>{len(item.tracks)}</b> треков…",
            parse_mode="HTML",
            reply_markup=sc_stop_keyboard(),
        )
        set_active_msg(item.user_id, msg.message_id)
        await item.state.set_state(SCBatchFlow.sc_downloading)
        asyncio.create_task(
            _run_batch_download(msg, item.state, item.user_id, item.username, item.tracks, item.start_idx)
        )
    except Exception as e:
        log.warning("Failed to start queued download for user=%s: %s", item.user_id, e)
        asyncio.create_task(_process_queue())


async def _try_start_or_queue(
    call,
    state,
    user_id: int,
    username,
    tracks: list,
    start_idx: int,
    start_text: str | None = None,
    *,
    approved: bool = False,
) -> None:
    """Start batch download immediately, or add user to queue if all slots are taken."""
    if not await is_batch_allowed(user_id, username):
        data = await state.get_data()
        collection = data.get("sc_collection") if data.get("sc_resume_back_cb") == "collection" else None
        back = "batch_req_back:sc_menu"
        if collection:
            await save_message_context(state, "collection", call.message.message_id, collection)
            back = "collection:download"
        await _show_batch_access_page(call, back_cb=back)
        return

    tracks = tracks[start_idx:]
    start_idx = 0
    # Deduplicate tracks by (artist, title) keeping first occurrence
    seen: set[tuple[str, str]] = set()
    deduped: list[dict] = []
    for t in tracks:
        key = (t.get("artist", "").lower().strip(), t.get("title", "").lower().strip())
        if key not in seen:
            seen.add(key)
            deduped.append(t)
    dup_count = len(tracks) - len(deduped)
    if dup_count > 0:
        log.info("Deduplicated %d duplicate tracks for user=%s (%d→%d)", dup_count, user_id, len(tracks), len(deduped))
        tracks = deduped
        if start_text:
            start_text = start_text.rstrip("…") + f"\n<i>Убрано дублей: {dup_count}.</i>"

    threshold = settings.SC_BATCH_APPROVAL_THRESHOLD
    is_admin = settings.ADMIN_ID != 0 and user_id == settings.ADMIN_ID
    if threshold > 0 and len(tracks) >= threshold and not is_admin and not approved:
        request_id = token_hex(4)
        _hcommon._pending_batch_starts[user_id] = {
            "call": call,
            "state": state,
            "user_id": user_id,
            "username": username,
            "tracks": tracks,
            "start_idx": start_idx,
            "start_text": start_text,
            "request_id": request_id,
        }
        await call.message.edit_text(
            f"⏳ Плейлист большой (<b>{len(tracks)}</b> треков) — жду подтверждения администратора.\n\n"
            f"Как только решение будет принято, пришлю уведомление.",
            parse_mode="HTML",
            # Explicit empty markup — aiogram drops the reply_markup field entirely when it's
            # None, which makes Telegram keep whatever keyboard the message had before (the
            # sc_resume_choice buttons). Left in place, those buttons stay tappable while the
            # state has already moved to sc_pending_approval, so a tap silently no-ops instead
            # of doing anything.
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        await state.set_state(SCBatchFlow.sc_pending_approval)
        asyncio.create_task(
            _hcommon.request_batch_start_approval(call.message.bot, user_id, username, len(tracks), request_id)
        )
        return

    if _batch_semaphore.locked():
        if any(item.user_id == user_id for item in _batch_queue):
            await call.answer("⏳ Ты уже в очереди.", show_alert=True)
            return
        pos = len(_batch_queue) + 1
        _batch_queue.append(_BatchQueueItem(
            user_id=user_id,
            username=username,
            chat_id=call.message.chat.id,
            bot=call.message.bot,
            state=state,
            tracks=tracks,
            start_idx=start_idx,
            message_id=call.message.message_id,
        ))
        await state.update_data(in_batch_queue=True)
        await call.message.edit_text(
            f"⏳ Все слоты заняты ({settings.SC_MAX_BATCH_DOWNLOADS}/{settings.SC_MAX_BATCH_DOWNLOADS}).\n\n"
            f"Ты <b>#{pos}</b> в очереди — начнём автоматически, как только освободится место.",
            parse_mode="HTML",
            reply_markup=sc_cancel_queue_keyboard(),
        )
        await state.set_state(SCBatchFlow.sc_queued)
    else:
        text = start_text or f"▶️ Начинаю скачивание <b>{len(tracks)}</b> треков…"
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=sc_stop_keyboard())
        await state.set_state(SCBatchFlow.sc_downloading)
        asyncio.create_task(_run_batch_download(call.message, state, user_id, username, tracks, start_idx))


@router.callback_query(F.data.startswith("batch_start:approve:"))
async def on_batch_start_approve(call: CallbackQuery) -> None:
    """Admin approved a large-batch request — resume _try_start_or_queue for that user."""
    if not settings.ADMIN_ID or call.from_user.id != settings.ADMIN_ID:
        await call.answer()
        return
    pending = _take_batch_approval(call.data)
    if pending is None:
        await call.answer("Запрос уже обработан или устарел.", show_alert=True)
        return
    target_id = pending["user_id"]
    await call.answer("Разрешено")
    try:
        await call.message.edit_text(call.message.text + "\n\n✅ Разрешено.", reply_markup=EMPTY_KB)
    except Exception:
        pass
    try:
        await pending["call"].message.bot.send_message(
            target_id, "✅ Администратор разрешил загрузку — начинаю."
        )
    except Exception as exc:
        log.warning("Failed to notify user of batch approval: %s", exc)
    await _try_start_or_queue(
        pending["call"], pending["state"], pending["user_id"], pending["username"],
        pending["tracks"], pending["start_idx"], pending["start_text"], approved=True,
    )


@router.callback_query(F.data.startswith("batch_start:deny:"))
async def on_batch_start_deny(call: CallbackQuery) -> None:
    """Admin denied a large-batch request."""
    if not settings.ADMIN_ID or call.from_user.id != settings.ADMIN_ID:
        await call.answer()
        return
    pending = _take_batch_approval(call.data)
    if pending is None:
        await call.answer("Запрос уже обработан или устарел.", show_alert=True)
        return
    target_id = pending["user_id"]
    await call.answer("Отклонено")
    try:
        await call.message.edit_text(call.message.text + "\n\n🚫 Отклонено.", reply_markup=EMPTY_KB)
    except Exception:
        pass
    try:
        await pending["state"].clear()
    except Exception:
        pass
    try:
        await pending["call"].message.bot.send_message(
            target_id, "🚫 Администратор отклонил загрузку этого плейлиста."
        )
    except Exception as exc:
        log.warning("Failed to notify user of batch denial: %s", exc)


def _take_batch_approval(callback_data: str) -> dict | None:
    _, _, user_id, *request_id = callback_data.split(":")
    if not user_id.isdecimal():
        return None
    target = int(user_id)
    pending = _hcommon._pending_batch_starts.get(target)
    if pending and request_id == [pending["request_id"]]:
        return _hcommon._pending_batch_starts.pop(target)
    return None


# ── SC: Service selection ─────────────────────────────────────────────────────

def _sc_is_disabled_for(user_id: int) -> bool:
    """Return True if SC downloads are currently disabled for this non-admin user."""
    is_admin = settings.ADMIN_ID != 0 and user_id == settings.ADMIN_ID
    return not is_admin and not _hcommon.sc_downloads_enabled


@router.callback_query(SCSearchFlow.sc_menu, F.data == "sc:search")
async def on_sc_search(call: CallbackQuery, state: FSMContext) -> None:
    if _sc_is_disabled_for(call.from_user.id):
        await call.answer("⛔ Скачивание с SoundCloud временно недоступно. Попробуй позже.", show_alert=True)
        return
    await state.update_data(sc_input_mode="search")
    await call.message.edit_text(
        "🔍 Введи запрос для поиска трека:\n\n<i>Например: Linkin Park Numb</i>",
        parse_mode="HTML",
        reply_markup=sc_cancel_keyboard(),
    )
    await state.set_state(SCSearchFlow.sc_search_query)


@router.callback_query(SCSearchFlow.sc_menu, F.data == "sc:yt_search")
async def on_yt_search(call: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(sc_input_mode="yt_search")
    await call.message.edit_text(
        "🔍 Введи запрос для поиска на YouTube:\n\n<i>Например: Linkin Park Numb</i>",
        parse_mode="HTML",
        reply_markup=sc_cancel_keyboard(),
    )
    await state.set_state(SCSearchFlow.yt_search_query)


@router.callback_query(SCSearchFlow.sc_menu, F.data == "sc:url")
async def on_sc_url(call: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(sc_input_mode="url", sc_url_allow_playlist=False)
    await call.message.edit_text(_SC_URL_TEXT, parse_mode="HTML", reply_markup=sc_cancel_keyboard())
    await state.set_state(SCSearchFlow.sc_url_input)


@router.callback_query(SCSearchFlow.sc_menu, F.data == "sc:search_again")
async def on_sc_search_again(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    mode = data.get("sc_input_mode")
    if mode == "url":
        await call.message.edit_text(_SC_URL_TEXT, parse_mode="HTML", reply_markup=sc_cancel_keyboard())
        await state.set_state(SCSearchFlow.sc_url_input)
    elif mode == "yt_search":
        await call.message.edit_text(
            "🔍 Введи запрос для поиска на YouTube:\n\n<i>Например: Linkin Park Numb</i>",
            parse_mode="HTML",
            reply_markup=sc_cancel_keyboard(),
        )
        await state.set_state(SCSearchFlow.yt_search_query)
    else:
        await call.message.edit_text(
            "🔍 Введи запрос для поиска трека:\n\n<i>Например: Linkin Park Numb</i>",
            parse_mode="HTML",
            reply_markup=sc_cancel_keyboard(),
        )
        await state.set_state(SCSearchFlow.sc_search_query)


@router.callback_query(SCSearchFlow.sc_menu, F.data == "sc:batch")
async def on_sc_batch_menu(call: CallbackQuery, state: FSMContext) -> None:
    if _sc_is_disabled_for(call.from_user.id):
        await call.answer("⛔ Скачивание с SoundCloud временно недоступно. Попробуй позже.", show_alert=True)
        return
    if not await is_batch_allowed(call.from_user.id, call.from_user.username):
        await _show_batch_access_page(call, back_cb="batch_req_back:sc_menu")
        return
    await call.message.edit_text(
        "📥 <b>Скачать плейлист с SoundCloud</b>\n\n" + _TOKEN_GUIDE,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=sc_batch_token_keyboard(),
    )
    await state.set_state(SCBatchFlow.sc_ym_token)


@router.callback_query(SCSearchFlow.sc_menu, F.data == "sc:back")
async def on_sc_back(call: CallbackQuery, state: FSMContext) -> None:
    await call.message.edit_text("👋 Привет! Что хочешь сделать?\n\n💡 Пришли ссылку на альбом или плейлист из ЯМ / Spotify — сразу предложу действия.", reply_markup=service_keyboard())
    await state.set_state(ExportFlow.choosing_service)


@router.callback_query(F.data == "batch_req_back:sc_menu")
async def on_batch_req_back_sc_menu(call: CallbackQuery, state: FSMContext) -> None:
    await call.message.edit_text(_SC_MENU_TEXT, parse_mode="HTML", reply_markup=sc_menu_keyboard())
    await state.set_state(SCSearchFlow.sc_menu)


# ── SC: Inline offer after YM .txt export ─────────────────────────────────────

@router.callback_query(F.data == "sc:batch_from_ym")
async def on_sc_batch_from_ym(call: CallbackQuery, state: FSMContext) -> None:
    if not await is_batch_allowed(call.from_user.id, call.from_user.username):
        await _show_batch_access_page(call, back_cb="batch_req_back:main")
        return
    data = await state.get_data()
    sc_tracks = data.get("sc_tracks")
    if not sc_tracks:
        await call.answer(
            "Данные плейлиста недоступны. Введи /start чтобы начать заново.",
            show_alert=True,
        )
        return

    try:
        await call.message.edit_reply_markup(reply_markup=EMPTY_KB)
    except Exception:
        pass

    await state.update_data(sc_resume_back_cb="sc_menu")
    msg = await call.message.answer(
        f"📥 Готов скачать <b>{len(sc_tracks)}</b> треков с SoundCloud.\n\nС какого трека начать?",
        parse_mode="HTML",
        reply_markup=sc_resume_keyboard(zip_mode=data.get("zip_mode", False)),
    )
    set_active_msg(call.from_user.id, msg.message_id)
    await state.set_state(SCBatchFlow.sc_resume_choice)


# ── SC: Search query ──────────────────────────────────────────────────────────

@router.message(SCSearchFlow.sc_search_query)
async def on_sc_search_query(message: Message, state: FSMContext) -> None:
    user_id, username = _get_user_info(message)
    if not message.text:
        await message.answer("❌ Нужно отправить текстовый запрос.", reply_markup=sc_cancel_keyboard())
        return
    query = message.text.strip()
    status_msg = await message.answer("🔍 Ищу в базе…")
    set_active_msg(user_id, status_msg.message_id)
    cache_hits = await search_cache_fuzzy(query)
    if cache_hits:
        await state.update_data(cache_pending_query=query, cache_fallback_source="sc", cache_hits=cache_hits)
        await state.set_state(SCSearchFlow.sc_cache_results)
        lines = "\n".join(
            f"• <b>{h['artist']} — {h['title']}</b>" if (h.get('artist') or h.get('title'))
            else f"• <b>{h.get('cache_key', '?')}</b>"
            for h in cache_hits
        )
        await status_msg.edit_text(
            f"⚡ Нашёл в кэше — это нужный трек?\n\n{lines}",
            parse_mode="HTML",
            reply_markup=cache_results_keyboard(cache_hits, "sc"),
        )
        return
    await _run_search_after_cache(status_msg, state, query, "sc", user_id, username)


# ── SC: Pick from search results ──────────────────────────────────────────────

@router.callback_query(SCSearchFlow.sc_search_results, F.data.startswith("sc_pick:"))
async def on_sc_pick(call: CallbackQuery, state: FSMContext) -> None:
    user_id, username = _get_user_info(call)
    idx = int(call.data.split(":", 1)[1])
    data = await state.get_data()
    results_data = data.get("sc_search_results", [])

    if idx >= len(results_data):
        await call.answer("Результат не найден.", show_alert=True)
        return

    r = results_data[idx]
    result = SCResult(url=r["url"], title=r["title"], artist=r["artist"], duration=r["duration"])

    await call.message.edit_text(
        f"⏳ Скачиваю: <b>{result.artist} — {result.title}</b>…",
        parse_mode="HTML",
    )
    await _sc_download_and_send(call.message, state, result, user_id, return_to_menu=True, username=username)


# ── YouTube: Search query ─────────────────────────────────────────────────────

@router.message(SCSearchFlow.yt_search_query)
async def on_yt_search_query(message: Message, state: FSMContext) -> None:
    user_id, username = _get_user_info(message)
    if not message.text:
        await message.answer("❌ Нужно отправить текст — название трека.", reply_markup=sc_cancel_keyboard())
        return
    query = message.text.strip()
    status_msg = await message.answer("🔍 Ищу в базе…")
    set_active_msg(user_id, status_msg.message_id)
    cache_hits = await search_cache_fuzzy(query)
    if cache_hits:
        await state.update_data(cache_pending_query=query, cache_fallback_source="yt", cache_hits=cache_hits)
        await state.set_state(SCSearchFlow.sc_cache_results)
        lines = "\n".join(
            f"• <b>{h['artist']} — {h['title']}</b>" if (h.get('artist') or h.get('title'))
            else f"• <b>{h.get('cache_key', '?')}</b>"
            for h in cache_hits
        )
        await status_msg.edit_text(
            f"⚡ Нашёл в кэше — это нужный трек?\n\n{lines}",
            parse_mode="HTML",
            reply_markup=cache_results_keyboard(cache_hits, "yt"),
        )
        return
    await _run_search_after_cache(status_msg, state, query, "yt", user_id, username)


# ── YouTube: Pick from search results ─────────────────────────────────────────

@router.callback_query(SCSearchFlow.yt_search_results, F.data.startswith("sc_pick:"))
async def on_yt_pick(call: CallbackQuery, state: FSMContext) -> None:
    user_id, username = _get_user_info(call)
    idx = int(call.data.split(":", 1)[1])
    data = await state.get_data()
    results_data = data.get("yt_search_results", [])

    if idx >= len(results_data):
        await call.answer("Результат не найден.", show_alert=True)
        return

    r = results_data[idx]
    result = SCResult(url=r["url"], title=r["title"], artist=r["artist"], duration=r["duration"])

    await call.message.edit_text(
        f"⏳ Скачиваю: <b>{result.artist} — {result.title}</b>…",
        parse_mode="HTML",
    )
    await _sc_download_and_send(call.message, state, result, user_id, return_to_menu=True, username=username, source="yt")


# ── Cache: Pick from cache results ───────────────────────────────────────────

@router.callback_query(SCSearchFlow.sc_cache_results, F.data.startswith("cache_pick:"))
async def on_cache_pick(call: CallbackQuery, state: FSMContext) -> None:
    user_id, username = _get_user_info(call)
    idx = int(call.data.split(":", 1)[1])
    data = await state.get_data()
    hits = data.get("cache_hits", [])

    if idx >= len(hits):
        await call.answer("Результат не найден.", show_alert=True)
        return

    hit = hits[idx]
    display = (
        f"{hit['artist']} — {hit['title']}" if (hit.get('artist') or hit.get('title'))
        else hit.get('cache_key', '?')
    )
    await call.message.edit_text(
        f"⚡ Отправляю из кэша: <b>{display}</b>…",
        parse_mode="HTML",
    )
    try:
        hit_key = hit.get("cache_key", "")
        sent_msg = await call.message.answer_audio(
            audio=hit["file_id"],
            title=hit["title"],
            performer=hit["artist"],
            reply_markup=track_feedback_keyboard(hit_key) if hit_key else None,
        )
        asyncio.create_task(log_track_sent(user_id, hit["file_id"], hit["artist"], hit["title"], "sc",
            sent_msg.audio.duration if sent_msg and sent_msg.audio else None,
            sent_msg.audio.thumbnail.file_id if sent_msg and sent_msg.audio and sent_msg.audio.thumbnail else None))
        await log_event(user_id, username, "sc_search", "success",
                  track_count=1, detail=f"{hit['artist']} — {hit['title']} [cache]")
        try:
            await call.message.delete()
        except Exception:
            pass
    except Exception as e:
        log.warning("Cache send_audio stale file_id user=%s key=%s: %s", user_id, hit["cache_key"], e)
        await delete_cached_file_id(hit["cache_key"])
        query = data.get("cache_pending_query", display)
        source = data.get("cache_fallback_source", "sc")
        await call.message.edit_text("⏳ Кэш устарел, ищу заново…")
        await _run_search_after_cache(call.message, state, query, source, user_id, username)
        return

    done_msg = await call.message.answer("✅ Готово! Скачать ещё?", reply_markup=sc_after_download_keyboard())
    set_active_msg(call.from_user.id, done_msg.message_id)
    await state.set_state(SCSearchFlow.sc_menu)


async def _run_search_after_cache(
    status_msg,
    state: FSMContext,
    query: str,
    source: str,
    user_id: int,
    username: str,
) -> None:
    """Enrich free-text query with canonical metadata (Deezer/iTunes) then search SC or YT."""
    enriched = await enrich_query_metadata(query)
    c_artist = enriched["artist"] if enriched else ""
    c_title = enriched["title"] if enriched else ""
    c_dur = enriched.get("duration") if enriched else None
    c_cover = enriched.get("cover_url", "") if enriched else ""
    search_q = f"{c_artist} {c_title}".strip() if (c_artist and c_title) else query

    if enriched and (c_artist or c_title):
        exact_cached = await get_cached_file_id(_make_cache_key(c_artist, c_title))
        if exact_cached:
            canon_result = SCResult(url="", artist=c_artist, title=c_title, duration=c_dur or 0)
            await status_msg.edit_text(
                f"⚡ Нашёл в базе: <b>{c_artist} — {c_title}</b>…",
                parse_mode="HTML",
            )
            await _sc_download_and_send(
                status_msg, state, canon_result, user_id, return_to_menu=True, username=username, source=source,
                canonical_artist=c_artist, canonical_title=c_title, canonical_cover_url=c_cover,
            )
            return

    if source == "sc":
        await status_msg.edit_text("🔍 Ищу на SoundCloud…")
        try:
            results = await search_with_proxy_rotation(search_q, max_results=5, bot=status_msg.bot)
        except Exception as e:
            log.exception("SC search error user=%s: %s", user_id, e)
            await state.update_data(sc_yt_fallback_query=search_q)
            await status_msg.edit_text(
                f"😔 SoundCloud недоступен.\n\nПопробовать найти <b>{search_q}</b> на YouTube?",
                parse_mode="HTML",
                reply_markup=yt_fallback_keyboard(),
            )
            await state.set_state(SCSearchFlow.sc_menu)
            return
        if not results:
            await status_msg.edit_text("😔 Ничего не найдено.", reply_markup=sc_cancel_keyboard())
            return
        best = pick_best_candidate(
            search_q, results, provider="sc", min_score=78.0,
            expected_duration=c_dur, req_artist=c_artist, req_title=c_title,
        )
        if best is not None:
            disp_artist = c_artist or best.artist
            disp_title = c_title or best.title
            pre_cached = await get_cached_file_id(_make_cache_key(disp_artist, disp_title))
            await status_msg.edit_text(
                f"{'⚡ Нашёл в базе' if pre_cached else '⏳ Скачиваю'}: <b>{disp_artist} — {disp_title}</b>…",
                parse_mode="HTML",
            )
            await _sc_download_and_send(
                status_msg, state, best, user_id, return_to_menu=True, username=username, source="sc",
                canonical_artist=c_artist, canonical_title=c_title, canonical_cover_url=c_cover,
            )
        else:
            await state.update_data(sc_search_results=[
                {"url": r.url, "title": r.title, "artist": r.artist, "duration": r.duration}
                for r in results
            ])
            await status_msg.edit_text(
                "🔍 Точного совпадения не найдено. Выбери трек из результатов:",
                reply_markup=sc_results_keyboard(results),
            )
            await state.set_state(SCSearchFlow.sc_search_results)
    else:
        await status_msg.edit_text("🔍 Ищу на YouTube…")
        try:
            results = await sc_downloader.search_youtube(search_q, max_results=5)
        except Exception as e:
            log.exception("YT search error user=%s: %s", user_id, e)
            await status_msg.edit_text("❌ Ошибка поиска. Попробуй ещё раз.", reply_markup=sc_cancel_keyboard())
            return
        if not results:
            await status_msg.edit_text("😔 Ничего не найдено.", reply_markup=sc_cancel_keyboard())
            return
        best = pick_best_candidate(
            search_q, results, provider="yt", min_score=78.0,
            expected_duration=c_dur, req_artist=c_artist, req_title=c_title,
        )
        if best is not None:
            disp_artist = c_artist or best.artist
            disp_title = c_title or best.title
            pre_cached = await get_cached_file_id(_make_cache_key(disp_artist, disp_title))
            await status_msg.edit_text(
                f"{'⚡ Нашёл в базе' if pre_cached else '⏳ Скачиваю'}: <b>{disp_artist} — {disp_title}</b>…",
                parse_mode="HTML",
            )
            await _sc_download_and_send(
                status_msg, state, best, user_id, return_to_menu=True, username=username, source="yt",
                canonical_artist=c_artist, canonical_title=c_title, canonical_cover_url=c_cover,
            )
        else:
            await state.update_data(yt_search_results=[
                {"url": r.url, "title": r.title, "artist": r.artist, "duration": r.duration}
                for r in results
            ])
            await status_msg.edit_text(
                "🔍 Точного совпадения не найдено. Выбери трек из результатов:",
                reply_markup=sc_results_keyboard(results),
            )
            await state.set_state(SCSearchFlow.yt_search_results)


async def show_chat_choices(
    status: Message,
    state: FSMContext,
    ranked: list[tuple[float, str, SCResult]],
    context: dict,
    heading: str,
    *,
    cached_hits: list[dict] | None = None,
) -> None:
    choices = [
        {"provider": provider, **dataclasses.asdict(result)} for _, provider, result in ranked
    ]
    for hit in cached_hits or []:
        choices.append({
            "cache_key": hit["cache_key"], "artist": hit["artist"], "title": hit["title"],
            "duration": hit.get("duration") or 0, "url": "", "provider": hit.get("provider") or "sc",
        })
    if not choices:
        await status.edit_text("😔 Ничего не найдено.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[]))
        return
    await save_message_context(
        state, "song-choices", status.message_id,
        {"context": context, "choices": choices},
    )
    await status.edit_text(
        heading, parse_mode="HTML",
        reply_markup=sc_results_keyboard([
            SCResult(url=choice["url"], artist=choice["artist"], title=choice["title"], duration=choice["duration"])
            for choice in choices
        ], chat_search=True),
    )


async def _send_chat_cache(
    status: Message, state: FSMContext, entry: dict, context: dict, user_id: int, username: str | None,
) -> bool:
    artist, title, key = entry["artist"], entry["title"], entry["cache_key"]
    file_id = entry["file_id"]
    provider = entry.get("provider") or "sc"
    if not is_duration_compatible(None, entry.get("duration"), provider=provider):
        return False
    try:
        sent = await status.answer_audio(audio=file_id, title=title, performer=artist,
                                         reply_markup=track_feedback_keyboard(key))
    except Exception:
        log.warning("Cached chat search could not deliver %r", key, exc_info=True)
        return False
    await remember_delivered_track(state, sent, context, entry.get("source_url", ""), file_id)
    asyncio.create_task(log_track_sent(
        user_id, file_id, artist, title, provider,
        sent.audio.duration, sent.audio.thumbnail.file_id if sent.audio.thumbnail else None,
        message_id=sent.message_id,
    ))
    await log_event(user_id, username, f"{provider}_search", "success", track_count=1, detail=f"{artist} — {title}")
    await status.delete()
    return True


async def run_chat_search(message: Message, state: FSMContext, query: str) -> None:
    user_id, username = _get_user_info(message)
    status = await message.answer("🔍 Ищу в базе…")
    context = {"query": query}
    normalized = sorted(recording_text(query).split())
    cache_hits = [hit for hit in await search_cache_fuzzy(query) if hit.get("artist") and hit.get("title")]
    unusable_cache = set()
    for hit in cache_hits:
        if normalized != sorted(recording_text(f'{hit["artist"]} {hit["title"]}').split()):
            continue
        entry = await get_cached_entry(hit["cache_key"])
        if entry and await _send_chat_cache(status, state, entry, context, user_id, username):
            return
        unusable_cache.add(hit["cache_key"])

    await status.edit_text("⏳ Загружаю…")
    metadata = await enrich_query_metadata(query)
    expected = None
    if metadata:
        requested = recording_text(query)
        metadata_title = recording_text(metadata["title"])
        metadata_artist = recording_text(metadata["artist"])
        if (
            metadata_title and metadata_artist and metadata_title in requested
            and metadata_artist in requested and requested not in {metadata_title, metadata_artist}
        ):
            expected = metadata

    ranked = await default_resolver.search_candidates(
        query, bot=message.bot,
        artist=expected["artist"] if expected else "",
        title=expected["title"] if expected else "",
        duration=expected.get("duration") if expected else None,
    )
    if expected and expected.get("duration") and is_confident_match(
        ranked, expected["artist"], expected["title"], expected["duration"],
    ):
        _, provider, result = ranked[0]
        await _sc_download_and_send(
            status, state, result, user_id, return_to_menu=False, username=username, source=provider,
            canonical_artist=expected["artist"], canonical_title=expected["title"],
            canonical_cover_url=expected.get("cover_url", ""),
            search_context={**context, "duration": expected["duration"]}, expected_duration=expected["duration"],
        )
        return
    cached_choices = [] if ranked else [
        hit for hit in cache_hits if hit["cache_key"] not in unusable_cache
        and is_duration_compatible(None, hit.get("duration"), provider=hit.get("provider", ""))
    ]
    heading = f"«<b>{escape(query)}</b>»"
    if len(ranked or cached_choices) > 1:
        heading = f"Нашёл несколько вариантов по запросу {heading}"
    await show_chat_choices(status, state, ranked, context, heading, cached_hits=cached_choices)


@chat_search_router.message(F.chat.type == "private", F.text)
async def on_chat_search(message: Message, state: FSMContext) -> None:
    query = message.text.strip()
    if await state.get_state() not in {item.state if item else None for item in _CHAT_SEARCH_STATES}:
        from .fallback import fallback_message
        await fallback_message(message, state)
        return
    if (
        not 2 <= len(query) <= 120
        or query.startswith(("/", "@"))
        or re.search(r"https?://|www\.|[\w-]+\.[a-z]{2,}/", query, re.I)
        or query.casefold().strip(" !?.") in {"привет", "спасибо", "здравствуйте", "hello", "thanks"}
    ):
        return
    await run_chat_search(message, state, query)


@router.callback_query(F.data.startswith("song:pick:"))
async def on_chat_song_pick(call: CallbackQuery, state: FSMContext) -> None:
    saved = await load_message_context(state, "song-choices", call.message.message_id)
    choices = saved.get("choices", [])
    index = call.data.rsplit(":", 1)[-1]
    if not index.isdecimal() or not 0 <= int(index) < len(choices):
        await call.answer("Эта кнопка устарела. Введи /start чтобы начать заново.", show_alert=True)
        return
    selected = dict(choices[int(index)])
    provider = selected.pop("provider")
    cache_key = selected.pop("cache_key", None)
    user_id, username = _get_user_info(call)
    if cache_key:
        entry = await get_cached_entry(cache_key)
        if entry and await _send_chat_cache(call.message, state, entry, saved["context"], user_id, username):
            await call.answer()
        else:
            await call.answer("😔 Ничего не найдено.", show_alert=True)
        return
    await call.answer()
    try:
        await call.message.edit_reply_markup(reply_markup=EMPTY_KB)
    except Exception:
        pass
    await _sc_download_and_send(
        call.message, state, SCResult(**selected), user_id, return_to_menu=False,
        username=username, source=provider, search_context=saved["context"], skip_cache=True,
        expected_duration=saved["context"].get("duration") if not saved["context"].get("query") else None,
    )


@router.callback_query(SCSearchFlow.sc_cache_results, F.data == "cache_miss")
async def on_cache_miss(call: CallbackQuery, state: FSMContext) -> None:
    user_id, username = _get_user_info(call)
    data = await state.get_data()
    query = data.get("cache_pending_query", "")
    source = data.get("cache_fallback_source", "sc")
    await _run_search_after_cache(call.message, state, query, source, user_id, username)


# ── Inline search: deep link from inline mode ─────────────────────────────────

@router.callback_query(SCSearchFlow.sc_menu, F.data.startswith("inline_search:"))
async def on_inline_search(call: CallbackQuery, state: FSMContext) -> None:
    user_id, username = _get_user_info(call)
    action = call.data.split(":", 1)[1]

    if action == "cancel":
        await call.message.edit_text("👋 Привет! Что хочешь сделать?\n\n💡 Пришли ссылку на альбом или плейлист из ЯМ / Spotify — сразу предложу действия.", reply_markup=service_keyboard())
        await state.clear()
        return

    data = await state.get_data()
    query = data.get("inline_search_query", "")
    if not query:
        await call.answer("Запрос не найден.", show_alert=True)
        return

    source = action  # "sc" or "yt"
    await state.update_data(cache_pending_query=query, cache_fallback_source=source)

    cache_hits = await search_cache_fuzzy(query)
    if cache_hits:
        await state.update_data(cache_hits=cache_hits)
        lines = "\n".join(
            f"• <b>{h['artist']} — {h['title']}</b>" if (h.get("artist") or h.get("title"))
            else f"• <b>{h.get('cache_key', '?')}</b>"
            for h in cache_hits
        )
        await call.message.edit_text(
            f"⚡ Нашёл в кэше — это нужный трек?\n\n{lines}",
            parse_mode="HTML",
            reply_markup=cache_results_keyboard(cache_hits, source),
        )
        await state.set_state(SCSearchFlow.sc_cache_results)
        return

    await _run_search_after_cache(call.message, state, query, source, user_id, username)


# ── SC: Download by URL ───────────────────────────────────────────────────────

@router.message(SCSearchFlow.sc_url_input)
async def on_sc_url_input(message: Message, state: FSMContext) -> None:
    user_id, username = _get_user_info(message)

    if not message.text or not message.text.strip().startswith("http"):
        await message.answer("❌ Нужно отправить ссылку (должна начинаться с http).",
                             reply_markup=sc_cancel_keyboard())
        return

    url = message.text.strip()
    data = await state.get_data()
    yt_only = data.get("sc_url_yt_only", False)

    if yt_only and not any(h in url for h in ("youtube.com", "youtu.be", "music.youtube.com")):
        await message.answer(
            "❌ Нужна ссылка на YouTube (youtube.com или youtu.be).",
            reply_markup=sc_cancel_keyboard(),
        )
        return

    status_msg = await message.answer("⏳ Получаю информацию по ссылке…")
    set_active_msg(user_id, status_msg.message_id)

    async def _on_yt_geo_block():
        await status_msg.edit_text(
            "⚠️ Видео заблокировано в регионе сервера. Скачиваю через прокси, ожидайте…",
            parse_mode="HTML",
        )

    is_youtube = sc_downloader._is_youtube_url(url)
    try:
        if is_youtube:
            info = await extract_yt_url_info_with_proxy_rotation(url, message.bot, on_geo_block=_on_yt_geo_block)
        else:
            info = await sc_downloader.extract_url_info(url)
    except Exception as e:
        log.warning("SC URL extract failed user=%s url=%s: %s", user_id, url, e)
        await status_msg.edit_text(
            "❌ Не удалось получить информацию. Проверь ссылку и попробуй ещё раз.",
            reply_markup=sc_cancel_keyboard(),
        )
        return

    allow_playlist = data.get("sc_url_allow_playlist", True)

    if info["type"] == "track":
        result = info["result"]
        await status_msg.edit_text(
            f"⏳ Скачиваю: <b>{result.artist} — {result.title}</b>…",
            parse_mode="HTML",
        )
        await _sc_download_and_send(status_msg, state, result, user_id,
                                    return_to_menu=True, username=username,
                                    source="yt" if is_youtube else "sc")
    else:
        if not allow_playlist:
            await status_msg.edit_text(
                "📋 Это плейлист или альбом.\n\n"
                "Для скачивания плейлистов и альбомов используй раздел "
                "<b>«Плейлист / Альбом по ссылке»</b> в главном меню.",
                parse_mode="HTML",
                reply_markup=sc_cancel_keyboard(),
            )
            return
        entries = info["entries"]
        title = info["title"]
        if not entries:
            await status_msg.edit_text(
                "😔 Плейлист пуст или не удалось загрузить треки.",
                reply_markup=sc_cancel_keyboard(),
            )
            return
        back_cb = data.get("sc_resume_back_cb", "sc_menu")
        tracks = [{"url": e.url, "artist": e.artist, "title": e.title} for e in entries]
        await state.update_data(sc_tracks=tracks, sc_resume_back_cb=back_cb, sc_filter_artists=[], sc_original_tracks=None, zip_mode=False)
        await status_msg.edit_text(
            f'<tg-emoji emoji-id="6039802767931871481">📥</tg-emoji> '
            f'Найдено <b>{len(tracks)}</b> треков в плейлисте «{title}».\n\nС какого трека начать?',
            parse_mode="HTML",
            reply_markup=sc_resume_keyboard(zip_mode=False),
        )
        await state.set_state(SCBatchFlow.sc_resume_choice)


# ── SC: YouTube fallback ──────────────────────────────────────────────────────

@router.callback_query(F.data == "sc:yt_fallback")
async def on_sc_yt_fallback(call: CallbackQuery, state: FSMContext) -> None:
    user_id, username = _get_user_info(call)
    data = await state.get_data()
    query = (data.get("sc_yt_fallback_query") or "").strip()

    if not query:
        await call.answer("Запрос не найден.", show_alert=True)
        return

    await call.answer()
    status_msg = await call.message.edit_text("🔍 Ищу на YouTube…")

    try:
        results = await sc_downloader.search_youtube(query, max_results=5)
    except Exception as e:
        log.exception("YT fallback search failed user=%s query=%r: %s", user_id, query, e)
        await status_msg.edit_text("❌ Ошибка поиска на YouTube.", reply_markup=sc_cancel_keyboard())
        return

    if not results:
        await status_msg.edit_text("😔 Ничего не найдено на YouTube.", reply_markup=sc_cancel_keyboard())
        return

    best = pick_best_candidate(query, results, provider="yt", min_score=80.0)
    if best is not None:
        pre_cached = await get_cached_file_id(_make_cache_key(best.artist, best.title))
        await status_msg.edit_text(
            f"{'⚡ Нашёл в базе' if pre_cached else '⏳ Скачиваю'}: <b>{best.artist} — {best.title}</b>…",
            parse_mode="HTML",
        )
        await _sc_download_and_send(status_msg, state, best, user_id, return_to_menu=True, username=username, source="yt")
    else:
        await state.update_data(yt_search_results=[
            {"url": r.url, "title": r.title, "artist": r.artist, "duration": r.duration}
            for r in results
        ])
        await status_msg.edit_text(
            "🔍 Точного совпадения не найдено. Выбери трек из результатов:",
            reply_markup=sc_results_keyboard(results),
        )
        await state.set_state(SCSearchFlow.yt_search_results)


# ── SC: Cancel (back to menu) ─────────────────────────────────────────────────

@router.callback_query(F.data == "sc:cancel")
async def on_sc_cancel(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if data.get("sc_cancel_target") == "share_source":
        await state.update_data(sc_cancel_target=None)
        await call.message.edit_text("Выбери источник плейлиста:", reply_markup=share_source_keyboard())
        await state.set_state(ExportFlow.choosing_service)
        return
    await call.message.edit_text(_SC_MENU_TEXT, parse_mode="HTML", reply_markup=sc_menu_keyboard())
    await state.set_state(SCSearchFlow.sc_menu)


# ── SC: Batch via YM auth ─────────────────────────────────────────────────────

@router.message(SCBatchFlow.sc_ym_token)
async def on_sc_ym_token(message: Message, state: FSMContext) -> None:
    user_id, username = _get_user_info(message)

    if not message.text:
        await message.answer("❌ Нужно отправить текст — токен из адресной строки браузера.")
        return

    token = message.text.strip()
    if len(token) < 10:
        await message.answer(
            "❌ Токен слишком короткий. Отправь токен ещё раз.",
            parse_mode="HTML",
        )
        return

    status_msg = await message.answer("⏳ Проверяю токен…")
    set_active_msg(user_id, status_msg.message_id)
    try:
        source = YandexMusicSource(token)
        await source._get_client()
    except Exception as e:
        log.warning("SC batch YM auth failed user=%s: %s", user_id, e)
        await log_event(user_id, username, "auth_fail", "error", detail=type(e).__name__)
        await status_msg.edit_text(
            "❌ Не удалось авторизоваться. Отправь токен ещё раз.",
            parse_mode="HTML",
        )
        return

    try:
        playlists = await source.get_playlists()
    except Exception as e:
        log.exception("SC batch get_playlists failed user=%s: %s", user_id, e)
        await status_msg.edit_text(
            "❌ Не удалось загрузить плейлисты. Нажми /start чтобы начать заново.",
        )
        return

    playlists = [{"kind": "liked", "title": "❤️ Любимые треки"}] + playlists

    await state.update_data(sc_ym_token=token, sc_playlists=playlists)
    await status_msg.edit_text("📋 Выбери плейлист:", reply_markup=sc_playlists_keyboard(playlists))
    await state.set_state(SCBatchFlow.sc_ym_playlist)


@router.callback_query(SCBatchFlow.sc_ym_playlist, F.data.startswith("sc_pl:"))
async def on_sc_ym_playlist_selected(call: CallbackQuery, state: FSMContext) -> None:
    user_id, _ = _get_user_info(call)
    playlist_id = call.data.split(":", 1)[1]
    data = await state.get_data()

    token = data.get("sc_ym_token")
    playlists = data.get("sc_playlists", [])
    title = next((p["title"] for p in playlists if str(p["kind"]) == playlist_id), "playlist")

    await call.message.edit_text(f"⏳ Загружаю треки из «{title}»…")

    try:
        source = YandexMusicSource(token)
        if playlist_id == "liked":
            tracks = await source.get_liked_tracks()
        else:
            tracks = await source.get_playlist_tracks(playlist_id)
    except Exception as e:
        log.exception("SC batch playlist load failed user=%s: %s", user_id, e)
        await call.message.edit_text(
            "❌ Не удалось загрузить плейлист. Нажми /start чтобы начать заново.",
        )
        await state.clear()
        return

    if not tracks:
        await call.message.edit_text("😔 Плейлист пуст.", reply_markup=sc_menu_keyboard())
        await state.set_state(SCSearchFlow.sc_menu)
        return

    await state.update_data(sc_tracks=tracks, sc_resume_back_cb="sc_ym_playlists", sc_filter_artists=[], sc_original_tracks=None, zip_mode=False)
    await call.message.edit_text(
        f"📥 Готов скачать <b>{len(tracks)}</b> треков с SoundCloud из «{title}».\n\nС какого трека начать?",
        parse_mode="HTML",
        reply_markup=sc_resume_keyboard(zip_mode=False),
    )
    await state.set_state(SCBatchFlow.sc_resume_choice)


# ── SC: Resume choice ─────────────────────────────────────────────────────────

@router.callback_query(SCBatchFlow.sc_resume_choice, F.data == "sc_resume:back")
async def on_sc_resume_back(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    back_cb = data.get("sc_resume_back_cb", "sc_menu")

    if back_cb == "collection" and data.get("sc_collection"):
        from .collection_router import show_collection
        collection = data["sc_collection"]
        await show_collection(call.message, state, **collection)
        await state.set_state(None)
        return

    if back_cb == "sc_ym_playlists":
        playlists = data.get("sc_playlists", [])
        if playlists:
            await call.message.edit_text("📋 Выбери плейлист:", reply_markup=sc_playlists_keyboard(playlists))
            await state.set_state(SCBatchFlow.sc_ym_playlist)
            return
        back_cb = "sc_menu"

    if back_cb == "yms_actions":
        tracks = data.get("yms_tracks", [])
        title = data.get("yms_playlist_title", "Плейлист")
        safe_title = (title[:50] if title else "Плейлист")
        await call.message.edit_text(
            f'✅ <b>«{safe_title}»</b> — {len(tracks)} треков.\n\nЧто делаем?',
            parse_mode="HTML",
            reply_markup=ym_share_actions_keyboard(),
        )
        await state.set_state(YMShareFlow.actions)
        return

    if back_cb == "spotify_actions":
        tracks = data.get("spotify_tracks", [])
        title = data.get("spotify_title", "Spotify")
        safe_title = title[:50]
        await call.message.edit_text(
            f'✅ <b>«{safe_title}»</b> — {len(tracks)} треков.\n\nЧто делаем?',
            parse_mode="HTML",
            reply_markup=spotify_actions_keyboard(),
        )
        await state.set_state(SpotifyFlow.actions)
        return

    if back_cb == "export_actions":
        await call.message.edit_text(
            "Что экспортируем?",
            reply_markup=export_type_keyboard(),
        )
        await state.set_state(ExportFlow.choosing_export_type)
        return

    if back_cb == "share_source":
        await call.message.edit_text("Выбери источник плейлиста:", reply_markup=share_source_keyboard())
        await state.set_state(ExportFlow.choosing_service)
        return

    # default: sc_menu
    await call.message.edit_text(_SC_MENU_TEXT, parse_mode="HTML", reply_markup=sc_menu_keyboard())
    await state.set_state(SCSearchFlow.sc_menu)


@router.callback_query(SCBatchFlow.sc_resume_choice, F.data == "sc_resume:start")
async def on_sc_resume_start(call: CallbackQuery, state: FSMContext) -> None:
    user_id = call.from_user.id
    if user_id in _cancel_events:
        await call.answer("⚠️ У тебя уже идёт скачивание.", show_alert=True)
        return
    data = await state.get_data()
    tracks = data.get("sc_tracks", [])
    await _try_start_or_queue(
        call, state, user_id, call.from_user.username, tracks, 0,
        f"▶️ Начинаю с первого трека (всего {len(tracks)})…",
    )


@router.callback_query(SCBatchFlow.sc_resume_choice, F.data == "sc_resume:start_reversed")
async def on_sc_resume_start_reversed(call: CallbackQuery, state: FSMContext) -> None:
    user_id = call.from_user.id
    if user_id in _cancel_events:
        await call.answer("⚠️ У тебя уже идёт скачивание.", show_alert=True)
        return
    data = await state.get_data()
    tracks = list(reversed(data.get("sc_tracks", [])))
    await state.update_data(sc_tracks=tracks)
    await _try_start_or_queue(
        call, state, user_id, call.from_user.username, tracks, 0,
        f"▶️ Начинаю с первого трека (всего {len(tracks)})…",
    )


@router.callback_query(SCBatchFlow.sc_resume_choice, F.data == "sc_resume:seek")
async def on_sc_resume_seek(call: CallbackQuery, state: FSMContext) -> None:
    await call.message.edit_text(
        "⏩ Введи название трека, с которого хочешь продолжить (или его часть):",
        reply_markup=_BATCH_OPTIONS_BACK,
    )
    await state.set_state(SCBatchFlow.sc_resume_input)


@router.message(SCBatchFlow.sc_resume_input)
async def on_sc_resume_input(message: Message, state: FSMContext) -> None:
    if not message.text:
        msg = await message.answer("❌ Нужно отправить текст — название трека.", reply_markup=_BATCH_OPTIONS_BACK)
        set_active_msg(message.from_user.id, msg.message_id)
        return

    query = message.text.strip()
    data = await state.get_data()
    tracks = data.get("sc_tracks", [])

    best_idx, best_score = 0, 0
    for i, t in enumerate(tracks):
        candidate = f"{t.get('artist', '')} {t.get('title', '')}".lower()
        score = fuzz.token_sort_ratio(query.lower(), candidate)
        if score > best_score:
            best_score = score
            best_idx = i

    if best_score < 30:
        msg = await message.answer(
            "😔 Трек не найден в плейлисте. Попробуй другое название.",
            reply_markup=_BATCH_OPTIONS_BACK,
        )
        set_active_msg(message.from_user.id, msg.message_id)
        return

    next_idx = best_idx + 1
    if next_idx >= len(tracks):
        msg = await message.answer(
            "ℹ️ Это последний трек в плейлисте — нечего скачивать после него.",
            reply_markup=_BATCH_OPTIONS_BACK,
        )
        set_active_msg(message.from_user.id, msg.message_id)
        return

    found = tracks[best_idx]
    nxt = tracks[next_idx]
    confirm_text = (
        f"Найден трек <b>{best_idx + 1}/{len(tracks)}</b> — "
        f"{found.get('artist')} — {found.get('title')}\n\n"
        f"Начну со следующего: <b>{next_idx + 1}/{len(tracks)}</b> — "
        f"{nxt.get('artist')} — {nxt.get('title')}\n\n"
        "Верно?"
    )
    await state.update_data(sc_resume_idx=next_idx)
    msg = await message.answer(confirm_text, parse_mode="HTML", reply_markup=sc_resume_confirm_keyboard())
    set_active_msg(message.from_user.id, msg.message_id)
    await state.set_state(SCBatchFlow.sc_resume_confirm)


@router.callback_query(SCBatchFlow.sc_resume_confirm, F.data == "sc_resume:confirm")
async def on_sc_resume_confirm(call: CallbackQuery, state: FSMContext) -> None:
    user_id = call.from_user.id
    if user_id in _cancel_events:
        await call.answer("⚠️ У тебя уже идёт скачивание.", show_alert=True)
        return
    data = await state.get_data()
    tracks = data.get("sc_tracks", [])
    start_idx = data.get("sc_resume_idx", 0)
    await _try_start_or_queue(
        call, state, user_id, call.from_user.username, tracks, start_idx,
        f"▶️ Начинаю с трека {start_idx + 1}/{len(tracks)}…",
    )


@router.callback_query(SCBatchFlow.sc_resume_confirm, F.data == "sc_resume:retry")
async def on_sc_resume_retry(call: CallbackQuery, state: FSMContext) -> None:
    await call.message.edit_text(
        "⏩ Введи название трека, с которого хочешь продолжить:",
        reply_markup=_BATCH_OPTIONS_BACK,
    )
    await state.set_state(SCBatchFlow.sc_resume_input)


# ── SC: Stop button ───────────────────────────────────────────────────────────

@router.callback_query(F.data == "sc:stop")
async def on_sc_stop(call: CallbackQuery) -> None:
    user_id = call.from_user.id
    event = _cancel_events.get(user_id)
    if event and not event.is_set() and _batch_progress_ids.get(user_id) == call.message.message_id:
        event.set()
        await call.answer("⛔ Останавливаю после текущего трека…")
    else:
        await call.answer("Нет активного скачивания.", show_alert=True)


@router.callback_query(SCBatchFlow.sc_queued, F.data == "sc:cancel_queue")
async def on_cancel_queue(call: CallbackQuery, state: FSMContext) -> None:
    user_id = call.from_user.id
    _batch_queue[:] = [item for item in _batch_queue if item.user_id != user_id]
    await state.update_data(in_batch_queue=False)
    await call.message.edit_text(_START_TEXT, parse_mode="HTML", reply_markup=start_keyboard())
    await state.set_state(None)


@router.callback_query(F.data.in_({"sc:retry_failed", "sc:retry_batch"}))
async def on_sc_retry_failed(call: CallbackQuery, state: FSMContext) -> None:
    user_id = call.from_user.id
    if has_active_batch(user_id):
        await call.answer("⚠️ У тебя уже идёт скачивание.", show_alert=True)
        return
    if call.data == "sc:retry_batch":
        data = await load_message_context(state, "batch-retry", call.message.message_id)
        retry_tracks = data.get("tracks", [])
    else:
        data = await state.get_data()
        retry_tracks = data.get("sc_retry_tracks", [])
    if not retry_tracks:
        await call.answer("Нет треков для повтора.", show_alert=True)
        return
    await state.update_data(sc_tracks=retry_tracks, sc_retry_tracks=[], zip_mode=data.get("zip_mode", False))
    await _try_start_or_queue(
        call, state, user_id, call.from_user.username, retry_tracks, 0,
        f"🔄 Повторяю скачивание <b>{len(retry_tracks)}</b> не найденных треков.",
    )


# ── Track selection ───────────────────────────────────────────────────────────

def _tsel_key(t: dict) -> str:
    return f"{t.get('artist', '')}||{t.get('title', '')}"


def _search_in_playlist(query: str, tracks: list[dict]) -> list[dict]:
    q = query.lower().strip()
    scored = []
    for t in tracks:
        artist = (t.get("artist") or "").lower()
        title = (t.get("title") or "").lower()
        score = max(
            fuzz.partial_ratio(q, artist),
            fuzz.partial_ratio(q, title),
            fuzz.token_set_ratio(q, f"{artist} {title}"),
        )
        if score >= 70:
            scored.append((score, t))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [t for _, t in scored[:2]]


def _tsel_panel_text(sel_count: int, total: int) -> str:
    return (
        f"🎯 <b>Выбор треков для скачивания</b>\n\n"
        f"Всего в плейлисте: {total}\n"
        f"Выбрано: <b>{sel_count}</b>\n\n"
        f"Введи название трека или исполнителя для поиска."
    )


def _tsel_results_text(query: str, results: list[dict], selected_keys: set) -> str:
    lines = [f"🔍 <b>«{query}»</b> — найдено {len(results)}:\n"]
    for t in results:
        mark = "✅" if _tsel_key(t) in selected_keys else "•"
        lines.append(f"{mark} {t.get('artist', '?')} — {t.get('title', '?')}")
    return "\n".join(lines)


def _tsel_sel_text(selected: list[dict], page: int, page_size: int = 8) -> str:
    total = len(selected)
    start = page * page_size
    lines = [f"📋 <b>Выбранные треки</b> ({total}):\n"]
    for i, t in enumerate(selected[start:start + page_size], start=start + 1):
        lines.append(f"{i}. {t.get('artist', '?')} — {t.get('title', '?')}")
    pages = (total + page_size - 1) // page_size
    if pages > 1:
        lines.append(f"\n<i>Страница {page + 1} из {pages}</i>")
    return "\n".join(lines)


@router.callback_query(SCBatchFlow.sc_resume_choice, F.data == "sc_resume:track_select")
async def on_track_select_start(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    tracks = data.get("sc_tracks", [])
    if not tracks:
        await call.answer("Нет треков для выбора.", show_alert=True)
        return
    await state.update_data(
        tsel_selected=[], tsel_results=[], tsel_query="",
        tsel_artist_all=None, tsel_msg_id=call.message.message_id,
    )
    await call.message.edit_text(
        _tsel_panel_text(0, len(tracks)),
        parse_mode="HTML",
        reply_markup=tsel_panel_keyboard(0),
    )
    await state.set_state(SCBatchFlow.track_selection)


@router.callback_query(SCBatchFlow.sc_resume_choice, F.data == "sc_resume:filter_artist")
async def on_sc_resume_filter_artist(call: CallbackQuery, state: FSMContext) -> None:
    await call.message.edit_text("🔍 Введи имя исполнителя для фильтрации:", reply_markup=_BATCH_OPTIONS_BACK)
    await state.set_state(SCBatchFlow.filter_input)


@router.callback_query(SCBatchFlow.filter_input, F.data == "sc_resume:filter_back")
@router.callback_query(SCBatchFlow.sc_resume_input, F.data == "sc_resume:filter_back")
async def on_sc_filter_back(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    tracks = data.get("sc_tracks", [])
    filter_artists = data.get("sc_filter_artists") or None
    await call.message.edit_text(
        f"📥 Готов скачать <b>{len(tracks)}</b> треков.\n\nС какого трека начать?",
        parse_mode="HTML",
        reply_markup=sc_resume_keyboard(filter_artists=filter_artists, zip_mode=data.get("zip_mode", False)),
    )
    await state.set_state(SCBatchFlow.sc_resume_choice)


@router.message(SCBatchFlow.filter_input)
async def on_sc_filter_input(message: Message, state: FSMContext) -> None:
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    if not message.text:
        return
    query = message.text.strip()
    data = await state.get_data()

    # Save original tracks on first filter application
    original_tracks = data.get("sc_original_tracks") or data.get("sc_tracks", [])

    matched = _filter_by_artist(original_tracks, query)
    if not matched:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="← Назад", callback_data="sc_resume:filter_back")]
        ])
        msg = await message.answer(
            f"😔 Исполнитель <b>{query}</b> не найден в плейлисте.\n\nПопробуй другое имя.",
            parse_mode="HTML", reply_markup=kb,
        )
        set_active_msg(message.from_user.id, msg.message_id)
        return

    artists = list(data.get("sc_filter_artists") or [])
    if query not in artists:
        artists.append(query)

    # Recompute sc_tracks as union of all filtered artists
    matched_keys: set[tuple] = set()
    for a in artists:
        for t in _filter_by_artist(original_tracks, a):
            matched_keys.add((t.get("artist", ""), t.get("title", "")))
    union_tracks = [t for t in original_tracks if (t.get("artist", ""), t.get("title", "")) in matched_keys]

    await state.update_data(sc_tracks=union_tracks, sc_filter_artists=artists, sc_original_tracks=original_tracks)
    msg = await message.answer(
        f"✅ Найдено <b>{len(matched)}</b> треков исполнителя <b>{query}</b>. "
        f"Всего в фильтре: <b>{len(union_tracks)}</b>.\n\nС какого трека начать?",
        parse_mode="HTML",
        reply_markup=sc_resume_keyboard(filter_artists=artists, zip_mode=data.get("zip_mode", False)),
    )
    set_active_msg(message.from_user.id, msg.message_id)
    await state.set_state(SCBatchFlow.sc_resume_choice)


@router.callback_query(SCBatchFlow.sc_resume_choice, F.data.startswith("sc_resume:rm_artist:"))
async def on_sc_rm_artist(call: CallbackQuery, state: FSMContext) -> None:
    try:
        idx = int(call.data.split(":")[-1])
    except (ValueError, IndexError):
        await call.answer()
        return

    data = await state.get_data()
    artists = list(data.get("sc_filter_artists") or [])
    original_tracks = data.get("sc_original_tracks") or data.get("sc_tracks", [])

    if 0 <= idx < len(artists):
        artists.pop(idx)

    if artists:
        matched_keys: set[tuple] = set()
        for a in artists:
            for t in _filter_by_artist(original_tracks, a):
                matched_keys.add((t.get("artist", ""), t.get("title", "")))
        union_tracks = [t for t in original_tracks if (t.get("artist", ""), t.get("title", "")) in matched_keys]
    else:
        union_tracks = list(original_tracks)

    await state.update_data(sc_tracks=union_tracks, sc_filter_artists=artists)
    await call.message.edit_text(
        f"📥 Готов скачать <b>{len(union_tracks)}</b> треков.\n\nС какого трека начать?",
        parse_mode="HTML",
        reply_markup=sc_resume_keyboard(filter_artists=artists or None, zip_mode=data.get("zip_mode", False)),
    )


@router.callback_query(SCBatchFlow.sc_resume_choice, F.data == "sc_resume:toggle_zip")
async def on_sc_toggle_zip(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    zip_mode = not data.get("zip_mode", False)
    await state.update_data(zip_mode=zip_mode)
    filter_artists = data.get("sc_filter_artists") or None
    await call.message.edit_reply_markup(
        reply_markup=sc_resume_keyboard(filter_artists=filter_artists, zip_mode=zip_mode)
    )
    await call.answer()


@router.message(SCBatchFlow.track_selection)
async def on_tsel_search(message: Message, state: FSMContext) -> None:
    try:
        await message.delete()
    except Exception:
        pass
    if not message.text:
        return

    query = message.text.strip()
    data = await state.get_data()
    all_tracks = data.get("sc_tracks", [])
    selected = data.get("tsel_selected", [])
    selected_keys = {_tsel_key(t) for t in selected}
    results = _search_in_playlist(query, all_tracks)

    artist_all = None
    if results:
        counts = Counter(t.get("artist", "") for t in results)
        top_artist, top_count = counts.most_common(1)[0]
        if top_count >= 2:
            full_count = sum(
                1 for t in all_tracks
                if (t.get("artist") or "").lower() == top_artist.lower()
            )
            artist_all = [top_artist, full_count]

    await state.update_data(tsel_results=results, tsel_query=query, tsel_artist_all=artist_all)

    if not results:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        text = f"🔍 По запросу <b>«{query}»</b> ничего не найдено.\n\nПопробуй другой запрос."
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="← К поиску", callback_data="tsel:back_panel")]
        ])
    else:
        text = _tsel_results_text(query, results, selected_keys)
        kb = tsel_results_keyboard(results, selected_keys, artist_all, len(selected))

    msg_id = data.get("tsel_msg_id")
    if msg_id:
        try:
            await message.bot.edit_message_text(
                text, chat_id=message.chat.id, message_id=msg_id,
                parse_mode="HTML", reply_markup=kb,
            )
            return
        except Exception:
            pass
    new_msg = await message.answer(text, parse_mode="HTML", reply_markup=kb)
    set_active_msg(message.from_user.id, new_msg.message_id)
    await state.update_data(tsel_msg_id=new_msg.message_id)


@router.callback_query(SCBatchFlow.track_selection, F.data.startswith("tsel:add:"))
async def on_tsel_add(call: CallbackQuery, state: FSMContext) -> None:
    idx = int(call.data.split(":")[-1])
    data = await state.get_data()
    results = data.get("tsel_results", [])
    selected = list(data.get("tsel_selected", []))
    if idx >= len(results):
        await call.answer()
        return
    track = results[idx]
    key = _tsel_key(track)
    selected_keys = {_tsel_key(t) for t in selected}
    if key not in selected_keys:
        selected.append(track)
        await state.update_data(tsel_selected=selected)
        selected_keys.add(key)
        await call.answer("✅ Добавлено")
    else:
        await call.answer("Уже в списке")
    query = data.get("tsel_query", "")
    artist_all = data.get("tsel_artist_all")
    try:
        await call.message.edit_text(
            _tsel_results_text(query, results, selected_keys),
            parse_mode="HTML",
            reply_markup=tsel_results_keyboard(results, selected_keys, artist_all, len(selected)),
        )
    except Exception:
        pass


@router.callback_query(SCBatchFlow.track_selection, F.data.startswith("tsel:rem:"))
async def on_tsel_rem(call: CallbackQuery, state: FSMContext) -> None:
    idx = int(call.data.split(":")[-1])
    data = await state.get_data()
    results = data.get("tsel_results", [])
    selected = list(data.get("tsel_selected", []))
    if idx >= len(results):
        await call.answer()
        return
    key = _tsel_key(results[idx])
    selected = [t for t in selected if _tsel_key(t) != key]
    await state.update_data(tsel_selected=selected)
    selected_keys = {_tsel_key(t) for t in selected}
    await call.answer("❌ Удалено")
    query = data.get("tsel_query", "")
    artist_all = data.get("tsel_artist_all")
    try:
        await call.message.edit_text(
            _tsel_results_text(query, results, selected_keys),
            parse_mode="HTML",
            reply_markup=tsel_results_keyboard(results, selected_keys, artist_all, len(selected)),
        )
    except Exception:
        pass


@router.callback_query(SCBatchFlow.track_selection, F.data == "tsel:add_all")
async def on_tsel_add_all(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    all_tracks = data.get("sc_tracks", [])
    selected = list(data.get("tsel_selected", []))
    artist_all = data.get("tsel_artist_all")
    if not artist_all:
        await call.answer("Нет данных об артисте.", show_alert=True)
        return
    artist_name = artist_all[0]
    selected_keys = {_tsel_key(t) for t in selected}
    added = 0
    for t in all_tracks:
        if (t.get("artist") or "").lower() == artist_name.lower():
            if _tsel_key(t) not in selected_keys:
                selected.append(t)
                selected_keys.add(_tsel_key(t))
                added += 1
    await state.update_data(tsel_selected=selected)
    await call.answer(f"✅ Добавлено {added} треков")
    total = len(all_tracks)
    try:
        await call.message.edit_text(
            _tsel_panel_text(len(selected), total),
            parse_mode="HTML",
            reply_markup=tsel_panel_keyboard(len(selected)),
        )
    except Exception:
        pass


@router.callback_query(SCBatchFlow.track_selection, F.data.startswith("tsel:show_sel:"))
async def on_tsel_show_sel(call: CallbackQuery, state: FSMContext) -> None:
    page = int(call.data.split(":")[-1])
    data = await state.get_data()
    selected = data.get("tsel_selected", [])
    if not selected:
        await call.answer("Список пуст.", show_alert=True)
        return
    try:
        await call.message.edit_text(
            _tsel_sel_text(selected, page),
            parse_mode="HTML",
            reply_markup=tsel_selected_keyboard(selected, page),
        )
    except Exception:
        pass


@router.callback_query(SCBatchFlow.track_selection, F.data.startswith("tsel:rem_sel:"))
async def on_tsel_rem_sel(call: CallbackQuery, state: FSMContext) -> None:
    idx = int(call.data.split(":")[-1])
    data = await state.get_data()
    selected = list(data.get("tsel_selected", []))
    if idx >= len(selected):
        await call.answer()
        return
    removed = selected.pop(idx)
    await state.update_data(tsel_selected=selected)
    await call.answer(f"❌ {removed.get('title', '?')}")
    total = len(data.get("sc_tracks", []))
    if not selected:
        try:
            await call.message.edit_text(
                _tsel_panel_text(0, total),
                parse_mode="HTML",
                reply_markup=tsel_panel_keyboard(0),
            )
        except Exception:
            pass
        return
    page_size = 8
    page = idx // page_size
    if page * page_size >= len(selected):
        page = max(0, page - 1)
    try:
        await call.message.edit_text(
            _tsel_sel_text(selected, page),
            parse_mode="HTML",
            reply_markup=tsel_selected_keyboard(selected, page),
        )
    except Exception:
        pass


@router.callback_query(SCBatchFlow.track_selection, F.data.startswith("tsel:sel_page:"))
async def on_tsel_sel_page(call: CallbackQuery, state: FSMContext) -> None:
    page = int(call.data.split(":")[-1])
    data = await state.get_data()
    selected = data.get("tsel_selected", [])
    try:
        await call.message.edit_text(
            _tsel_sel_text(selected, page),
            parse_mode="HTML",
            reply_markup=tsel_selected_keyboard(selected, page),
        )
    except Exception:
        pass


@router.callback_query(SCBatchFlow.track_selection, F.data == "tsel:back_panel")
async def on_tsel_back_panel(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    selected = data.get("tsel_selected", [])
    total = len(data.get("sc_tracks", []))
    try:
        await call.message.edit_text(
            _tsel_panel_text(len(selected), total),
            parse_mode="HTML",
            reply_markup=tsel_panel_keyboard(len(selected)),
        )
    except Exception:
        pass


@router.callback_query(SCBatchFlow.track_selection, F.data == "tsel:confirm")
async def on_tsel_confirm(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    selected = data.get("tsel_selected", [])
    if not selected:
        await call.answer("Выбери хотя бы один трек.", show_alert=True)
        return
    user_id = call.from_user.id
    if user_id in _cancel_events:
        await call.answer("⚠️ У тебя уже идёт скачивание.", show_alert=True)
        return
    await state.update_data(sc_tracks=selected)
    await _try_start_or_queue(
        call, state, user_id, call.from_user.username, selected, 0,
        f"▶️ Начинаю скачивание <b>{len(selected)}</b> выбранных треков…",
    )


@router.callback_query(SCBatchFlow.track_selection, F.data == "tsel:cancel")
async def on_tsel_cancel(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    tracks = data.get("sc_tracks", [])
    filter_artists = data.get("sc_filter_artists") or None
    await call.message.edit_text(
        f"📥 Готов скачать <b>{len(tracks)}</b> треков.\n\nС какого трека начать?",
        parse_mode="HTML",
        reply_markup=sc_resume_keyboard(filter_artists=filter_artists, zip_mode=data.get("zip_mode", False)),
    )
    await state.set_state(SCBatchFlow.sc_resume_choice)


_SAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_ALLOWED_AUDIO_EXTS = frozenset({".mp3", ".m4a", ".ogg", ".oga", ".opus", ".flac", ".wav", ".aac"})


def _safe_audio_filename(artist: str, title: str, path: str) -> str:
    """Build a sanitized audio filename preserving the real container extension."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in _ALLOWED_AUDIO_EXTS:
        ext = ".mp3"
    base = f"{artist} - {title}" if (artist and title) else (title or artist or "track")
    clean = _SAFE_FILENAME_RE.sub("-", base).strip(" .") or "track"
    return f"{clean[:180]}{ext}"


# ── SC delivery helpers ───────────────────────────────────────────────────────

async def remember_delivered_track(
    state: FSMContext, message: Message, context: dict, source_url: str, file_id: str,
) -> None:
    try:
        await save_message_context(
            state, "song", message.message_id,
            {**context, "source_url": source_url, "cache_file_id": file_id},
            ttl=30 * 24 * 60 * 60,
        )
    except Exception:
        log.warning("Could not save context for audio %s", message.message_id, exc_info=True)


async def _sc_download_and_send(
    msg: Message,
    state: FSMContext,
    result: SCResult,
    user_id: int,
    return_to_menu: bool = True,
    username: str | None = None,
    source: str = "sc",
    canonical_artist: str = "",
    canonical_title: str = "",
    canonical_cover_url: str = "",
    search_context: dict | None = None,
    expected_duration: int | None = None,
    skip_cache: bool = False,
    require_source_url: bool = False,
) -> None:
    disp_artist = (canonical_artist or result.artist or "").strip()
    disp_title = (canonical_title or result.title or "").strip()
    event_action = "url_track" if require_source_url or (search_context and search_context.get("artist")) else f"{source}_search"
    cache_key = _make_cache_key(disp_artist, disp_title) if (disp_artist or disp_title) else None
    entry = await get_cached_entry(cache_key) if cache_key and not skip_cache else None
    if not entry and not skip_cache and (canonical_artist or canonical_title) and (result.artist or result.title):
        raw_key = _make_cache_key(result.artist, result.title)
        if raw_key and raw_key != cache_key:
            entry = await get_cached_entry(raw_key)
    if entry and require_source_url and entry.get("source_url") != result.url:
        entry = None

    if entry and is_duration_compatible(expected_duration, entry.get("duration"), provider=entry.get("provider", "")):
        cached_file_id = entry["file_id"]
        cached_key = entry["cache_key"]
        try:
            sent_msg = await msg.answer_audio(
                audio=cached_file_id,
                title=disp_title,
                performer=disp_artist,
                reply_markup=track_feedback_keyboard(cached_key),
            )
            await remember_delivered_track(
                state, sent_msg, search_context or {}, entry.get("source_url", ""), cached_file_id,
            )
            asyncio.create_task(log_track_sent(
                user_id, cached_file_id, disp_artist, disp_title, source,
                (sent_msg.audio.duration if sent_msg and sent_msg.audio else None) or result.duration,
                sent_msg.audio.thumbnail.file_id if sent_msg and sent_msg.audio and sent_msg.audio.thumbnail else None,
                message_id=sent_msg.message_id if sent_msg else None,
            ))
            await log_event(user_id, username, event_action, "success",
                      track_count=1, detail=f"{disp_artist} — {disp_title}")
            try:
                await msg.delete()
            except Exception:
                pass
            if return_to_menu and await state.get_state() is not None:
                done_msg = await msg.answer("✅ Готово! Скачать ещё?", reply_markup=sc_after_download_keyboard())
                set_active_msg(msg.chat.id, done_msg.message_id)
                await state.set_state(SCSearchFlow.sc_menu)
            return
        except Exception as e:
            log.warning("SC send_audio (cache) failed user=%s, falling back to download: %s", user_id, e)
            await delete_cached_file_id(cached_key)

    skip_dl_cover = bool(canonical_cover_url)
    try:
        if source == "direct":
            path, meta = await sc_downloader.download(result.url, user_id, skip_cover=skip_dl_cover)
        elif source == "sc":
            path, meta = await download_with_proxy_rotation(result.url, user_id, msg.bot, skip_cover=skip_dl_cover)
        else:
            try:
                path, meta = await download_yt_with_proxy_rotation(result.url, user_id, msg.bot, skip_cover=skip_dl_cover)
            finally:
                reset_yt_proxy()
    except sc_downloader.SCBanError as e:
        log.warning("%s download blocked user=%s url=%s: %s", source, user_id, result.url, e)
        await log_event(user_id, username, event_action, "error", detail="ban_all_proxies")
        if source in ("yt", "ytm"):
            await msg.edit_text(
                "❌ YouTube заблокировал скачивание аудио с этого видео.",
                reply_markup=sc_cancel_keyboard(),
            )
            return
        if not return_to_menu:
            await msg.edit_text("😔 SoundCloud недоступен.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[]))
            return
        fallback_query = f"{result.artist} — {result.title}" if (result.artist and result.title) else (result.title or result.artist or "")
        await state.update_data(sc_yt_fallback_query=fallback_query)
        await msg.edit_text(
            f"😔 SoundCloud недоступен.\n\nПопробовать найти <b>{fallback_query}</b> на YouTube?",
            parse_mode="HTML",
            reply_markup=yt_fallback_keyboard(),
        )
        return
    except Exception as e:
        log.warning("%s download failed user=%s url=%s: %s", source, user_id, result.url, e)
        await log_event(user_id, username, event_action, "error", detail="download_failed")
        if source == "sc":
            track_label = f"{result.artist} — {result.title}" if (result.artist or result.title) else result.url
            asyncio.create_task(notify_admin_sc_error(
                msg.bot, user_id, username,
                f"Одиночное скачивание не удалось: {track_label}",
            ))
        error_text = (
            "❌ Не удалось скачать аудио с YouTube."
            if source in ("yt", "ytm")
            else "❌ Не удалось скачать трек. Возможно, трек доступен только по подписке Go+."
        )
        await msg.edit_text(error_text, reply_markup=sc_cancel_keyboard())
        return

    cover_path = meta.pop("cover_path", "") or None
    if canonical_artist or canonical_title or canonical_cover_url:
        cover_path = (
            await sc_downloader.apply_canonical_metadata(
                path,
                disp_artist,
                disp_title,
                cover_url=canonical_cover_url,
                existing_cover_path=cover_path or "",
            )
        ) or None

    try:
        await msg.edit_text(
            f"⏳ Выгружаю трек: <b>{escape(disp_artist)} — {escape(disp_title)}</b>…",
            parse_mode="HTML",
        )
    except Exception:
        pass

    try:
        actual_dur = meta.get("duration") or result.duration or None
        if expected_duration and not is_duration_compatible(expected_duration, actual_dur, provider=source):
            await msg.edit_text("😔 Ничего не найдено.", reply_markup=EMPTY_KB)
            return

        async def _upload_s3_safe() -> str | None:
            try:
                return await _s3.upload_if_needed(path)
            except Exception as _s3_err:
                log.warning("S3 upload failed path=%r: %s", path, _s3_err)
                return None

        send_coro = msg.answer_audio(
            audio=FSInputFile(path, filename=_safe_audio_filename(disp_artist, disp_title, path)),
            title=canonical_title or meta.get("title") or result.title,
            performer=canonical_artist or meta.get("artist") or result.artist,
            duration=actual_dur,
            thumbnail=FSInputFile(cover_path) if cover_path else None,
            reply_markup=track_feedback_keyboard(cache_key) if cache_key else None,
        )
        # Run Telegram send and MinIO upload concurrently (both only read `path`).
        send_res, _s3_key = await asyncio.gather(send_coro, _upload_s3_safe(), return_exceptions=True)
        if isinstance(_s3_key, BaseException):
            log.warning("S3 upload task error path=%r: %s", path, _s3_key)
            _s3_key = None
        if isinstance(send_res, BaseException):
            raise send_res
        sent_msg = send_res

        if sent_msg and sent_msg.audio and cache_key and is_duration_compatible(expected_duration, actual_dur, provider=source):
            await save_cached_file_id(
                cache_key,
                sent_msg.audio.file_id,
                "manual",
                artist=disp_artist,
                title=disp_title,
                duration=actual_dur,
                provider=source,
                source_url=result.url,
            )
        if sent_msg and sent_msg.audio and cache_key:
            await remember_delivered_track(
                state, sent_msg, search_context or {}, result.url, sent_msg.audio.file_id,
            )
        if sent_msg and sent_msg.audio:
            asyncio.create_task(log_track_sent(
                user_id, sent_msg.audio.file_id, disp_artist, disp_title, source,
                meta.get("duration") or result.duration,
                sent_msg.audio.thumbnail.file_id if sent_msg.audio.thumbnail else None,
                message_id=sent_msg.message_id,
                object_key=_s3_key,
            ))
        await log_event(user_id, username, event_action, "success",
                  track_count=1, detail=f"{disp_artist} — {disp_title}")
        try:
            await msg.delete()
        except Exception:
            pass
    except Exception as e:
        log.exception("SC send_audio failed user=%s: %s", user_id, e)
        await log_event(user_id, username, event_action, "error", detail="send_failed")
        await msg.edit_text("❌ Не удалось отправить файл.", reply_markup=sc_cancel_keyboard())
        return
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
        if cover_path:
            try:
                os.remove(cover_path)
            except OSError:
                pass

    if return_to_menu and await state.get_state() is not None:
        done_msg = await msg.answer("✅ Готово! Скачать ещё?", reply_markup=sc_after_download_keyboard())
        set_active_msg(msg.chat.id, done_msg.message_id)
        await state.set_state(SCSearchFlow.sc_menu)


async def _send_as_zip(
    msg: Message,
    tracks: list[tuple[str, str, str]],
) -> None:
    """Build a ZIP archive from downloaded track paths and send it as a document.

    tracks: list of (artist, title, local_path). Paths must exist when called.
    Files are NOT removed here; caller is responsible for cleanup.
    """
    try:
        await msg.edit_text(
            f"📦 Создаю архив ({len(tracks)} треков)…",
            reply_markup=EMPTY_KB,
        )
    except Exception:
        pass

    import tempfile, os as _os
    tmp_zip = tempfile.mktemp(suffix=".zip")
    try:
        def _build_zip():
            with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_STORED) as zf:
                seen_names: set[str] = set()
                for artist, title, file_path in tracks:
                    safe_name = _safe_audio_filename(artist, title, file_path)
                    if safe_name in seen_names:
                        stem, ext = os.path.splitext(safe_name)
                        n = 2
                        while f"{stem} ({n}){ext}" in seen_names:
                            n += 1
                        safe_name = f"{stem} ({n}){ext}"
                    seen_names.add(safe_name)
                    zf.write(file_path, safe_name)
        await asyncio.to_thread(_build_zip)

        await msg.answer_document(
            document=FSInputFile(tmp_zip, filename="playlist.zip"),
            caption=f"📦 playlist.zip — {len(tracks)} треков",
        )
    finally:
        if _os.path.exists(tmp_zip):
            _os.remove(tmp_zip)


async def _run_batch_download(
    progress_msg: Message,
    state: FSMContext,
    user_id: int,
    username: str | None,
    tracks: list[dict],
    start_idx: int,
) -> None:
    await _batch_semaphore.acquire()
    cancel_event = asyncio.Event()
    _cancel_events[user_id] = cancel_event
    _batch_progress_ids[user_id] = progress_msg.message_id

    _state_data = await state.get_data()
    zip_mode: bool = _state_data.get("zip_mode", False)
    zip_collected: list[tuple[str, str, str]] = []  # (artist, title, path) for ZIP mode

    total = len(tracks)
    not_found: list[str] = []
    failed_tracks: list[dict] = []
    downloaded_count = 0
    cache_hits_count = 0  # tracks served from file_id cache without re-downloading
    sc_error_count = 0   # SC-specific download failures
    yt_error_count = 0   # YT direct download failures
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    await update_batch_live(user_id, username, {
        "started_at": started_at,
        "total": total,
        "current_idx": start_idx,
        "current_track": "—",
        "downloaded": 0,
        "failed": [],
        "status": "running",
    })

    # Per-batch semaphore: limits concurrent real downloads within this session.
    # Sliding prefetch window caps both concurrent DB cache lookups and /tmp usage
    # while keeping the pipeline full in playlist order.
    dl_sem = asyncio.Semaphore(_BATCH_INNER_CONCURRENCY)
    track_slice = tracks[start_idx:]
    prefetch_window: deque[tuple[dict, asyncio.Task]] = deque()
    next_to_spawn = 0

    def _fill_prefetch_window() -> None:
        nonlocal next_to_spawn
        while next_to_spawn < len(track_slice) and len(prefetch_window) < _BATCH_PREFETCH:
            t = track_slice[next_to_spawn]
            prefetch_window.append((
                t,
                asyncio.create_task(_fetch_track(t, user_id, progress_msg.bot, dl_sem=dl_sem, skip_cache=zip_mode)),
            ))
            next_to_spawn += 1

    _fill_prefetch_window()

    try:
        for task_idx in range(len(track_slice)):
            i = start_idx + task_idx + 1  # 1-based position in full track list

            if cancel_event.is_set():
                break

            track, task = prefetch_window.popleft()

            artist = (track.get("artist") or "").strip()
            title  = (track.get("title")  or "").strip()

            await update_batch_live(user_id, username, {
                "started_at": started_at,
                "total": total,
                "current_idx": i,
                "current_track": f"{artist} — {title}",
                "downloaded": downloaded_count,
                "failed": not_found,
                "status": "running",
            })

            # In ZIP mode show "downloading N/total" BEFORE awaiting —
            # otherwise the message stays frozen until the track finishes.
            if zip_mode:
                try:
                    await progress_msg.edit_text(
                        f"📦 {_progress_bar(i - 1, total)} — ⬇️ {i}/{total}: {artist} — {title}…",
                        reply_markup=sc_stop_keyboard(),
                    )
                except Exception:
                    pass

            # Await the result of this track's fetch task (5 min hard cap per track)
            try:
                r: _TrackFetchResult = await asyncio.wait_for(task, timeout=300)
            except asyncio.TimeoutError:
                log.warning("SC batch _fetch_track TIMEOUT '%s — %s'", artist, title)
                not_found.append(f"{artist} — {title}")
                failed_tracks.append(track)
                _fill_prefetch_window()
                continue
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.warning("SC batch _fetch_track exception '%s — %s': %s", artist, title, e)
                not_found.append(f"{artist} — {title}")
                failed_tracks.append(track)
                _fill_prefetch_window()
                continue
            _fill_prefetch_window()

            sc_error_count += r.sc_errors
            yt_error_count += r.yt_errors

            if r.not_found:
                not_found.append(f"{r.artist} — {r.title}")
                failed_tracks.append(track)
                continue

            # ── Send / collect phase ────────────────────────────────────────────

            if zip_mode:
                # ZIP mode: accumulate path; send one archive after all tracks are fetched
                if r.path:
                    zip_collected.append((r.artist, r.title, r.path))
                downloaded_count += 1
                try:
                    await progress_msg.edit_text(
                        f"📦 {_progress_bar(i, total)} — {r.artist} — {r.title}",
                        reply_markup=sc_stop_keyboard(),
                    )
                except Exception:
                    pass
                if r.cover_path:
                    try:
                        os.remove(r.cover_path)
                    except OSError:
                        pass
            else:
                if r.cached_file_id:
                    try:
                        sent_msg = await progress_msg.answer_audio(
                            audio=r.cached_file_id,
                            title=r.title,
                            performer=r.artist,
                            reply_markup=track_feedback_keyboard(r.cache_key) if r.cache_key else None,
                        )
                        if r.cache_key:
                            await remember_delivered_track(
                                state, sent_msg, {"artist": artist, "title": title, "duration": track.get("duration")},
                                r.source_url, r.cached_file_id,
                            )
                        asyncio.create_task(log_track_sent(
                            user_id, r.cached_file_id, r.artist, r.title, "sc",
                            sent_msg.audio.duration if sent_msg and sent_msg.audio else r.duration,
                            sent_msg.audio.thumbnail.file_id if sent_msg and sent_msg.audio and sent_msg.audio.thumbnail else None,
                            message_id=sent_msg.message_id if sent_msg else None,
                        ))
                        downloaded_count += 1
                        cache_hits_count += 1
                        try:
                            await progress_msg.edit_text(
                                f"⚡ {_progress_bar(i, total)} — {r.artist} — {r.title}",
                                reply_markup=sc_stop_keyboard(),
                            )
                        except Exception:
                            pass
                        continue
                    except Exception as e:
                        log.warning("SC batch send_audio (cache) failed '%s': %s", r.cache_key, e)
                        if r.cache_key:
                            await delete_cached_file_id(r.cache_key)
                        # Stale file_id — re-download synchronously (rare)
                        try:
                            r = await _fetch_track(
                                track, user_id, progress_msg.bot,
                                dl_sem=asyncio.Semaphore(1),
                            )
                            if r.not_found or not r.path:
                                not_found.append(f"{artist} — {title}")
                                failed_tracks.append(track)
                                continue
                        except Exception:
                            not_found.append(f"{artist} — {title}")
                            failed_tracks.append(track)
                            continue

                # r.path is set — send downloaded file
                # Upload to MinIO before file is deleted in finally
                _s3_key_batch: str | None = None
                if r.path:
                    try:
                        _s3_key_batch = await _s3.upload_if_needed(r.path)
                    except Exception as _s3_be:
                        log.warning("S3 batch upload failed: %s", _s3_be)
                sent = False
                try:
                    actual_dur = r.meta.get("duration") or r.duration or None
                    sent_msg = await progress_msg.answer_audio(
                        audio=FSInputFile(r.path, filename=_safe_audio_filename(r.artist, r.title, r.path)),
                        title=r.title or r.meta.get("title"),
                        performer=r.artist or r.meta.get("artist"),
                        duration=actual_dur,
                        thumbnail=FSInputFile(r.cover_path) if r.cover_path else None,
                        reply_markup=track_feedback_keyboard(r.cache_key) if r.cache_key else None,
                    )
                    sent = True
                    downloaded_count += 1
                    if sent_msg and sent_msg.audio and r.cache_key and is_duration_compatible(
                        r.track.get("duration"), actual_dur, provider=r.provider
                    ):
                        await save_cached_file_id(
                            r.cache_key,
                            sent_msg.audio.file_id,
                            "batch",
                            artist=r.artist,
                            title=r.title,
                            duration=actual_dur,
                            provider=r.provider,
                            source_url=r.source_url,
                        )
                    if sent_msg and sent_msg.audio:
                        if r.cache_key:
                            await remember_delivered_track(
                                state, sent_msg, {"artist": artist, "title": title, "duration": track.get("duration")},
                                r.source_url, sent_msg.audio.file_id,
                            )
                        asyncio.create_task(log_track_sent(
                            user_id, sent_msg.audio.file_id, r.artist, r.title, "sc",
                            r.meta.get("duration") or r.duration,
                            sent_msg.audio.thumbnail.file_id if sent_msg.audio.thumbnail else None,
                            message_id=sent_msg.message_id,
                            object_key=_s3_key_batch,
                        ))
                except Exception as e:
                    log.warning("SC batch send_audio failed '%s — %s': %s", r.artist, r.title, e)
                    not_found.append(f"{r.artist} — {r.title}")
                    failed_tracks.append(track)
                finally:
                    if r.path:
                        try:
                            os.remove(r.path)
                        except OSError:
                            pass
                    if r.cover_path:
                        try:
                            os.remove(r.cover_path)
                        except OSError:
                            pass

                if sent:
                    try:
                        await progress_msg.edit_text(
                            f"⏳ {_progress_bar(i, total)} — {r.artist} — {r.title}",
                            reply_markup=sc_stop_keyboard(),
                        )
                    except Exception:
                        pass

        # ── ZIP mode: build archive and send ─────────────────────────────────────
        if zip_mode and zip_collected:
            await _send_as_zip(progress_msg, zip_collected)

    finally:
        # Cancel any remaining prefetched tasks and remove any unsent temp files.
        remaining_tasks = [t for _, t in prefetch_window]
        for pt in remaining_tasks:
            if not pt.done():
                pt.cancel()
        if remaining_tasks:
            window_results = await asyncio.gather(*remaining_tasks, return_exceptions=True)
            for res in window_results:
                if isinstance(res, _TrackFetchResult):
                    for p in (res.path, res.cover_path):
                        if p:
                            try:
                                os.remove(p)
                            except OSError:
                                pass
        for _, _, _zp in zip_collected:
            try:
                os.remove(_zp)
            except OSError:
                pass
        _cancel_events.pop(user_id, None)
        _batch_progress_ids.pop(user_id, None)
        _batch_semaphore.release()

    # Kick off next queued download (if any) now that a slot is free
    asyncio.create_task(_process_queue())

    # Notify admin if SC repeatedly failed during this batch
    if sc_error_count >= 3:
        asyncio.create_task(notify_admin_sc_error(
            progress_msg.bot, user_id, username,
            f"Батч: {sc_error_count} из {total} треков не скачались с SC",
        ))

    # Notify admin if YT direct downloads repeatedly failed
    if yt_error_count >= 3 and settings.ADMIN_ID:
        asyncio.create_task(progress_msg.bot.send_message(
            settings.ADMIN_ID,
            f"⚠️ <b>YouTube: ошибки при батч-скачивании</b>\n\n"
            f"👤 {'@' + username if username else f'#{user_id}'}\n"
            f"❌ {yt_error_count} из {total} треков не скачались с YouTube.\n\n"
            f"Возможно: бан по IP, требование куки или недоступность видео.",
            parse_mode="HTML",
        ))

    batch_result = "stopped" if cancel_event.is_set() else "success"
    await log_event(user_id, username, "sc_batch", batch_result,
              track_count=downloaded_count, detail=f"not_found:{len(not_found)}")

    await update_batch_live(user_id, username, {
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total": total,
        "current_idx": total,
        "current_track": "—",
        "downloaded": downloaded_count,
        "failed": not_found,
        "status": "stopped" if cancel_event.is_set() else "done",
    })

    for track_name in not_found:
        await log_event(user_id, username, "sc_track_fail", "error", detail=track_name)

    summary = "⛔ Скачивание остановлено." if cancel_event.is_set() else ("📦 Архив отправлен!" if zip_mode else "✅ Плейлист скачан!")
    summary += f"\n\n📊 Скачано: {downloaded_count}/{total}"
    if cache_hits_count:
        summary += f"  ·  ⚡ {cache_hits_count} из кэша"
    if not_found:
        nf_list = "\n".join(not_found[:20])
        summary += f"\n❌ Не найдено нигде ({len(not_found)}):\n{nf_list}"
        if len(not_found) > 20:
            summary += f"\n...и ещё {len(not_found) - 20}"

    retry_rows = []
    retry_data = {"tracks": failed_tracks, "zip_mode": zip_mode}
    if failed_tracks:
        retry_rows = [[InlineKeyboardButton(
            text=f"🔄 Повторить не найденные ({len(failed_tracks)})", callback_data="sc:retry_batch",
        )]]
    retry_keyboard = InlineKeyboardMarkup(inline_keyboard=retry_rows)
    try:
        if retry_rows:
            await save_message_context(state, "batch-retry", progress_msg.message_id, retry_data)
        try:
            await progress_msg.edit_text(summary, reply_markup=retry_keyboard)
        except Exception:
            sent = await progress_msg.answer(summary)
            if retry_rows:
                await save_message_context(state, "batch-retry", sent.message_id, retry_data)
                await sent.edit_reply_markup(reply_markup=retry_keyboard)
    finally:
        if await state.get_state() == SCBatchFlow.sc_downloading.state:
            await state.set_state(None)


@router.callback_query(F.data.startswith("bt:"))
async def on_bad_track(call: CallbackQuery, state: FSMContext) -> None:
    """Discard the reported recording and offer candidates from both providers."""
    key_hash = call.data.split(":", 1)[1]
    audio = getattr(call.message, "audio", None)
    saved = await load_message_context(state, "song", call.message.message_id)
    file_id = saved.get("cache_file_id") or getattr(audio, "file_id", None)
    deleted = await delete_cached_by_hash(key_hash, file_id) if file_id else None
    try:
        await call.message.edit_reply_markup(reply_markup=EMPTY_KB)
    except Exception:
        pass

    deleted = deleted or {}
    artist = saved.get("artist") or deleted.get("artist") or getattr(audio, "performer", "") or ""
    title = saved.get("title") or deleted.get("title") or getattr(audio, "title", "") or ""
    query = saved.get("query") or f"{artist} {title}".strip()
    if not query:
        await call.answer("Этот трек уже удалён из кэша.", show_alert=True)
        return
    await call.answer()
    status_msg = await call.message.answer("⏳ Загружаю…")
    original_query = bool(saved.get("query"))
    context = (
        {"query": query, "duration": saved.get("duration")}
        if original_query else {"artist": artist, "title": title, "duration": saved.get("duration")}
    )
    ranked = await default_resolver.search_candidates(
        query, bot=call.bot,
        artist="" if original_query else artist, title="" if original_query else title,
        duration=saved.get("duration"), duration_is_hint=original_query,
        rejected_url=saved.get("source_url") or deleted.get("source_url") or "",
    )
    await show_chat_choices(
        status_msg, state, ranked, context,
        f"Другие варианты для «<b>{escape(query)}</b>»",
    )
