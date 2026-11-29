"""Smart URL router — intercepts YM/Spotify links in any state and offers actions."""
import re
import logging

from aiogram import Router, F
from aiogram.filters import Filter
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext

from bot.keyboards import service_keyboard, sc_menu_keyboard
from bot.states import (
    SCSearchFlow, SCBatchFlow,
    ExportFlow,
    YMShareFlow,
    SpotifyFlow,
    AudioTagFlow,
    VKSearchFlow,
)
from bot.tracker import set_active_msg
from .common import _get_user_info

router = Router()
log = logging.getLogger(__name__)

# ── URL patterns (specific before general) ────────────────────────────────────

_PATTERNS: list[tuple[re.Pattern, str]] = [
    # YM (specific before general)
    (re.compile(r'music\.yandex\.(ru|com)(?:/album/\d+)?/track/\d+'), "ym_track"),
    (re.compile(r'music\.yandex\.(ru|com)/users/[^/\s]+/playlists/\d+'), "ym_playlist"),
    (re.compile(r'music\.yandex\.(ru|com)/playlists/[^\s]+'), "ym_playlist"),
    (re.compile(r'music\.yandex\.(ru|com)/album/\d+'), "ym_album"),
    # Spotify
    (re.compile(r'open\.spotify\.com(?:/intl-[a-z-]+)?/track/[A-Za-z0-9]+'), "spotify_track"),
    (re.compile(r'open\.spotify\.com(?:/intl-[a-z-]+)?/playlist/[A-Za-z0-9]+'), "spotify_playlist"),
    (re.compile(r'open\.spotify\.com(?:/intl-[a-z-]+)?/album/[A-Za-z0-9]+'), "spotify_album"),
    # Apple Music (track before album)
    (re.compile(r'music\.apple\.com/(?:[a-z]{2}/)?album/[^?\s]+/[0-9]+\?[^\s]*i=\d+'), "apple_track"),
    (re.compile(r'music\.apple\.com/(?:[a-z]{2}/)?song/[^/\s]+/\d+'), "apple_track"),
    (re.compile(r'music\.apple\.com/(?:[a-z]{2}/)?album/[^/\s]+/\d+'), "apple_album"),
    # Deezer
    (re.compile(r'(?:https?://)?deezer\.page\.link/[^\s]+'), "deezer_short"),
    (re.compile(r'(?:www\.)?deezer\.com/(?:[a-z]{2}/)?track/\d+'), "deezer_track"),
    (re.compile(r'(?:www\.)?deezer\.com/(?:[a-z]{2}/)?album/\d+'), "deezer_album"),
    (re.compile(r'(?:www\.)?deezer\.com/(?:[a-z]{2}/)?playlist/\d+'), "deezer_playlist"),
    # YouTube (video / shorts / playlist links → direct download)
    (re.compile(r'(?:https?://)?(?:www\.)?youtube\.com/watch[^\s]+'), "yt_video"),
    (re.compile(r'(?:https?://)?(?:www\.)?youtube\.com/shorts/[^\s]+'), "yt_video"),
    (re.compile(r'(?:https?://)?(?:www\.|music\.)?youtube\.com/playlist[^\s]+'), "yt_playlist"),
    (re.compile(r'(?:https?://)?youtu\.be/[^\s]+'), "yt_video"),
    (re.compile(r'(?:https?://)?music\.youtube\.com/watch[^\s]+'), "yt_video"),
    # SoundCloud / Bandcamp / Audiomack (track or album/playlist → direct yt-dlp download)
    (re.compile(r'(?:https?://)?(?:www\.|on\.)?soundcloud\.com/[^\s]+'), "sc_url"),
    (re.compile(r'(?:https?://)?[a-z0-9-]+\.bandcamp\.com/(?:track|album)/[^\s]+'), "bandcamp_url"),
    (re.compile(r'(?:https?://)?(?:www\.)?audiomack\.com/[^/\s]+/(?:song|album)/[^\s]+'), "audiomack_url"),
]

_TYPE_LABELS = {
    "ym_track":        "🎵 Трек из Яндекс Музыки",
    "ym_album":        "🎵 Альбом в Яндекс Музыке",
    "ym_playlist":     "🎵 Плейлист в Яндекс Музыке",
    "spotify_track":   "🟢 Трек из Spotify",
    "spotify_album":   "🟢 Альбом в Spotify",
    "spotify_playlist":"🟢 Плейлист в Spotify",
    "apple_track":     "🍎 Трек из Apple Music",
    "apple_album":     "🍎 Альбом из Apple Music",
    "deezer_track":    "🟣 Трек из Deezer",
    "deezer_album":    "🟣 Альбом из Deezer",
    "deezer_playlist": "🟣 Плейлист из Deezer",
    "deezer_short":    "🟣 Ссылка Deezer",
    "yt_video":        "🎬 Видео на YouTube",
    "yt_playlist":     "🎬 Плейлист на YouTube",
    "sc_url":          "🔊 Ссылка SoundCloud",
    "bandcamp_url":    "🎸 Ссылка Bandcamp",
    "audiomack_url":   "🟠 Ссылка Audiomack",
}

# States where the bot itself is waiting for text input — don't intercept there
_SKIP_STATES: set[str] = {
    str(YMShareFlow.token),
    str(YMShareFlow.waiting),
    str(YMShareFlow.filter_input),
    str(YMShareFlow.seek_input),
    str(SpotifyFlow.playlist_waiting),
    str(SpotifyFlow.auth_waiting),
    str(SpotifyFlow.filter_input),
    str(SCSearchFlow.sc_search_query),
    str(SCSearchFlow.yt_search_query),
    str(SCSearchFlow.sc_url_input),
    str(SCBatchFlow.sc_ym_token),
    str(SCBatchFlow.sc_resume_input),
    str(SCBatchFlow.filter_input),
    str(ExportFlow.waiting_for_link),
    str(ExportFlow.waiting_for_token),
    str(ExportFlow.filter_input),
    str(AudioTagFlow.waiting_for_audio),
    str(AudioTagFlow.waiting_for_title),
    str(AudioTagFlow.waiting_for_artist),
    str(AudioTagFlow.waiting_for_cover),
    str(AudioTagFlow.waiting_for_field_selection),
    str(VKSearchFlow.vk_search_query),
}


def _detect(text: str) -> tuple[str, str] | None:
    """Return (url_type, matched_url) or None."""
    for pattern, url_type in _PATTERNS:
        m = pattern.search(text)
        if m:
            return url_type, m.group(0)
    return None


class _SmartUrlFilter(Filter):
    """Fires only when message contains a detectable URL and bot isn't expecting text input."""
    async def __call__(self, message: Message, state: FSMContext) -> bool:
        if not message.text:
            return False
        current = await state.get_state()
        if current in _SKIP_STATES:
            return False
        return bool(_detect(message.text))


def _action_keyboard(url_type: str) -> InlineKeyboardMarkup:
    rows = []
    if url_type in ("ym_album", "ym_playlist"):
        rows.append([InlineKeyboardButton(text="📥 Загрузить", callback_data="url_detect:load_ym")])
    elif url_type in ("spotify_album", "spotify_playlist"):
        rows.append([InlineKeyboardButton(text="📥 Загрузить", callback_data="url_detect:load_spotify")])
    elif url_type in ("apple_album", "deezer_album", "deezer_playlist"):
        rows.append([InlineKeyboardButton(text="📥 Загрузить", callback_data="url_detect:load_external")])
    elif url_type == "deezer_short":
        rows.append([InlineKeyboardButton(text="📥 Открыть", callback_data="url_detect:load_deezer_short")])
    elif url_type in ("yt_video", "yt_playlist", "sc_url", "bandcamp_url", "audiomack_url"):
        rows.append([InlineKeyboardButton(text="📥 Скачать", callback_data="url_detect:download_url")])
    else:
        # Single track (Spotify / YM / Apple Music / Deezer) → 1-tap resolve & download
        rows.append([InlineKeyboardButton(text="📥 Скачать трек", callback_data="url_detect:download_track")])
        rows.append([InlineKeyboardButton(text="🔍 Найти вручную", callback_data="url_detect:sc_search")])
    rows.append([InlineKeyboardButton(text="← Отмена", callback_data="url_detect:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ── Message handler ───────────────────────────────────────────────────────────

@router.message(_SmartUrlFilter())
async def on_url_message(message: Message, state: FSMContext) -> None:
    url_type, url = _detect(message.text)
    label = _TYPE_LABELS[url_type]

    await state.update_data(url_detected=url, url_detected_type=url_type)

    sent = await message.answer(
        f"🔗 <b>{label}</b>\n\n<code>{url}</code>\n\nЧто сделать?",
        parse_mode="HTML",
        reply_markup=_action_keyboard(url_type),
    )
    set_active_msg(message.chat.id, sent.message_id)


# ── Callbacks ─────────────────────────────────────────────────────────────────

@router.callback_query(F.data == "url_detect:load_ym")
async def on_url_load_ym(call: CallbackQuery, state: FSMContext) -> None:
    from .yms_router import load_ym_url  # lazy import avoids circular dependency
    user_id, username = _get_user_info(call)
    data = await state.get_data()
    url = data.get("url_detected", "")
    if not url:
        await call.answer("Ссылка не найдена. Пришли снова.", show_alert=True)
        return
    await call.answer()
    status_msg = await call.message.edit_text("⏳ Загружаю…")
    set_active_msg(user_id, status_msg.message_id)
    await load_ym_url(status_msg, state, url, user_id, username)


@router.callback_query(F.data == "url_detect:load_spotify")
async def on_url_load_spotify(call: CallbackQuery, state: FSMContext) -> None:
    from .spotify_router import load_spotify_url  # lazy import avoids circular dependency
    user_id, username = _get_user_info(call)
    data = await state.get_data()
    url = data.get("url_detected", "")
    if not url:
        await call.answer("Ссылка не найдена. Пришли снова.", show_alert=True)
        return
    await call.answer()
    status_msg = await call.message.edit_text("⏳ Загружаю…")
    set_active_msg(user_id, status_msg.message_id)
    await load_spotify_url(status_msg, state, url, user_id, username)


@router.callback_query(F.data == "url_detect:sc_search")
async def on_url_sc_search(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(SCSearchFlow.sc_menu)
    await call.message.edit_text(
        "Найди трек через поиск — введи название или используй кнопки ниже:",
        reply_markup=sc_menu_keyboard(),
    )
    set_active_msg(call.message.chat.id, call.message.message_id)


@router.callback_query(F.data == "url_detect:yt_search")
async def on_url_yt_search(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(SCSearchFlow.yt_search_query)
    from bot.keyboards import sc_cancel_keyboard
    await call.message.edit_text(
        "🎬 Введи название трека для поиска на YouTube:",
        reply_markup=sc_cancel_keyboard(),
    )
    set_active_msg(call.message.chat.id, call.message.message_id)


@router.callback_query(F.data == "url_detect:download_url")
async def on_url_download(call: CallbackQuery, state: FSMContext) -> None:
    from .sc_router import _sc_download_and_send  # lazy — avoids circular import
    from .common import extract_yt_url_info_with_proxy_rotation
    from core import sc_downloader

    user_id, username = _get_user_info(call)
    data = await state.get_data()
    url = data.get("url_detected", "")
    if not url:
        await call.answer("Ссылка не найдена. Пришли снова.", show_alert=True)
        return
    await call.answer()

    status_msg = await call.message.edit_text("⏳ Получаю информацию по ссылке…")
    set_active_msg(user_id, status_msg.message_id)

    async def _on_geo_block():
        await status_msg.edit_text(
            "⚠️ Видео заблокировано в регионе сервера. Скачиваю через прокси, ожидайте…",
            parse_mode="HTML",
        )

    try:
        if sc_downloader._is_youtube_url(url):
            info = await extract_yt_url_info_with_proxy_rotation(
                url, call.bot, on_geo_block=_on_geo_block
            )
        else:
            info = await sc_downloader.extract_url_info(url)
    except Exception as e:
        log.warning("url_router download extract failed user=%s url=%s: %s", user_id, url, e)
        from bot.keyboards import sc_cancel_keyboard
        await status_msg.edit_text(
            "❌ Не удалось получить информацию. Проверь ссылку и попробуй ещё раз.",
            reply_markup=sc_cancel_keyboard(),
        )
        return

    if info["type"] == "track":
        result = info["result"]
        await status_msg.edit_text(
            f"⏳ Скачиваю: <b>{result.artist} — {result.title}</b>…",
            parse_mode="HTML",
        )
        source = "yt" if sc_downloader._is_youtube_url(url) else "sc"
        await _sc_download_and_send(status_msg, state, result, user_id,
                                    return_to_menu=True, username=username, source=source)
    else:
        # playlist/album — hand off to sc batch flow
        entries = info["entries"]
        title = info["title"]
        if not entries:
            await status_msg.edit_text("😔 Плейлист пуст или не удалось загрузить треки.")
            return
        tracks = [{"url": e.url, "artist": e.artist, "title": e.title} for e in entries]
        await state.update_data(sc_tracks=tracks, sc_resume_back_cb="sc_menu",
                                sc_filter_artists=[], sc_original_tracks=None)
        from bot.keyboards import sc_resume_keyboard
        await status_msg.edit_text(
            f"📥 Найдено <b>{len(tracks)}</b> треков в плейлисте «{title}».\n\nС какого трека начать?",
            parse_mode="HTML",
            reply_markup=sc_resume_keyboard(),
        )
        await state.set_state(SCBatchFlow.sc_resume_choice)


async def _download_resolved_track(call: CallbackQuery, state: FSMContext, track: dict, status_msg) -> None:
    """Download and deliver a single metadata-resolved track using TrackResolver."""
    import asyncio
    import os
    from aiogram.types import FSInputFile
    from bot.keyboards import sc_after_download_keyboard, sc_cancel_keyboard, track_feedback_keyboard
    from core.resolver import default_resolver, is_duration_compatible
    from utils import s3 as _s3
    from utils.db import delete_cached_file_id, save_cached_file_id, save_object_key
    from utils.event_log import log_event
    from .common import log_track_sent

    user_id, username = _get_user_info(call)
    artist = (track.get("artist") or "").strip()
    title = (track.get("title") or "").strip()

    await status_msg.edit_text(
        f"⏳ Ищу и скачиваю: <b>{artist} — {title}</b>…",
        parse_mode="HTML",
    )

    res = await default_resolver.resolve_for_batch(
        track, user_id, call.bot, dl_sem=asyncio.Semaphore(1)
    )
    if res.not_found:
        await status_msg.edit_text(
            f"😔 Не удалось найти <b>{artist} — {title}</b>.",
            parse_mode="HTML",
            reply_markup=sc_cancel_keyboard(),
        )
        return

    if res.cached_file_id:
        try:
            sent_msg = await status_msg.answer_audio(
                audio=res.cached_file_id,
                title=title,
                performer=artist,
                reply_markup=track_feedback_keyboard(res.cache_key) if res.cache_key else None,
            )
            asyncio.create_task(log_track_sent(
                user_id, res.cached_file_id, artist, title, "url",
                (sent_msg.audio.duration if sent_msg and sent_msg.audio else None) or res.duration,
                sent_msg.audio.thumbnail.file_id if sent_msg and sent_msg.audio and sent_msg.audio.thumbnail else None,
            ))
            await log_event(user_id, username, "url_track", "success", track_count=1, detail=f"{artist} — {title} [cache]")
            try:
                await status_msg.delete()
            except Exception:
                pass
            done_msg = await status_msg.answer("✅ Готово! Скачать ещё?", reply_markup=sc_after_download_keyboard())
            set_active_msg(status_msg.chat.id, done_msg.message_id)
            await state.set_state(SCSearchFlow.sc_menu)
            return
        except Exception:
            if res.cache_key:
                await delete_cached_file_id(res.cache_key)
            res = await default_resolver.resolve_for_batch(
                track, user_id, call.bot, dl_sem=asyncio.Semaphore(1), skip_cache=True
            )
            if res.not_found or not res.path:
                await status_msg.edit_text("❌ Не удалось скачать трек.", reply_markup=sc_cancel_keyboard())
                return

    s3_key: str | None = None
    if res.path:
        try:
            s3_key = await _s3.upload_if_needed(res.path)
        except Exception:
            pass

    actual_dur = res.meta.get("duration") or res.duration or None
    try:
        sent_msg = await status_msg.answer_audio(
            audio=FSInputFile(res.path, filename=f"{artist} - {title}.mp3"),
            title=title or res.meta.get("title"),
            performer=artist or res.meta.get("artist"),
            duration=actual_dur,
            thumbnail=FSInputFile(res.cover_path) if res.cover_path else None,
            reply_markup=track_feedback_keyboard(res.cache_key) if res.cache_key else None,
        )
        if sent_msg and sent_msg.audio and res.cache_key and is_duration_compatible(
            track.get("duration"), actual_dur, provider=res.provider
        ):
            await save_cached_file_id(
                res.cache_key,
                sent_msg.audio.file_id,
                "manual",
                artist=artist,
                title=title,
                duration=actual_dur,
                provider=res.provider,
                source_url=res.source_url,
            )
        if s3_key and sent_msg and sent_msg.audio:
            asyncio.create_task(save_object_key(sent_msg.audio.file_id, s3_key))
        if sent_msg and sent_msg.audio:
            asyncio.create_task(log_track_sent(
                user_id, sent_msg.audio.file_id, artist, title, res.provider or "url",
                actual_dur,
                sent_msg.audio.thumbnail.file_id if sent_msg.audio.thumbnail else None,
            ))
        await log_event(user_id, username, "url_track", "success", track_count=1, detail=f"{artist} — {title}")
        try:
            await status_msg.delete()
        except Exception:
            pass
    finally:
        for p in (res.path, res.cover_path):
            if p:
                try:
                    os.remove(p)
                except OSError:
                    pass

    done_msg = await status_msg.answer("✅ Готово! Скачать ещё?", reply_markup=sc_after_download_keyboard())
    set_active_msg(status_msg.chat.id, done_msg.message_id)
    await state.set_state(SCSearchFlow.sc_menu)


@router.callback_query(F.data == "url_detect:download_track")
async def on_url_download_track(call: CallbackQuery, state: FSMContext) -> None:
    from core.metadata_resolver import resolve_track_url
    from bot.keyboards import sc_cancel_keyboard

    user_id, _ = _get_user_info(call)
    data = await state.get_data()
    url = data.get("url_detected", "")
    if not url:
        await call.answer("Ссылка не найдена. Пришли снова.", show_alert=True)
        return
    await call.answer()

    status_msg = await call.message.edit_text("⏳ Получаю название трека…")
    set_active_msg(user_id, status_msg.message_id)
    try:
        track = await resolve_track_url(url, ym_token=data.get("yms_token", ""))
    except Exception as e:
        log.warning("url_router resolve_track_url failed user=%s url=%s: %s", user_id, url, e)
        await status_msg.edit_text(
            "❌ Не удалось получить информацию о треке. Попробуй найти его по названию.",
            reply_markup=sc_cancel_keyboard(),
        )
        return

    await _download_resolved_track(call, state, track, status_msg)


async def _start_external_collection(call: CallbackQuery, state: FSMContext, url: str, status_msg) -> None:
    from core.metadata_resolver import resolve_collection_url
    from bot.keyboards import sc_cancel_keyboard, sc_resume_keyboard

    try:
        title, tracks = await resolve_collection_url(url)
    except Exception as e:
        log.warning("url_router external collection failed user=%s url=%s: %s", call.from_user.id, url, e)
        await status_msg.edit_text(
            "❌ Не удалось загрузить треклист. Проверь ссылку и попробуй ещё раз.",
            reply_markup=sc_cancel_keyboard(),
        )
        return
    if not tracks:
        await status_msg.edit_text("😔 Плейлист или альбом пуст.", reply_markup=sc_cancel_keyboard())
        return
    await state.update_data(
        sc_tracks=tracks,
        sc_resume_back_cb="sc_menu",
        sc_filter_artists=[],
        sc_original_tracks=None,
    )
    await status_msg.edit_text(
        f"📥 Загружено <b>{len(tracks)}</b> треков из «{title}».\n\nС какого трека начать?",
        parse_mode="HTML",
        reply_markup=sc_resume_keyboard(),
    )
    await state.set_state(SCBatchFlow.sc_resume_choice)


@router.callback_query(F.data == "url_detect:load_external")
async def on_url_load_external(call: CallbackQuery, state: FSMContext) -> None:
    user_id, _ = _get_user_info(call)
    data = await state.get_data()
    url = data.get("url_detected", "")
    if not url:
        await call.answer("Ссылка не найдена. Пришли снова.", show_alert=True)
        return
    await call.answer()
    status_msg = await call.message.edit_text("⏳ Загружаю треклист…")
    set_active_msg(user_id, status_msg.message_id)
    await _start_external_collection(call, state, url, status_msg)


@router.callback_query(F.data == "url_detect:load_deezer_short")
async def on_url_deezer_short(call: CallbackQuery, state: FSMContext) -> None:
    import asyncio
    from core.metadata_resolver import _resolve_redirect_sync, _normalize_url, resolve_track_url
    from bot.keyboards import sc_cancel_keyboard

    user_id, _ = _get_user_info(call)
    data = await state.get_data()
    url = data.get("url_detected", "")
    if not url:
        await call.answer("Ссылка не найдена. Пришли снова.", show_alert=True)
        return
    await call.answer()
    status_msg = await call.message.edit_text("⏳ Открываю ссылку Deezer…")
    set_active_msg(user_id, status_msg.message_id)
    try:
        resolved = await asyncio.to_thread(_resolve_redirect_sync, _normalize_url(url))
    except Exception as e:
        log.warning("deezer_short redirect failed url=%s: %s", url, e)
        await status_msg.edit_text("❌ Не удалось открыть ссылку Deezer.", reply_markup=sc_cancel_keyboard())
        return
    if "/track/" in resolved:
        track = await resolve_track_url(resolved)
        await _download_resolved_track(call, state, track, status_msg)
    else:
        await _start_external_collection(call, state, resolved, status_msg)


@router.callback_query(F.data == "url_detect:cancel")
async def on_url_cancel(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await call.message.edit_text("Выбери действие:", reply_markup=service_keyboard())
    set_active_msg(call.message.chat.id, call.message.message_id)
