"""Application entrypoint: wires Telegram Bot, Dispatcher, HTTP server, and background jobs."""
from __future__ import annotations

import asyncio
import logging
import signal
import time

from aiohttp import web as aiohttp_web
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import PRODUCTION, TelegramAPIServer
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import BotCommand
from aiogram.webhook.aiohttp_server import SimpleRequestHandler

from bot.handlers import router
from bot.handlers.common import _pending_spotify_codes, detect_and_store_server_ip
from bot.handlers.import_router import _api_player_import_start
from bot.middleware import (
    BanMiddleware,
    CallbackAnswerMiddleware,
    DeduplicateUpdateMiddleware,
    StaleButtonMiddleware,
    ThrottlingMiddleware,
)
from config import settings
from utils import db
from web.background import (
    _audio_gc_task,
    _bg_tasks,
    _check_sc_cookies_task,
    _daily_digest_task,
    _spawn_bg_task,
    cancel_all_bg_tasks,
)
from web.dashboard import (
    _DASHBOARD_DIR,
    _api_bans_add,
    _api_bans_delete,
    _api_bans_get,
    _api_batch_live,
    _api_batch_requests_get,
    _api_batch_requests_resolve,
    _api_batch_wl_add,
    _api_batch_wl_delete,
    _api_batch_wl_get,
    _api_cache,
    _api_chart,
    _api_cookies_get,
    _api_cookies_post,
    _api_events,
    _api_renames,
    _api_stats,
    _api_system,
    _api_users,
    _dashboard_handler,
    _dashboard_login_get,
    _dashboard_login_post,
    _dashboard_logout,
    _health,
    _json_cookies_to_netscape,
    _make_spotify_callback,
    _ws_handler,
    register_dashboard_routes,
    set_startup_time,
)
from web.http_client import setup_http_client
from web.player import (
    _MINIAPP_DIR,
    _api_player_delete,
    _api_player_favorite_add,
    _api_player_favorite_remove,
    _api_player_playlist_tracks_add,
    _api_player_playlist_tracks_remove,
    _api_player_playlists_create,
    _api_player_playlists_delete,
    _api_player_playlists_get,
    _api_player_playlists_rename,
    _api_player_session,
    _api_player_tracks,
    _api_player_update_meta,
    _miniapp_asset,
    _miniapp_handler,
    register_player_routes,
)
from web.proxies import (
    _api_network_status,
    _api_proxies_add,
    _api_proxies_delete,
    _api_proxies_get,
    _api_proxies_test,
    _init_sc_proxies,
    _normalize_proxy_url,
    _proxy_short_label,
    _test_proxy_url,
    register_proxy_routes,
)
from web.security import (
    check_csrf as _check_csrf,
    get_client_ip as _get_client_ip,
    mask_proxy_url as _mask_proxy_url,
    security_headers_middleware,
    validate_tg_init_data as _validate_tg_init_data,
)
from web.streaming import (
    _api_player_stream,
    _api_player_thumb,
    _bg_upload_to_minio,
    _mime_from_path,
    _minio_uploading,
    _proxy_stream_headers,
    parse_byte_range,
)

log = logging.getLogger(__name__)


def _build_storage() -> RedisStorage:
    """Connect to Redis for FSM storage. Raises on failure — no silent fallback."""
    import redis as redis_sync
    r = redis_sync.from_url(settings.REDIS_URL, socket_connect_timeout=2)
    r.ping()
    r.close()
    storage = RedisStorage.from_url(settings.REDIS_URL)
    log.info("FSM storage: Redis (%s)", settings.REDIS_URL)
    return storage


def _validate_webhook_config() -> None:
    if settings.WEBHOOK_URL and not settings.WEBHOOK_SECRET.strip():
        raise RuntimeError("WEBHOOK_SECRET must be set when WEBHOOK_URL is enabled")


def build_web_app(bot: Bot, redis, storage) -> aiohttp_web.Application:
    web_app = aiohttp_web.Application(
        middlewares=[security_headers_middleware],
        client_max_size=8 * 1024 * 1024,
    )
    web_app["bot"] = bot
    web_app["redis"] = redis
    web_app["storage"] = storage
    setup_http_client(web_app)

    if settings.SPOTIFY_CLIENT_ID and settings.SPOTIFY_CALLBACK_PORT:
        web_app.router.add_get("/spotify/callback", _make_spotify_callback(bot))
        log.info("Spotify OAuth callback registered at /spotify/callback")

    web_app.router.add_get("/health", _health)

    if settings.DASHBOARD_TOKEN:
        register_dashboard_routes(web_app)
        register_proxy_routes(web_app)
        log.info("Dashboard registered at /dashboard")

    register_player_routes(web_app)
    log.info("Mini App player registered at /player")
    return web_app


async def main() -> None:
    set_startup_time(time.time())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    _validate_webhook_config()

    if settings.POSTGRES_URL:
        try:
            await db.init_pool(settings.POSTGRES_URL)
        except Exception as e:
            log.error("Failed to connect to PostgreSQL: %s — event logging will be unavailable", e)
    else:
        log.warning("POSTGRES_URL not set — event logging disabled")

    session = AiohttpSession(
        api=TelegramAPIServer.from_base(settings.LOCAL_API_URL, is_local=True) if settings.LOCAL_API_URL else PRODUCTION,
        proxy=settings.SC_PROXY or None,
        timeout=600,
    )
    bot = Bot(token=settings.BOT_TOKEN, session=session)
    dp = Dispatcher(storage=_build_storage())
    dp.update.outer_middleware(DeduplicateUpdateMiddleware(settings.REDIS_URL))
    dp.message.middleware(BanMiddleware())
    dp.callback_query.middleware(BanMiddleware())
    dp.message.middleware(ThrottlingMiddleware(rate_limit=0.7))
    dp.callback_query.middleware(ThrottlingMiddleware(rate_limit=0.7))
    dp.callback_query.middleware(StaleButtonMiddleware())
    dp.callback_query.middleware(CallbackAnswerMiddleware())
    dp.include_router(router)

    await bot.set_my_commands([
        BotCommand(command="start", description="Как пользоваться без меню"),
        BotCommand(command="faq", description="FAQ и обратная связь"),
        BotCommand(command="mystats", description="Моя статистика"),
    ])

    import redis.asyncio as aioredis
    _redis = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    await _init_sc_proxies(_redis)

    from utils import s3 as _s3_startup
    await _s3_startup.setup()

    runner: aiohttp_web.AppRunner | None = None
    need_server = bool(
        (settings.SPOTIFY_CLIENT_ID and settings.SPOTIFY_CALLBACK_PORT)
        or settings.WEBHOOK_URL
        or settings.DASHBOARD_TOKEN
    )
    if need_server:
        web_app = build_web_app(bot, _redis, dp.storage)

        if settings.WEBHOOK_URL:
            webhook_path = "/bot/webhook"

            async def _set_webhook_with_retry() -> None:
                wh_url = f"{settings.WEBHOOK_URL.rstrip('/')}{webhook_path}"
                for attempt in range(12):
                    try:
                        await bot.set_webhook(
                            url=wh_url,
                            secret_token=settings.WEBHOOK_SECRET,
                            allowed_updates=["message", "callback_query", "inline_query", "chosen_inline_result"],
                            drop_pending_updates=False,
                        )
                        log.info("Webhook set: %s (attempt %d)", wh_url, attempt + 1)
                        return
                    except Exception as _err:
                        log.warning("set_webhook attempt %d failed: %s — retry in 15s", attempt + 1, _err)
                        await asyncio.sleep(15)
                log.error("set_webhook failed after 12 attempts — bot will not receive webhook updates")

            _spawn_bg_task(_set_webhook_with_retry())
            SimpleRequestHandler(
                dispatcher=dp,
                bot=bot,
                secret_token=settings.WEBHOOK_SECRET,
            ).register(web_app, path=webhook_path)
            log.info("Webhook mode: %s%s", settings.WEBHOOK_URL, webhook_path)

        runner = aiohttp_web.AppRunner(web_app)
        await runner.setup()
        site = aiohttp_web.TCPSite(runner, "127.0.0.1", settings.SPOTIFY_CALLBACK_PORT)
        await site.start()
        log.info("HTTP server started on 127.0.0.1:%d", settings.SPOTIFY_CALLBACK_PORT)

    await detect_and_store_server_ip()
    if db._pool:
        await db.cleanup_old_batch_live()
    _spawn_bg_task(_check_sc_cookies_task(bot))
    _spawn_bg_task(_daily_digest_task(bot))
    _spawn_bg_task(_audio_gc_task())
    log.info("Bot started")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass

    try:
        if settings.WEBHOOK_URL:
            await stop_event.wait()
        else:
            await dp.start_polling(
                bot,
                allowed_updates=["message", "callback_query", "inline_query", "chosen_inline_result"],
            )
    finally:
        log.info("Shutting down gracefully…")
        await cancel_all_bg_tasks()
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception as exc:
                log.warning("HTTP runner cleanup error: %s", exc)
        for closer in (bot.session.close, dp.storage.close, _redis.aclose, db.close_pool):
            try:
                await closer()
            except Exception as exc:
                log.warning("Shutdown cleanup error (%s): %s", closer, exc)
        log.info("Shutdown complete")


if __name__ == "__main__":
    asyncio.run(main())
