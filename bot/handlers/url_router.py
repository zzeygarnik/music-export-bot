"""Smart URL router — intercepts YM/Spotify links in any state and offers actions."""
import re
import logging
from html import escape

from aiogram import Router, F
from aiogram.filters import Filter
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext

from bot.keyboards import service_keyboard, sc_menu_keyboard
from bot.message_context import load_message_context, save_message_context
from bot.states import (
    SCSearchFlow, SCBatchFlow,
    ExportFlow,
    YMShareFlow,
    SpotifyFlow,
    AudioTagFlow,
    VKSearchFlow,
)
from bot.tracker import set_active_msg
from .common import _get_user_info, _parse_ym_share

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
    (re.compile(r'(?:https?://)?spotify\.link/[^\s]+'), "spotify_short"),
    (re.compile(r'open\.spotify\.com(?:/intl-[a-z-]+)?/track/[A-Za-z0-9]+'), "spotify_track"),
    (re.compile(r'open\.spotify\.com(?:/intl-[a-z-]+)?/playlist/[A-Za-z0-9]+'), "spotify_playlist"),
    (re.compile(r'open\.spotify\.com(?:/intl-[a-z-]+)?/album/[A-Za-z0-9]+'), "spotify_album"),
    # Apple Music (track before album)
    (re.compile(r'music\.apple\.com/(?:[a-z]{2}/)?album/(?:[^?\s]+/)?[0-9]+\?[^\s]*i=\d+'), "apple_track"),
    (re.compile(r'music\.apple\.com/(?:[a-z]{2}/)?song/(?:[^/\s]+/)?\d+'), "apple_track"),
    (re.compile(r'music\.apple\.com/(?:[a-z]{2}/)?album/(?:[^/\s]+/)?\d+'), "apple_album"),
    # Deezer
    (re.compile(r'(?:https?://)?(?:deezer\.page\.link|link\.deezer\.com)/[^\s]+'), "deezer_short"),
    (re.compile(r'(?:www\.)?deezer\.com/(?:[a-z]{2}/)?track/\d+'), "deezer_track"),
    (re.compile(r'(?:www\.)?deezer\.com/(?:[a-z]{2}/)?album/\d+'), "deezer_album"),
    (re.compile(r'(?:www\.)?deezer\.com/(?:[a-z]{2}/)?playlist/\d+'), "deezer_playlist"),
    # YouTube (video / shorts / playlist links → direct download)
    (re.compile(r'(?:https?://)?music\.youtube\.com/watch[^\s]+'), "yt_music"),
    (re.compile(r'(?:https?://)?(?:www\.|m\.)?youtube\.com/watch[^\s]+'), "yt_video"),
    (re.compile(r'(?:https?://)?(?:www\.|m\.)?youtube\.com/shorts/[^\s]+'), "yt_video"),
    (re.compile(r'(?:https?://)?(?:www\.|m\.|music\.)?youtube\.com/playlist[^\s]+'), "yt_playlist"),
    (re.compile(r'(?:https?://)?youtu\.be/[^\s]+'), "yt_video"),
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
    YMShareFlow.token.state,
    YMShareFlow.waiting.state,
    YMShareFlow.filter_input.state,
    YMShareFlow.seek_input.state,
    SpotifyFlow.playlist_waiting.state,
    SpotifyFlow.auth_waiting.state,
    SpotifyFlow.filter_input.state,
    SCSearchFlow.sc_search_query.state,
    SCSearchFlow.yt_search_query.state,
    SCSearchFlow.sc_url_input.state,
    SCBatchFlow.sc_ym_token.state,
    SCBatchFlow.sc_resume_input.state,
    SCBatchFlow.filter_input.state,
    ExportFlow.waiting_for_link.state,
    ExportFlow.waiting_for_token.state,
    ExportFlow.filter_input.state,
    AudioTagFlow.waiting_for_audio.state,
    AudioTagFlow.waiting_for_title.state,
    AudioTagFlow.waiting_for_artist.state,
    AudioTagFlow.waiting_for_cover.state,
    VKSearchFlow.vk_search_query.state,
}


def _detect(text: str) -> tuple[str, str] | None:
    """Return (url_type, matched_url) or None."""
    if "/iframe/playlist/" in text and (path := _parse_ym_share(text)):
        return "ym_playlist", path
    for pattern, url_type in _PATTERNS:
        m = pattern.search(text)
        if m:
            url = m.group(0).rstrip('.,!?);>"\'')
            return url_type, url if url.startswith(("https://", "http://")) else f"https://{url}"
    return None


class _SmartUrlFilter(Filter):
    """Fires only when message contains a detectable URL and bot isn't expecting text input."""
    async def __call__(self, message: Message, state: FSMContext) -> bool:
        if not message.text or message.chat.type != "private" or message.text.startswith("/"):
            return False
        current = await state.get_state()
        if current in _SKIP_STATES:
            return False
        return bool(_detect(message.text))


# ── Message handler ───────────────────────────────────────────────────────────

@router.message(_SmartUrlFilter())
async def on_url_message(message: Message, state: FSMContext) -> None:
    url_type, url = _detect(message.text)
    if url_type == "yt_video":
        sent = await message.answer(
            f"🔗 <b>{_TYPE_LABELS[url_type]}</b>\n\n<code>{escape(url)}</code>",
            parse_mode="HTML",
        )
        await save_message_context(state, "audio-url", sent.message_id, {"url": url})
        await sent.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Скачать аудио", callback_data="url:audio",
                                 icon_custom_emoji_id="6039802767931871481"),
        ]]))
        return

    status = await message.answer("⏳ Загружаю…")
    user_id, username = _get_user_info(message)
    if url_type in {"ym_playlist", "ym_album"}:
        from .yms_router import load_ym_url
        await load_ym_url(status, state, _parse_ym_share(url) or url, user_id, username, prompt_for_token=True)
    elif url_type in {"spotify_playlist", "spotify_album"}:
        from .spotify_router import load_spotify_url
        await load_spotify_url(status, state, url, user_id, username)
    elif url_type in {"apple_album", "deezer_album", "deezer_playlist"}:
        await _start_external_collection(message, state, url, status)
    elif url_type == "deezer_short":
        await _open_deezer_short(message, state, url, status)
    elif url_type == "spotify_short":
        await _open_spotify_short(message, state, url, status)
    elif url_type in {"ym_track", "spotify_track", "apple_track", "deezer_track"}:
        await _search_link_track(message, state, url, status)
    else:
        await _handle_direct_url(message, state, url, status)


@router.callback_query(F.data == "url:audio")
async def on_audio_url_button(call: CallbackQuery, state: FSMContext) -> None:
    saved = await load_message_context(state, "audio-url", call.message.message_id)
    if not saved:
        await call.answer("Ссылка не найдена. Пришли снова.", show_alert=True)
        return
    await call.answer()
    status = await call.message.edit_text(
        "⏳ Получаю информацию по ссылке…", reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
    )
    await _handle_direct_url(call, state, saved["url"], status)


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
    data = await state.get_data()
    url = data.get("url_detected", "")
    if not url:
        await call.answer("Ссылка не найдена. Пришли снова.", show_alert=True)
        return
    await call.answer()

    status_msg = await call.message.edit_text("⏳ Получаю информацию по ссылке…")
    await _handle_direct_url(call, state, url, status_msg)


async def _handle_direct_url(event: Message | CallbackQuery, state: FSMContext, url: str, status_msg: Message) -> None:
    from .sc_router import _sc_download_and_send
    from .common import extract_yt_url_info_with_proxy_rotation
    from .collection_router import show_collection
    from core import sc_downloader

    user_id, username = _get_user_info(event)
    if not url.startswith(("https://", "http://")):
        url = f"https://{url}"

    async def _on_geo_block():
        await status_msg.edit_text(
            "⚠️ Видео заблокировано в регионе сервера. Скачиваю через прокси, ожидайте…",
            parse_mode="HTML",
        )

    try:
        if sc_downloader._is_youtube_url(url):
            info = await extract_yt_url_info_with_proxy_rotation(
                url, event.bot, on_geo_block=_on_geo_block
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
            f"⏳ Скачиваю: <b>{escape(result.artist)} — {escape(result.title)}</b>…",
            parse_mode="HTML",
        )
        source = "yt" if sc_downloader._is_youtube_url(url) else ("sc" if sc_downloader._is_soundcloud_url(url) else "direct")
        await _sc_download_and_send(status_msg, state, result, user_id,
                                    return_to_menu=False, username=username, source=source,
                                    search_context={"artist": result.artist, "title": result.title,
                                                    "duration": result.duration},
                                    require_source_url=True)
    else:
        # playlist/album — hand off to sc batch flow
        entries = info["entries"]
        title = info["title"]
        if not entries:
            await status_msg.edit_text("😔 Плейлист пуст или не удалось загрузить треки.")
            return
        tracks = [{"url": e.url, "artist": e.artist, "title": e.title, "duration": e.duration} for e in entries]
        source = next(
            (name for host, name in (
                ("soundcloud.com", "SoundCloud"), ("bandcamp.com", "Bandcamp"), ("audiomack.com", "Audiomack"),
            ) if host in url), "YouTube",
        )
        await show_collection(status_msg, state, title, tracks, source)


@router.callback_query(F.data == "url_detect:download_track")
async def on_url_download_track(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    url = data.get("url_detected", "")
    if not url:
        await call.answer("Ссылка не найдена. Пришли снова.", show_alert=True)
        return
    await call.answer()
    status = await call.message.edit_text("⏳ Получаю название трека…")
    await _search_link_track(call, state, url, status)


async def _search_link_track(event: Message | CallbackQuery, state: FSMContext, url: str, status: Message) -> None:
    from core.metadata_resolver import resolve_track_url
    from core.resolver import default_resolver, is_confident_match, is_duration_compatible
    from core.sc_downloader import SCResult
    from utils.db import get_cached_entry
    from .common import _make_cache_key
    from .sc_router import _sc_download_and_send, show_chat_choices

    user_id, username = _get_user_info(event)
    data = await state.get_data()
    try:
        track = await resolve_track_url(url, ym_token=data.get("yms_token", ""))
    except Exception as error:
        log.warning("Track metadata resolution failed for user=%s: %s", user_id, error)
        await status.edit_text(
            "❌ Не удалось получить информацию о треке. Попробуй найти его по названию.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        return
    artist, title = track["artist"], track["title"]
    duration = track.get("duration")
    context = {"artist": artist, "title": title, "duration": duration}
    entry = await get_cached_entry(_make_cache_key(artist, title))
    if entry and entry.get("source_url") and is_duration_compatible(duration, entry.get("duration"), provider=entry.get("provider", "")):
        result = SCResult(entry["source_url"], title, artist, entry.get("duration") or 0)
        source = entry.get("provider") or "sc"
    else:
        ranked = await default_resolver.search_candidates(
            f"{artist} {title}", bot=event.bot, artist=artist, title=title, duration=duration,
        )
        if not ranked:
            await status.edit_text(
                f"😔 Не удалось найти <b>{escape(artist)} — {escape(title)}</b>.",
                parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
            )
            return
        if not is_confident_match(ranked, artist, title, duration):
            heading = f"«<b>{escape(artist)} — {escape(title)}</b>»"
            if len(ranked) > 1:
                heading = f"Нашёл несколько вариантов по запросу {heading}"
            await show_chat_choices(status, state, ranked, context, heading)
            return
        _, source, result = ranked[0]
    await _sc_download_and_send(
        status, state, result, user_id, return_to_menu=False, username=username, source=source,
        canonical_artist=artist, canonical_title=title, canonical_cover_url=track.get("cover_url", ""),
        search_context=context, expected_duration=duration,
    )


async def _start_external_collection(event: Message | CallbackQuery, state: FSMContext, url: str, status_msg) -> None:
    from core.metadata_resolver import resolve_collection_url
    from .collection_router import show_collection

    try:
        title, tracks = await resolve_collection_url(url)
    except Exception as e:
        log.warning("url_router external collection failed user=%s url=%s: %s", event.from_user.id, url, e)
        await status_msg.edit_text(
            "❌ Не удалось загрузить треклист. Проверь ссылку и попробуй ещё раз.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        return
    if not tracks:
        await status_msg.edit_text("😔 Плейлист или альбом пуст.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[]))
        return
    await show_collection(status_msg, state, title, tracks, "Apple Music" if "music.apple.com" in url else "Deezer")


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
    user_id, _ = _get_user_info(call)
    data = await state.get_data()
    url = data.get("url_detected", "")
    if not url:
        await call.answer("Ссылка не найдена. Пришли снова.", show_alert=True)
        return
    await call.answer()
    status_msg = await call.message.edit_text("⏳ Открываю ссылку Deezer…")
    set_active_msg(user_id, status_msg.message_id)
    await _open_deezer_short(call, state, url, status_msg)


async def _open_deezer_short(event: Message | CallbackQuery, state: FSMContext, url: str, status_msg: Message) -> None:
    import asyncio
    from core.metadata_resolver import _resolve_redirect_sync, _normalize_url

    try:
        resolved = await asyncio.to_thread(_resolve_redirect_sync, _normalize_url(url))
    except Exception as e:
        log.warning("deezer_short redirect failed url=%s: %s", url, e)
        await status_msg.edit_text("❌ Не удалось открыть ссылку Deezer.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[]))
        return
    if "/track/" in resolved:
        await _search_link_track(event, state, resolved, status_msg)
    else:
        await _start_external_collection(event, state, resolved, status_msg)


async def _open_spotify_short(event: Message | CallbackQuery, state: FSMContext, url: str, status_msg: Message) -> None:
    import asyncio
    from core.metadata_resolver import _resolve_redirect_sync, _normalize_url
    from .spotify_router import load_spotify_url

    user_id, username = _get_user_info(event)
    try:
        resolved = await asyncio.to_thread(_resolve_redirect_sync, _normalize_url(url))
    except Exception as e:
        log.warning("spotify_short redirect failed url=%s: %s", url, e)
        await status_msg.edit_text("❌ Не удалось открыть ссылку Spotify.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[]))
        return
    if "/track/" in resolved:
        await _search_link_track(event, state, resolved, status_msg)
    else:
        await load_spotify_url(status_msg, state, resolved, user_id, username)


@router.callback_query(F.data == "url_detect:cancel")
async def on_url_cancel(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await call.message.edit_text("Выбери действие:", reply_markup=service_keyboard())
    set_active_msg(call.message.chat.id, call.message.message_id)
