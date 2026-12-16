"""Shared helpers, constants and globals used across all handler modules."""
import asyncio
import logging
import re
import time

from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from rapidfuzz import fuzz

from config import settings
from utils import db
from bot.tracker import set_active_msg
from web.security import mask_proxy_url

log = logging.getLogger(__name__)

# ── Globals ───────────────────────────────────────────────────────────────────

# SC download toggle: when False, non-admin users cannot start SC downloads
sc_downloads_enabled: bool = True

# Admin SC-error notification cooldown (prevents spam on consecutive failures)
_sc_error_last_notified: float = 0.0
_SC_ERROR_NOTIFY_COOLDOWN: int = 600  # seconds (10 min)

# Circuit breaker: once all SC/YT proxies are exhausted, every subsequent track
# in a running batch was replaying the *entire* rotation cycle (and re-notifying
# admin at every step) instead of just failing fast. For a large playlist this
# turned one real outage into thousands of admin messages. While the breaker is
# open, download/search helpers fail immediately with no network call and no
# rotation — so a dead proxy pool degrades to one notification burst per
# cooldown window instead of one burst per track.
_sc_dead_until: float = 0.0
_yt_dead_until: float = 0.0
_CIRCUIT_COOLDOWN: int = 900  # seconds (15 min)


def sc_circuit_open() -> bool:
    """True while SC is in a post-exhaustion cooldown — callers should fast-fail."""
    return time.monotonic() < _sc_dead_until


def yt_circuit_open() -> bool:
    """True while YT is in a post-exhaustion cooldown — callers should fast-fail."""
    return time.monotonic() < _yt_dead_until

# ── Shared proxy pool (SC + YT) ───────────────────────────────────────────────
# Single proxy list used by both SC and YT, with independent rotation indices.
_sc_proxies: list[str] = [p.strip() for p in settings.SC_PROXIES.split(",") if p.strip()] if settings.SC_PROXIES else []
# -1 = main server IP, 0..N-1 = index into _sc_proxies
_sc_proxy_index: int = -1
_yt_proxy_index: int = -1
# Separate locks to avoid concurrent rotation races
_sc_proxy_rotate_lock = asyncio.Lock()
_yt_proxy_rotate_lock = asyncio.Lock()
# Detected public IP of the server (populated at startup, falls back to SC_SERVER_IP or generic label)
_detected_server_ip: str = ""

# ── Main IP recovery ──────────────────────────────────────────────────────────
# How often to probe main IP while on a proxy (seconds)
MAIN_IP_CHECK_INTERVAL_SEC: int = 1800  # 30 minutes
# Background task handle; None when not running
_recovery_task: asyncio.Task | None = None
# Timestamps for "next check in N sec" calculation
_recovery_started_at: float | None = None
_last_recovery_check_at: float | None = None


async def detect_and_store_server_ip() -> None:
    """Fetch the server's public IP once at startup and cache it in _detected_server_ip."""
    global _detected_server_ip
    # Static override takes priority
    if settings.SC_SERVER_IP:
        _detected_server_ip = settings.SC_SERVER_IP
        log.info("Server IP (from config): %s", _detected_server_ip)
        return
    try:
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.get("https://api.ipify.org", timeout=aiohttp.ClientTimeout(total=5)) as resp:
                ip = (await resp.text()).strip()
                if ip:
                    _detected_server_ip = ip
                    log.info("Server public IP (auto-detected): %s", ip)
    except Exception as e:
        log.warning("Could not auto-detect server public IP: %s", e)


def get_server_ip_label() -> str:
    """Return the server IP string for use in admin notifications."""
    return _detected_server_ip or "основной IP сервера"

# Cancel events for SC batch downloads keyed by user_id
_cancel_events: dict[int, asyncio.Event] = {}

# Global semaphore limiting concurrent SC batch downloads
_batch_semaphore = asyncio.Semaphore(settings.SC_MAX_BATCH_DOWNLOADS)

# Spotify OAuth codes received via callback server {user_id: code}
_pending_spotify_codes: dict[int, str] = {}


class _BatchQueueItem:
    """Holds everything needed to start a queued batch download."""
    __slots__ = ('user_id', 'username', 'chat_id', 'bot', 'state', 'tracks', 'start_idx', 'message_id')

    def __init__(self, user_id: int, username, chat_id: int, bot, state, tracks: list, start_idx: int, message_id: int = 0):
        self.user_id = user_id
        self.username = username
        self.chat_id = chat_id
        self.bot = bot
        self.state = state
        self.tracks = tracks
        self.start_idx = start_idx
        self.message_id = message_id


# Queue of users waiting for a free batch download slot
_batch_queue: list[_BatchQueueItem] = []

# Large-batch admin approval gate: one huge playlist is what burns through every
# SC proxy and bans the server's IP for everyone — so playlists at/above
# settings.SC_BATCH_APPROVAL_THRESHOLD need an explicit admin Да/Нет before
# they're allowed to start. Keyed by user_id; value holds everything needed to
# resume _try_start_or_queue() once the admin answers.
_pending_batch_starts: dict[int, dict] = {}


def has_active_batch(user_id: int) -> bool:
    return (
        user_id in _cancel_events or user_id in _pending_batch_starts
        or any(item.user_id == user_id for item in _batch_queue)
    )


# ── Text constants ────────────────────────────────────────────────────────────

_TOKEN_GUIDE = (
    '<tg-emoji emoji-id="6037243349675544634">🔑</tg-emoji> Для доступа к твоей музыке нужна авторизация в Яндексе.\n\n'
    "1. Нажми кнопку <b>«Войти через Яндекс»</b> ниже\n"
    "2. Войди в свой аккаунт Яндекса\n"
    "3. Скопируй значение <code>access_token</code> из адресной строки\n"
    "   (часть URL после <code>#access_token=</code> и до первого <code>&amp;</code>)\n"
    "4. Отправь токен сюда"
)

_EXPORT_MENU_TEXT = "Что экспортируем?"

_RETENTION_TEXT = (
    '<tg-emoji emoji-id="5345906554510012647">💾</tg-emoji> <b>Как хранить токен авторизации?</b>\n\n'
    '<tg-emoji emoji-id="5983150113483134607">⚡</tg-emoji> <b>На весь сеанс</b>\n'
    "  + Можно экспортировать несколько раз без повторного входа\n"
    "  − Токен остаётся в оперативной памяти бота до перезапуска или /start\n\n"
    '<tg-emoji emoji-id="6037243349675544634">🔒</tg-emoji> <b>Только один экспорт</b>\n'
    "  + Токен удаляется сразу после выгрузки файла\n"
    "  − Придётся авторизоваться заново при каждом экспорте\n\n"
    "<i>В обоих случаях токен хранится только в RAM — никакой записи на диск.</i>"
)

_SC_MENU_TEXT = (
    '<tg-emoji emoji-id="5778672437122045013">☁️</tg-emoji> <b>Скачать MP3</b>\n\n'
    '<tg-emoji emoji-id="6037397706505195857">🔍</tg-emoji> <b>Найти трек</b> — поиск по названию\n'
    '<tg-emoji emoji-id="6042011682497106307">🔗</tg-emoji> <b>По ссылке</b> — одиночный трек по ссылке SoundCloud / YouTube\n\n'
    '<i>Для плейлистов и альбомов используй раздел «Плейлист / Альбом по ссылке»</i>'
)

_SC_URL_TEXT = (
    '<tg-emoji emoji-id="6042011682497106307">🔗</tg-emoji> <b>Скачать трек по ссылке</b>\n\n'
    'Поддерживаются одиночные треки:\n'
    '• <b>SoundCloud</b> — ссылка на трек\n'
    '• <b>YouTube</b> — ссылка на видео\n\n'
    '<i>Для плейлистов и альбомов используй раздел «Плейлист / Альбом по ссылке».</i>\n\n'
    'Отправь ссылку:'
)

_SC_URL_PLAYLIST_TEXT = (
    '<tg-emoji emoji-id="6042011682497106307">🔗</tg-emoji> <b>Плейлист или альбом по ссылке</b>\n\n'
    'Поддерживаются:\n'
    '• <b>SoundCloud</b> — трек, плейлист или альбом\n'
    '• <b>YouTube</b> — трек или плейлист\n\n'
    'Отправь ссылку:'
)

_YT_PLAYLIST_TEXT = (
    '🎬 <b>YouTube — плейлист по ссылке</b>\n\n'
    'Поддерживаются:\n'
    '• <code>youtube.com/playlist?list=...</code>\n'
    '• <code>music.youtube.com/playlist?list=...</code>\n'
    '• Ссылки на отдельные треки тоже работают\n\n'
    'Отправь ссылку:'
)

_YMS_INPUT_TEXT = (
    '<tg-emoji emoji-id="6042011682497106307">🔗</tg-emoji> <b>Отправь ссылку на плейлист или альбом</b>\n\n'
    '<b>Поддерживаемые форматы:</b>\n'
    '• <code>music.yandex.ru/album/НОМЕР</code>\n'
    '• <code>music.yandex.ru/users/ИМЯ/playlists/НОМЕР</code>\n'
    '• <code>music.yandex.ru/playlists/lk.UUID</code> (кнопка «Поделиться»)\n\n'
    '<b>Или embed-код плейлиста из приложения:</b>\n'
    '1. Открой плейлист → <b>···</b> → «Поделиться»\n'
    '2. Выбери <b>«HTML-код для встраивания»</b> и отправь сюда'
)

_SPOTIFY_MENU_TEXT = (
    "🎵 <b>Spotify</b>\n\n"
    "🔗 <b>Плейлист по ссылке</b> — вставь ссылку на любой публичный плейлист\n"
    "❤️ <b>Мои лайки</b> — экспорт или скачивание сохранённых треков"
)

_SPOTIFY_PLAYLIST_TEXT = (
    "🔗 Отправь ссылку на плейлист или альбом Spotify:\n\n"
    "<i>Плейлист: https://open.spotify.com/playlist/37i9dQZF1DX...</i>\n"
    "<i>Альбом: https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy...</i>"
)

_SPOTIFY_AUTH_TEXT = (
    "❤️ <b>Авторизация Spotify</b>\n\n"
    "1. Нажми кнопку <b>«Войти через Spotify»</b> ниже\n"
    "2. Войди в аккаунт и разреши доступ\n"
    "3. Вернись в Telegram — бот автоматически получит доступ и загрузит лайки"
)

_START_TEXT = (
    "👋 Привет! Я помогу скачать музыку в MP3 с чистыми тегами и обложками, "
    "выгрузить плейлисты или сменить метаданные трека.\n\n"
    "<b>Как пользоваться без меню:</b>\n"
    "• Напиши название трека (например: <i>lil peep - castles</i>) - поиск пойдет "
    "по нескольким площадкам и вернет лучшее совпадение.\n"
    "• Пришли любую ссылку - скачаю трек или открою меню загрузки плейлиста/альбома.\n\n"
    "<i>Поддерживаются без авторизации: Spotify, Apple Music, Deezer, YouTube, SoundCloud, "
    "Bandcamp, Audiomack и одиночные треки с Yandex Music.</i>"
)
_ym_library_tokens: dict[int, str] = {}

_FAQ_TEXT = (
    "<b>Что умеет бот</b>\n"
    "Здесь можно найти и скачать песню или плейлист в MP3, выгрузить список треков "
    "или поправить теги у своего файла.\n\n"
    "<b>Найти песню</b>\n"
    "Напиши в чат, что ищешь. Лучше всего указать исполнителя и название, "
    "например <code>lil peep - castles</code>. Если нужен ремикс, лайв или инструментал, "
    "добавь это к запросу.\n\n"
    "При уверенном совпадении бот сразу пришлёт аудио. Если есть несколько похожих записей, "
    "покажет варианты. Пришла другая песня или версия? Нажми <i>«Не тот трек?»</i> под аудио. "
    "Бот поищет ещё раз в SoundCloud и YouTube и соберёт до пяти вариантов в одном списке.\n\n"
    "<b>Скачать по ссылке</b>\n"
    "Принимаются ссылки на треки из <i>Spotify, Apple Music, Deezer, Yandex Music, "
    "SoundCloud, YouTube, Bandcamp и Audiomack</i>. Для одиночного трека вход в аккаунт не нужен. "
    "Если прислал обычное видео YouTube, нажми <i>«Скачать аудио»</i>.\n\n"
    "Ссылка на альбом или плейлист открывает карточку с двумя действиями. "
    "<i>«Скачать треки»</i> - загрузить весь список, выбрать отдельные песни или собрать ZIP. "
    "<i>«Экспорт списка»</i> - получить TXT или CSV. В обоих случаях можно отобрать песни по исполнителю. "
    "Для пакетной загрузки бот может попросить доступ, а большой список - отправить на подтверждение.\n\n"
    "<b>Личные плейлисты и лайки</b>\n"
    "Кнопка <i>«Личные плейлисты»</i> внизу этой справки открывает любимые треки и плейлисты "
    "Yandex Music, а также лайки Spotify. Для личной библиотеки нужно войти в свой аккаунт. "
    "Если Yandex Music просит вход для конкретной ссылки, бот после входа продолжит с этой же ссылки.\n\n"
    "<b>Теги, плеер и поиск в других чатах</b>\n"
    "Пришли аудиофайл, если хочешь поменять название, исполнителя или обложку. "
    "Плеер открывается через кнопку Telegram, импорт своих файлов запускается из плеера.\n\n"
    "Чтобы отправить песню в другой чат, набери <i>@FvckCensxrship_bot</i> и название. "
    "Там доступны треки, которые уже скачивались через бота. Если нужного нет в выдаче, "
    "можно перейти в бота с тем же запросом.\n\n"
    "Твоя статистика - /mystats. Если что-то сломалось, нажми <i>«Написать администрации»</i> "
    "и приложи ссылку или запрос, на котором это произошло."
)

_BATCH_ACCESS_TEXT = (
    "🔒 <b>Скачивание плейлистов — функция с ограниченным доступом.</b>\n\n"
    "Она бесплатна, но нуждается в ручной модерации. Отправь запрос администрации, "
    "и она очень быстро его рассмотрит."
)

_BATCH_ACCESS_PENDING_TEXT = (
    "⏳ <b>Запрос уже отправлен.</b>\n\n"
    "Ожидай — администратор рассмотрит его в ближайшее время."
)

_RE_IFRAME_PLAYLIST = re.compile(
    r'music\.yandex\.(ru|com)/iframe/playlist/([^/"?\s]+)/(\d+)'
)

# ── Helper functions ──────────────────────────────────────────────────────────

def _parse_ym_share(text: str) -> str | None:
    """Extract a normalised YM playlist URL from iframe embed code or raw link."""
    iframe_match = _RE_IFRAME_PLAYLIST.search(text)
    if iframe_match:
        user = iframe_match.group(2)
        kind = iframe_match.group(3)
        return f"users/{user}/playlists/{kind}"

    text = text.strip()
    for prefix in ("https://", "http://"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break

    for domain in ("music.yandex.ru/", "music.yandex.com/"):
        if text.startswith(domain):
            path = text[len(domain):]
            path = path.split("?")[0].split("#")[0]
            if (path.startswith("users/")
                    or path.startswith("playlists/lk.")
                    or path.startswith("album/")):
                return path
    return None


def _make_cache_key(artist: str, title: str) -> str:
    """Normalised lookup key for the track_cache table."""
    s = f"{artist} {title}".lower()
    return re.sub(r'[^\w\s]', '', s).strip()


def _progress_bar(current: int, total: int, width: int = 10) -> str:
    """Return a text progress bar, e.g. '████░░░░░░ 4/10'."""
    filled = round(width * current / total) if total else 0
    return f"{'█' * filled}{'░' * (width - filled)} {current}/{total}"


def _filter_by_artist(tracks: list[dict], query: str, threshold: int = 70) -> list[dict]:
    """Return tracks where any of the comma-separated artists fuzzy-matches query."""
    q = query.strip().lower()
    matched = []
    for t in tracks:
        artists = [a.strip().lower() for a in t.get("artist", "").split(",")]
        if any(fuzz.partial_ratio(q, a) >= threshold for a in artists):
            matched.append(t)
    return matched


def _get_user_info(event: Message | CallbackQuery) -> tuple[int, str | None]:
    user = event.from_user
    return user.id, (user.username or None) if user else (0, None)


async def notify_admin_sc_error(bot, user_id: int, username: str | None, context: str) -> None:
    """Send admin a one-line SC error alert with a disable-toggle button.

    Fires at most once per _SC_ERROR_NOTIFY_COOLDOWN seconds to avoid flooding.
    """
    global _sc_error_last_notified
    if settings.ADMIN_ID == 0:
        return
    now = time.monotonic()
    if now - _sc_error_last_notified < _SC_ERROR_NOTIFY_COOLDOWN:
        return
    _sc_error_last_notified = now

    name = f"@{username}" if username else f"#{user_id}"
    status = "включено" if sc_downloads_enabled else "уже выключено"
    text = (
        f"⚠️ <b>SC: ошибки при скачивании</b>\n\n"
        f"👤 {name} (<code>{user_id}</code>)\n"
        f"📋 {context}\n\n"
        f"Текущее состояние SC: <b>{status}</b>\n"
        f"Если IP заблокирован — выключи SC для пользователей."
    )
    if sc_downloads_enabled:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔇 Выключить SC для пользователей", callback_data="admin:sc_disable"),
        ]])
    else:
        kb = None
    try:
        await bot.send_message(settings.ADMIN_ID, text, parse_mode="HTML", reply_markup=kb)
    except Exception as exc:
        log.warning("Failed to notify admin about SC error: %s", exc)


async def request_batch_start_approval(
    bot, user_id: int, username: str | None, track_count: int, request_id: str,
) -> None:
    """Ask the admin to approve/deny starting a large batch download.

    Fired when a playlist's track count reaches settings.SC_BATCH_APPROVAL_THRESHOLD —
    a single big playlist is what exhausts every proxy and bans the server's IP
    for all users, so a human has to sign off before it can run.
    """
    if not settings.ADMIN_ID:
        return
    name = f"@{username}" if username else f"#{user_id}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Разрешить", callback_data=f"batch_start:approve:{user_id}:{request_id}"),
        InlineKeyboardButton(text="🚫 Отклонить", callback_data=f"batch_start:deny:{user_id}:{request_id}"),
    ]])
    try:
        await bot.send_message(
            settings.ADMIN_ID,
            f"❓ <b>Запрос на большую загрузку</b>\n\n"
            f"👤 {name} (<code>{user_id}</code>)\n"
            f"🎵 Треков: <b>{track_count}</b>\n\n"
            f"Большой плейлист может исчерпать прокси и забанить SC для всех "
            f"пользователей. Разрешить скачивание?",
            parse_mode="HTML",
            reply_markup=kb,
        )
    except Exception as exc:
        log.warning("Failed to send batch approval request: %s", exc)


def get_network_status() -> dict:
    """Return current SC/YT network routing status for display in dashboard / admin."""
    on_proxy = _sc_proxy_index >= 0
    active_proxy = _sc_proxies[_sc_proxy_index] if on_proxy and _sc_proxy_index < len(_sc_proxies) else None
    recovery_running = bool(_recovery_task and not _recovery_task.done())

    next_check_in: int | None = None
    if recovery_running:
        ref = _last_recovery_check_at or _recovery_started_at
        if ref is not None:
            next_check_in = max(0, int(ref + MAIN_IP_CHECK_INTERVAL_SEC - time.time()))

    yt_on_proxy = _yt_proxy_index >= 0
    yt_active_proxy = _sc_proxies[_yt_proxy_index] if yt_on_proxy and _yt_proxy_index < len(_sc_proxies) else None

    return {
        "on_proxy": on_proxy,
        "main_ip": get_server_ip_label(),
        "active_proxy": mask_proxy_url(active_proxy) if active_proxy else None,
        "recovery_running": recovery_running,
        "next_check_in": next_check_in,
        "check_interval": MAIN_IP_CHECK_INTERVAL_SEC,
        "yt_on_proxy": yt_on_proxy,
        "yt_active_proxy": mask_proxy_url(yt_active_proxy) if yt_active_proxy else None,
    }


async def _recovery_check_loop(bot) -> None:
    """Periodically probe main IP and switch back when it's no longer banned."""
    global _sc_proxy_index, _last_recovery_check_at
    from core import sc_downloader

    while True:
        await asyncio.sleep(MAIN_IP_CHECK_INTERVAL_SEC)

        if _sc_proxy_index == -1:
            break  # already on main IP (e.g. all proxies exhausted or manual reset)

        _last_recovery_check_at = time.time()
        log.info("SC main IP recovery check: probing…")
        try:
            ok = await sc_downloader.check_main_ip()
        except Exception as exc:
            log.warning("SC main IP recovery check error: %s", exc)
            continue

        if not ok:
            log.info("SC main IP recovery check: still banned, staying on proxy")
            continue

        async with _sc_proxy_rotate_lock:
            if _sc_proxy_index == -1:
                break  # switched back by someone else while we were probing
            old_proxy = _sc_proxies[_sc_proxy_index] if 0 <= _sc_proxy_index < len(_sc_proxies) else "unknown"
            _sc_proxy_index = -1
            sc_downloader.set_active_proxy("")
            asyncio.create_task(db.set_proxy_state("sc", None))
            log.info("SC main IP recovery: main IP unblocked, switched back from %s", mask_proxy_url(old_proxy))

        if settings.ADMIN_ID:
            try:
                await bot.send_message(
                    settings.ADMIN_ID,
                    f"✅ <b>SC: основной IP разблокирован</b>\n\n"
                    f"Прокси <code>{mask_proxy_url(old_proxy)}</code> больше не нужен.\n"
                    f"Возвращаюсь на основной IP сервера.",
                    parse_mode="HTML",
                )
            except Exception as exc:
                log.warning("Failed to notify admin (main IP recovery): %s", exc)
        break


def _start_recovery_check(bot) -> None:
    """Start the main IP recovery background task if not already running."""
    global _recovery_task, _recovery_started_at, _last_recovery_check_at
    if _recovery_task and not _recovery_task.done():
        return
    _recovery_started_at = time.time()
    _last_recovery_check_at = None
    _recovery_task = asyncio.create_task(_recovery_check_loop(bot))
    log.info("SC main IP recovery check task started (interval=%ds)", MAIN_IP_CHECK_INTERVAL_SEC)


def cancel_recovery_check() -> None:
    """Cancel the main IP recovery task (call when returning to main IP manually)."""
    global _recovery_task, _recovery_started_at, _last_recovery_check_at
    if _recovery_task and not _recovery_task.done():
        _recovery_task.cancel()
        log.info("SC main IP recovery check task cancelled")
    _recovery_task = None
    _recovery_started_at = None
    _last_recovery_check_at = None


async def rotate_sc_proxy(bot) -> bool:
    """Switch to the next SC download proxy and notify admin.

    Returns True if switched to a new proxy, False if all proxies were exhausted
    and we reverted to the main IP.
    """
    global _sc_proxy_index, _sc_dead_until
    from core import sc_downloader

    async with _sc_proxy_rotate_lock:
        server_ip = get_server_ip_label()
        old_index = _sc_proxy_index

        if not _sc_proxies:
            # No proxies configured — nothing to rotate to, so this is an
            # immediate "exhaustion": open the breaker so the rest of a batch
            # doesn't re-notify admin on every single track.
            already_open = sc_circuit_open()
            _sc_dead_until = time.monotonic() + _CIRCUIT_COOLDOWN
            if settings.ADMIN_ID and not already_open:
                try:
                    await bot.send_message(
                        settings.ADMIN_ID,
                        f"⚠️ <b>SC: ошибка с {server_ip}</b>\n\n"
                        f"Прокси не настроены (<code>SC_PROXIES</code> пуст).\n"
                        f"Скачивание с SC может быть недоступно.\n\n"
                        f"Дальнейшие попытки приостановлены на {_CIRCUIT_COOLDOWN // 60} мин.",
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    log.warning("Failed to notify admin (no proxies): %s", exc)
            return False

        if old_index == -1:
            # Currently on main IP → switch to first proxy
            _sc_proxy_index = 0
            new_proxy = _sc_proxies[0]
            sc_downloader.set_active_proxy(new_proxy)
            asyncio.create_task(db.set_proxy_state("sc", new_proxy))
            log.warning("SC proxy rotation: main IP → proxy[0] = %s", mask_proxy_url(new_proxy))
            if settings.ADMIN_ID:
                try:
                    await bot.send_message(
                        settings.ADMIN_ID,
                        f"⚠️ <b>SC: скачивание с {server_ip} не удалось</b>\n\n"
                        f"Похоже на бан по IP. Подключаю прокси:\n"
                        f"<code>{mask_proxy_url(new_proxy)}</code>",
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    log.warning("Failed to notify admin (proxy switch): %s", exc)
            _start_recovery_check(bot)
            return True

        next_index = old_index + 1
        if next_index < len(_sc_proxies):
            # Switch to next proxy
            _sc_proxy_index = next_index
            old_proxy = _sc_proxies[old_index]
            new_proxy = _sc_proxies[next_index]
            sc_downloader.set_active_proxy(new_proxy)
            asyncio.create_task(db.set_proxy_state("sc", new_proxy))
            log.warning("SC proxy rotation: proxy[%d] → proxy[%d] = %s", old_index, next_index, mask_proxy_url(new_proxy))
            if settings.ADMIN_ID:
                try:
                    await bot.send_message(
                        settings.ADMIN_ID,
                        f"⚠️ <b>SC: прокси перестал работать</b>\n\n"
                        f"<code>{mask_proxy_url(old_proxy)}</code> — ошибка (бан?)\n\n"
                        f"Переключаю на следующее прокси:\n"
                        f"<code>{mask_proxy_url(new_proxy)}</code>",
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    log.warning("Failed to notify admin (next proxy): %s", exc)
            return True
        else:
            # All proxies exhausted — revert to main IP and open the breaker so
            # the remaining tracks in this batch fast-fail instead of replaying
            # the whole rotation (and re-notifying admin) one more time each.
            _sc_proxy_index = -1
            old_proxy = _sc_proxies[old_index]
            sc_downloader.set_active_proxy("")
            asyncio.create_task(db.set_proxy_state("sc", None))
            log.warning("SC proxy rotation: all proxies exhausted, reverting to main IP")
            already_open = sc_circuit_open()
            _sc_dead_until = time.monotonic() + _CIRCUIT_COOLDOWN
            if settings.ADMIN_ID and not already_open:
                try:
                    await bot.send_message(
                        settings.ADMIN_ID,
                        f"🔴 <b>SC: все прокси исчерпаны</b>\n\n"
                        f"<code>{mask_proxy_url(old_proxy)}</code> — тоже не работает.\n\n"
                        f"Возвращаюсь к {server_ip}.\n"
                        f"Скачивание с SC может быть недоступно.\n\n"
                        f"Дальнейшие попытки приостановлены на {_CIRCUIT_COOLDOWN // 60} мин, "
                        f"чтобы не спамить при батч-загрузках.",
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    log.warning("Failed to notify admin (proxies exhausted): %s", exc)
            cancel_recovery_check()
            return False


def _pick_next_yt_proxy(start_after: int) -> int | None:
    """Find next YT proxy index from _sc_proxies, preferring one SC isn't using.
    Returns None if all proxies are exhausted (past the end of the list).
    """
    n = len(_sc_proxies)
    candidates = list(range(start_after + 1, n))
    if not candidates:
        return None
    # Prefer a proxy SC is not currently using
    non_sc = [i for i in candidates if i != _sc_proxy_index]
    return non_sc[0] if non_sc else candidates[0]


async def rotate_yt_proxy(bot) -> bool:
    """Switch YT to the next proxy, preferring one not used by SC.

    Returns True if switched to a new proxy, False if all proxies are exhausted.
    """
    global _yt_proxy_index, _yt_dead_until
    from core import sc_downloader

    async with _yt_proxy_rotate_lock:
        if not _sc_proxies:
            already_open = yt_circuit_open()
            _yt_dead_until = time.monotonic() + _CIRCUIT_COOLDOWN
            if settings.ADMIN_ID and not already_open:
                try:
                    await bot.send_message(
                        settings.ADMIN_ID,
                        "⚠️ <b>YouTube: ошибка скачивания</b>\n\n"
                        "Прокси не настроены — подключить новый IP для YT невозможно.\n\n"
                        f"Дальнейшие попытки приостановлены на {_CIRCUIT_COOLDOWN // 60} мин.",
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    log.warning("Failed to notify admin (YT no proxies): %s", exc)
            return False

        old_index = _yt_proxy_index
        next_idx = _pick_next_yt_proxy(old_index)

        if next_idx is None:
            _yt_proxy_index = -1
            sc_downloader.set_yt_active_proxy("")
            asyncio.create_task(db.set_proxy_state("yt", None))
            log.warning("YT proxy rotation: all proxies exhausted, reverting to main IP")
            already_open = yt_circuit_open()
            _yt_dead_until = time.monotonic() + _CIRCUIT_COOLDOWN
            if settings.ADMIN_ID and not already_open:
                try:
                    await bot.send_message(
                        settings.ADMIN_ID,
                        "🔴 <b>YouTube: все прокси исчерпаны</b>\n\n"
                        f"Возвращаюсь к {get_server_ip_label()} для YT.\n\n"
                        f"Дальнейшие попытки приостановлены на {_CIRCUIT_COOLDOWN // 60} мин, "
                        f"чтобы не спамить при батч-загрузках.",
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    log.warning("Failed to notify admin (YT proxies exhausted): %s", exc)
            return False

        _yt_proxy_index = next_idx
        new_proxy = _sc_proxies[next_idx]
        sc_downloader.set_yt_active_proxy(new_proxy)
        asyncio.create_task(db.set_proxy_state("yt", new_proxy))

        sc_same = (next_idx == _sc_proxy_index)
        sc_note = " (тот же прокси что и SC — свободных не осталось)" if sc_same else ""
        log.warning("YT proxy rotation: main IP → proxy[%d] = %s%s", next_idx, mask_proxy_url(new_proxy),
                    " [shared with SC]" if sc_same else "")

        if settings.ADMIN_ID:
            try:
                if old_index == -1:
                    await bot.send_message(
                        settings.ADMIN_ID,
                        f"⚠️ <b>YouTube: подключаю прокси</b>\n\n"
                        f"<code>{mask_proxy_url(new_proxy)}</code>{sc_note}",
                        parse_mode="HTML",
                    )
                else:
                    old_proxy = _sc_proxies[old_index] if 0 <= old_index < len(_sc_proxies) else "unknown"
                    await bot.send_message(
                        settings.ADMIN_ID,
                        f"⚠️ <b>YouTube: прокси сменился</b>\n\n"
                        f"<code>{mask_proxy_url(old_proxy)}</code> → <code>{mask_proxy_url(new_proxy)}</code>{sc_note}",
                        parse_mode="HTML",
                    )
            except Exception as exc:
                log.warning("Failed to notify admin (YT proxy switch): %s", exc)

        return True


async def download_with_proxy_rotation(
    url: str, user_id: int, bot, *, skip_cover: bool = False,
) -> tuple[str, dict]:
    """Download from SC with automatic proxy rotation on IP ban errors.

    Tries the current proxy/IP first. On SCBanError rotates to the next proxy
    and retries. If all proxies are exhausted, raises the last SCBanError.
    """
    from core import sc_downloader
    from core.sc_downloader import SCBanError

    if sc_circuit_open():
        raise SCBanError("SC circuit breaker active — all proxies recently exhausted")

    # max attempts = initial + one per proxy (rotation eventually returns False)
    max_attempts = len(_sc_proxies) + 2
    rotated = False
    for attempt in range(max_attempts):
        try:
            result = await sc_downloader.download(url, user_id, skip_cover=skip_cover)
            if rotated:
                proxy_label = mask_proxy_url(sc_downloader.get_active_proxy() or get_server_ip_label())
                await _notify_proxy_result(bot, proxy_label, success=True,
                                           detail="Скачивание прошло успешно.")
            return result
        except SCBanError:
            rotated = True
            had_more = await rotate_sc_proxy(bot)
            if not had_more:
                raise  # all proxies tried, nothing left
        except Exception:
            raise  # non-ban errors propagate immediately
    # Should not be reached, but satisfy type-checker
    return await sc_downloader.download(url, user_id, skip_cover=skip_cover)


async def download_yt_with_proxy_rotation(
    url: str, user_id: int, bot, on_geo_block=None, *, skip_cover: bool = False,
) -> tuple[str, dict]:
    """Download from YouTube with automatic proxy rotation on ban errors.

    Uses _yt_proxy_index independently from SC. Smart allocation prefers
    a proxy not already used by SC when both need one simultaneously.
    on_geo_block: optional async callable called once when a geo-block is first detected.
    """
    from core import sc_downloader
    from core.sc_downloader import SCBanError, GeoBlockError

    if yt_circuit_open():
        raise SCBanError("YT circuit breaker active — all proxies recently exhausted")

    max_attempts = len(_sc_proxies) + 2
    rotated = False
    for attempt in range(max_attempts):
        try:
            result = await sc_downloader.download(url, user_id, skip_cover=skip_cover)
            if rotated:
                proxy_label = mask_proxy_url(sc_downloader.get_yt_active_proxy() or get_server_ip_label())
                if settings.ADMIN_ID:
                    try:
                        await bot.send_message(
                            settings.ADMIN_ID,
                            f"✅ <b>YouTube: прокси работает</b>\n\n"
                            f"<code>{proxy_label}</code> — скачивание прошло успешно.",
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass
            if rotated:
                reset_yt_proxy()
            return result
        except SCBanError as exc:
            if not rotated and isinstance(exc, GeoBlockError) and on_geo_block:
                try:
                    await on_geo_block()
                except Exception:
                    pass
            rotated = True
            had_more = await rotate_yt_proxy(bot)
            if not had_more:
                reset_yt_proxy()
                raise
        except Exception:
            raise
    result = await sc_downloader.download(url, user_id, skip_cover=skip_cover)
    if rotated:
        reset_yt_proxy()
    return result


async def extract_yt_url_info_with_proxy_rotation(url: str, bot, on_geo_block=None) -> dict:
    """Extract URL info from YouTube with proxy rotation on geo/ban errors.

    on_geo_block: optional async callable called once when a geo-block is first detected.
    """
    from core import sc_downloader
    from core.sc_downloader import SCBanError, GeoBlockError

    if yt_circuit_open():
        raise SCBanError("YT circuit breaker active — all proxies recently exhausted")

    max_attempts = len(_sc_proxies) + 2
    rotated = False
    for attempt in range(max_attempts):
        try:
            return await sc_downloader.extract_url_info(url)
        except SCBanError as exc:
            if not rotated and isinstance(exc, GeoBlockError) and on_geo_block:
                try:
                    await on_geo_block()
                except Exception:
                    pass
            rotated = True
            had_more = await rotate_yt_proxy(bot)
            if not had_more:
                raise
        except Exception:
            raise
    return await sc_downloader.extract_url_info(url)


def reset_yt_proxy() -> None:
    """Reset YT to direct IP after a per-download proxy use."""
    global _yt_proxy_index
    from core import sc_downloader
    _yt_proxy_index = -1
    sc_downloader.set_yt_active_proxy("")


async def _notify_proxy_result(bot, proxy_label: str, success: bool, detail: str = "") -> None:
    """Send admin notification about proxy connection result after rotation."""
    if not settings.ADMIN_ID:
        return
    if success:
        text = (
            f"✅ <b>SC: прокси работает</b>\n\n"
            f"Прокси <code>{proxy_label}</code> подключён успешно.\n"
            + (f"{detail}" if detail else "")
        )
    else:
        text = (
            f"❌ <b>SC: прокси тоже не помог</b>\n\n"
            f"Прокси <code>{proxy_label}</code> подключён, но SC всё равно не отвечает.\n"
            + (f"{detail}" if detail else "")
        )
    try:
        await bot.send_message(settings.ADMIN_ID, text, parse_mode="HTML")
    except Exception as exc:
        log.warning("Failed to send proxy result notification: %s", exc)


async def search_with_proxy_rotation(query: str, max_results: int, bot) -> list:
    """Search SC with automatic proxy rotation on IP ban errors.

    Tries the current proxy/IP first. On SCBanError or empty result after rotation,
    switches to the next proxy and retries. If all proxies are exhausted, returns [].
    Sends admin notification on success or when all proxies are exhausted.
    """
    from core import sc_downloader
    from core.sc_downloader import SCBanError

    if sc_circuit_open():
        raise SCBanError("SC circuit breaker active — all proxies recently exhausted")

    max_attempts = len(_sc_proxies) + 2
    rotated = False
    for attempt in range(max_attempts):
        try:
            results = await sc_downloader.search(query, max_results)
        except SCBanError:
            rotated = True
            had_more = await rotate_sc_proxy(bot)
            if not had_more:
                raise
            continue
        except Exception:
            raise

        if results:
            if rotated:
                proxy_label = sc_downloader.get_active_proxy() or get_server_ip_label()
                await _notify_proxy_result(bot, proxy_label, success=True,
                                           detail=f"Поиск вернул {len(results)} результатов.")
            return results

        # Empty results
        if not rotated:
            return []  # genuinely no results, no IP issue

        # Rotated but proxy also returned empty — likely blocked too, try next proxy
        had_more = await rotate_sc_proxy(bot)
        if not had_more:
            proxy_label = sc_downloader.get_active_proxy() or get_server_ip_label()
            await _notify_proxy_result(bot, proxy_label, success=False,
                                       detail="Все прокси проверены — результатов нет.")
            return []
        # else: continue loop with next proxy

    return []


async def log_track_sent(
    user_id: int,
    file_id: str,
    artist: str = '',
    title: str = '',
    source: str = '',
    duration: int | None = None,
    thumb_id: str | None = None,
    *,
    message_id: int | None = None,
    object_key: str | None = None,
) -> None:
    """Fire-and-forget: save sent track to user history for Mini App player."""
    try:
        await db.save_track_to_history(
            user_id, file_id, artist, title, source, duration, thumb_id,
            message_id=message_id, object_key=object_key,
        )
    except Exception as e:
        log.warning("log_track_sent failed: %s", e)


async def _show_batch_access_page(call: CallbackQuery, back_cb: str, use_answer: bool = False) -> None:
    """Show access request page or 'already pending' page depending on user's request status.

    use_answer=True sends a new message instead of editing (needed for document/caption messages).
    """
    from bot.keyboards import batch_access_request_keyboard, batch_access_pending_keyboard

    has_pending = await db.get_pending_request(call.from_user.id) is not None

    text = _BATCH_ACCESS_PENDING_TEXT if has_pending else _BATCH_ACCESS_TEXT
    kb = batch_access_pending_keyboard(back_cb) if has_pending else batch_access_request_keyboard(back_cb)

    if use_answer:
        msg = await call.message.answer(text, parse_mode="HTML", reply_markup=kb)
        set_active_msg(call.from_user.id, msg.message_id)
    else:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
