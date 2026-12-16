"""Tracked background tasks: SC cookie healthcheck, daily digest, Local Bot API audio GC."""
from __future__ import annotations

import asyncio
import http.cookiejar
import logging
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot

from config import settings
from utils import db

log = logging.getLogger(__name__)

_bg_tasks: set[asyncio.Task] = set()

_AUDIO_EXTENSIONS = frozenset({".mp3", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".flac", ".wav", ".webm"})
_GC_MAX_AGE_SECONDS = 86400   # 24 h
_GC_INTERVAL_SECONDS = 21600  # 6 h


def _spawn_bg_task(coro) -> asyncio.Task:
    """Create a tracked background task so CPython never GCs it and shutdown can cancel it."""
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


async def cancel_all_bg_tasks() -> None:
    for task in list(_bg_tasks):
        task.cancel()
    if _bg_tasks:
        await asyncio.gather(*list(_bg_tasks), return_exceptions=True)


async def _check_sc_cookies_task(bot: Bot) -> None:
    """Check SC cookie validity at startup and every 24 h. Alert admin if cookies look expired."""
    from core import sc_downloader
    from core.sc_downloader import SCBanError

    if not settings.SC_COOKIE_FILE or not settings.ADMIN_ID:
        return

    await asyncio.sleep(15)

    while True:
        try:
            jar = http.cookiejar.MozillaCookieJar()
            await asyncio.to_thread(
                jar.load, settings.SC_COOKIE_FILE, ignore_discard=True, ignore_expires=True
            )
            oauth_cookies = [c for c in jar if c.name == "oauth_token"]
            if not oauth_cookies:
                await bot.send_message(
                    settings.ADMIN_ID,
                    "⚠️ <b>SC cookies: oauth_token не найден</b>\n\n"
                    f"Файл <code>{settings.SC_COOKIE_FILE}</code> загружен, но cookie "
                    f"<code>oauth_token</code> отсутствует.\n"
                    "Скорее всего куки устарели — нужно обновить.",
                    parse_mode="HTML",
                )
                log.warning("SC cookie healthcheck: oauth_token missing")
            else:
                try:
                    results = await sc_downloader.search("billie eilish", max_results=5)
                    if results:
                        log.info("SC cookie healthcheck: OK")
                    else:
                        log.warning("SC cookie healthcheck: search returned empty — cookies might be stale")
                        await bot.send_message(
                            settings.ADMIN_ID,
                            "⚠️ <b>SC cookies: тест-поиск вернул пустой результат</b>\n\n"
                            "Возможно куки устарели — SoundCloud не возвращает результаты.\n"
                            "Рекомендуется обновить <code>sc_cookies.txt</code>.",
                            parse_mode="HTML",
                        )
                except SCBanError:
                    log.info("SC cookie healthcheck: IP ban detected, skipping cookie alert")
                except Exception as e:
                    log.warning("SC cookie healthcheck search error: %s", e)
        except FileNotFoundError:
            log.warning("SC cookie healthcheck: file not found: %s", settings.SC_COOKIE_FILE)
            try:
                await bot.send_message(
                    settings.ADMIN_ID,
                    f"⚠️ <b>SC cookies: файл не найден</b>\n\n"
                    f"<code>{settings.SC_COOKIE_FILE}</code> не существует.",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        except Exception as e:
            log.warning("SC cookie healthcheck failed: %s", e)

        await asyncio.sleep(86400)


async def _daily_digest_task(bot: Bot) -> None:
    """Send a daily stats digest to admin at 09:00 MSK."""
    msk = ZoneInfo("Europe/Moscow")
    if not settings.ADMIN_ID:
        return
    while True:
        now = datetime.now(msk)
        target = now.replace(hour=9, minute=0, second=0, microsecond=0)
        if now >= target:
            target = target + timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            s = await db.get_daily_digest_stats()
            if not s:
                continue
            date_str = datetime.now(msk).strftime("%d.%m.%Y")
            top_lines = ""
            if s.get("top_users"):
                top_lines = "\n\n<b>Топ пользователей:</b>\n"
                for i, u in enumerate(s["top_users"], 1):
                    uname = f"@{u['username']}" if u["username"] else "?"
                    top_lines += f"  {i}. {uname} — {u['tracks']} треков\n"
            text = (
                f"📊 <b>Дайджест за {date_str}</b>\n\n"
                f"👤 Пользователей: <b>{s['users']}</b>\n"
                f"🎵 Скачано треков: <b>{s['tracks']}</b>\n"
                f"📦 Батч-сессий: <b>{s['batches']}</b>\n"
                f"📋 Экспортировано: <b>{s['exported']}</b>\n"
                f"❌ Ошибок: <b>{s['errors']}</b>"
                + top_lines
            )
            await bot.send_message(settings.ADMIN_ID, text, parse_mode="HTML")
        except Exception as e:
            log.warning("daily_digest_task failed: %s", e)


def _run_audio_gc_sync(
    gc_root: str,
    max_age_seconds: int = _GC_MAX_AGE_SECONDS,
    extensions: frozenset[str] = _AUDIO_EXTENSIONS,
    *,
    now: float | None = None,
) -> tuple[int, int, int]:
    """Synchronously delete expired audio files under gc_root. Designed for asyncio.to_thread."""
    if not os.path.isdir(gc_root):
        return 0, 0, 0
    ts = time.time() if now is None else now
    deleted = 0
    freed = 0
    errors = 0
    for dirpath, _dirs, files in os.walk(gc_root):
        for fname in files:
            if os.path.splitext(fname)[1].lower() not in extensions:
                continue
            fpath = os.path.join(dirpath, fname)
            try:
                st = os.stat(fpath)
                if ts - st.st_mtime > max_age_seconds:
                    freed += st.st_size
                    os.remove(fpath)
                    deleted += 1
            except Exception as e:
                log.warning("audio_gc: failed to remove %s: %s", fpath, e)
                errors += 1
    return deleted, freed, errors


async def _audio_gc_task() -> None:
    """Delete Local Bot API audio files older than 24 h every 6 h to prevent disk exhaustion."""
    gc_root = f"/var/lib/telegram-bot-api/{settings.BOT_TOKEN}"
    await asyncio.sleep(300)
    while True:
        if not os.path.isdir(gc_root):
            log.info("audio_gc: root dir not found (%s) — skipping", gc_root)
            await asyncio.sleep(_GC_INTERVAL_SECONDS)
            continue
        try:
            deleted, freed, errors = await asyncio.to_thread(
                _run_audio_gc_sync, gc_root, _GC_MAX_AGE_SECONDS, _AUDIO_EXTENSIONS
            )
            log.info("audio_gc: deleted=%d freed=%.1fMB errors=%d", deleted, freed / 1_048_576, errors)
        except Exception as e:
            log.warning("audio_gc: walk error: %s", e)
        await asyncio.sleep(_GC_INTERVAL_SECONDS)
