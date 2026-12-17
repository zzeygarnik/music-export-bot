"""Track download, metadata tagging, Telegram audio delivery, S3 upload, and ZIP packing."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import zipfile
from html import escape

from aiogram.fsm.context import FSMContext
from aiogram.types import FSInputFile, InlineKeyboardMarkup, Message

from bot.keyboards import (
    EMPTY_KB,
    sc_after_download_keyboard,
    sc_cancel_keyboard,
    track_feedback_keyboard,
    yt_fallback_keyboard,
)
from bot.message_context import save_message_context
from bot.states import SCSearchFlow
from bot.tracker import set_active_msg
from config import settings
from core import sc_downloader
from core.resolver import (
    TrackFetchResult,
    default_resolver,
    is_duration_compatible,
    is_fuzzy_cache_match,
    strip_artist_prefix,
)
from core.sc_downloader import SCResult
from utils import s3 as _s3
from utils.db import delete_cached_file_id, get_cached_entry, save_cached_file_id, save_object_key
from utils.event_log import log_event

from .. import common as _hcommon
from ..common import (
    _make_cache_key,
    download_with_proxy_rotation,
    download_yt_with_proxy_rotation,
    log_track_sent,
    notify_admin_sc_error,
    reset_yt_proxy,
)

log = logging.getLogger(__name__)

_TrackFetchResult = TrackFetchResult
_strip_artist_prefix = strip_artist_prefix
_is_fuzzy_cache_match = is_fuzzy_cache_match

_SAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_ALLOWED_AUDIO_EXTS = frozenset({".mp3", ".m4a", ".ogg", ".oga", ".opus", ".flac", ".wav", ".aac"})


def _sc_is_disabled_for(user_id: int) -> bool:
    """Return True if SC downloads are currently disabled for this non-admin user."""
    is_admin = settings.ADMIN_ID != 0 and user_id == settings.ADMIN_ID
    return not is_admin and not _hcommon.sc_downloads_enabled


def _safe_audio_filename(artist: str, title: str, path: str) -> str:
    """Build a sanitized audio filename preserving the real container extension."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in _ALLOWED_AUDIO_EXTS:
        ext = ".mp3"
    base = f"{artist} - {title}" if (artist and title) else (title or artist or "track")
    clean = _SAFE_FILENAME_RE.sub("-", base).strip(" .") or "track"
    return f"{clean[:180]}{ext}"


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

        async def _send_audio():
            return await msg.answer_audio(
                audio=FSInputFile(path, filename=_safe_audio_filename(disp_artist, disp_title, path)),
                title=canonical_title or meta.get("title") or result.title,
                performer=canonical_artist or meta.get("artist") or result.artist,
                duration=actual_dur,
                thumbnail=FSInputFile(cover_path) if cover_path else None,
                reply_markup=track_feedback_keyboard(cache_key) if cache_key else None,
            )

        send_res, _s3_key = await asyncio.gather(_send_audio(), _upload_s3_safe(), return_exceptions=True)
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
    """Build a ZIP archive from downloaded track paths and send it as a document."""
    try:
        await msg.edit_text(
            f"📦 Создаю архив ({len(tracks)} треков)…",
            reply_markup=EMPTY_KB,
        )
    except Exception:
        pass

    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp_fh:
        tmp_zip = tmp_fh.name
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
        if os.path.exists(tmp_zip):
            try:
                os.remove(tmp_zip)
            except OSError:
                pass
