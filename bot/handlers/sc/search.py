"""Interactive track search, direct URL input, cache pick, chat search, and bad-track reporting."""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from bot.keyboards import (
    EMPTY_KB,
    cache_results_keyboard,
    sc_after_download_keyboard,
    sc_cancel_keyboard,
    sc_menu_keyboard,
    sc_results_keyboard,
    sc_resume_keyboard,
    service_keyboard,
    share_source_keyboard,
    track_feedback_keyboard,
    yt_fallback_keyboard,
)
from bot.message_context import load_message_context, save_message_context
from bot.states import AudioTagFlow, ExportFlow, SCBatchFlow, SCSearchFlow
from bot.tracker import set_active_msg
from core import sc_downloader
from core.metadata_resolver import enrich_query_metadata
from core.resolver import (
    default_resolver,
    is_confident_match,
    is_duration_compatible,
    pick_best_candidate,
    recording_text,
)
from core.sc_downloader import SCResult
from utils.db import (
    delete_cached_by_hash,
    delete_cached_file_id,
    get_cached_entry,
    get_cached_file_id,
    search_cache_fuzzy,
)
from utils.event_log import log_event

from ..common import (
    _SC_MENU_TEXT,
    _SC_URL_TEXT,
    _get_user_info,
    _make_cache_key,
    extract_yt_url_info_with_proxy_rotation,
    log_track_sent,
    search_with_proxy_rotation,
)
from .delivery import _sc_download_and_send, _sc_is_disabled_for, remember_delivered_track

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


@router.callback_query(SCSearchFlow.sc_menu, F.data == "sc:back")
async def on_sc_back(call: CallbackQuery, state: FSMContext) -> None:
    await call.message.edit_text(
        "👋 Привет! Что хочешь сделать?\n\n💡 Пришли ссылку на альбом или плейлист из ЯМ / Spotify — сразу предложу действия.",
        reply_markup=service_keyboard(),
    )
    await state.set_state(ExportFlow.choosing_service)


@router.callback_query(F.data == "batch_req_back:sc_menu")
async def on_batch_req_back_sc_menu(call: CallbackQuery, state: FSMContext) -> None:
    await call.message.edit_text(_SC_MENU_TEXT, parse_mode="HTML", reply_markup=sc_menu_keyboard())
    await state.set_state(SCSearchFlow.sc_menu)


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
            f"• <b>{h['artist']} — {h['title']}</b>" if (h.get("artist") or h.get("title"))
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
            f"• <b>{h['artist']} — {h['title']}</b>" if (h.get("artist") or h.get("title"))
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
        f"{hit['artist']} — {hit['title']}" if (hit.get("artist") or hit.get("title"))
        else hit.get("cache_key", "?")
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
        asyncio.create_task(log_track_sent(
            user_id, hit["file_id"], hit["artist"], hit["title"], "sc",
            sent_msg.audio.duration if sent_msg and sent_msg.audio else None,
            sent_msg.audio.thumbnail.file_id if sent_msg and sent_msg.audio and sent_msg.audio.thumbnail else None,
            message_id=sent_msg.message_id if sent_msg else None,
        ))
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
        sent = await status.answer_audio(
            audio=file_id, title=title, performer=artist,
            reply_markup=track_feedback_keyboard(key),
        )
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
        from ..fallback import fallback_message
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
