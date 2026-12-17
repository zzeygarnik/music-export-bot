"""Stage 1 production stability tests: temp files, DB queries, batch window, keyboards, streaming."""
from __future__ import annotations

import asyncio
import importlib
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("BOT_TOKEN", "123456:TEST_SECRET_BOT_TOKEN_DO_NOT_LEAK")
os.environ.setdefault("DASHBOARD_TOKEN", "super-secret-dashboard-token")
os.environ.setdefault("WEBHOOK_URL", "https://mus111cbot.duckdns.org")
os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")
os.environ.setdefault("ADMIN_ID", "999999")

from aiohttp import web as aiohttp_web
from aiohttp.test_utils import TestClient, TestServer
from botocore.exceptions import ClientError

import main as app_main
from bot import keyboards
from core import sc_downloader, vk_source
from core.resolver import TrackFetchResult
from utils import db
from web import security
from tests.test_stage1_security import make_init_data

sc_router = importlib.import_module("bot.handlers.sc_router")
sc_delivery = importlib.import_module("bot.handlers.sc.delivery")
sc_batch = importlib.import_module("bot.handlers.sc.batch")


class _FakeConn:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple]] = []
        self.fetched: list[tuple[str, tuple]] = []

    async def execute(self, sql: str, *args):
        self.executed.append((sql, args))

    async def fetch(self, sql: str, *args):
        self.fetched.append((sql, args))
        return []

    async def fetchrow(self, sql: str, *args):
        self.fetched.append((sql, args))
        return None


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class _Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


class StabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_download_uses_unique_tmp_names_and_cleans_up_on_error(self) -> None:
        seen_templates: list[str] = []

        def fake_download_sync(url: str, output_template: str):
            seen_templates.append(output_template)
            p = f"{output_template}.mp3"
            Path(p).parent.mkdir(parents=True, exist_ok=True)
            Path(p).write_bytes(b"ID3test")
            return "mp3", {"artist": "A", "title": "B", "duration": 120, "thumbnail_url": ""}

        # Same-second concurrent calls produce distinct filenames
        with patch.object(sc_downloader.time, "time", return_value=1700000000), \
             patch.object(sc_downloader, "_download_sync", side_effect=fake_download_sync), \
             patch.object(sc_downloader, "_fix_metadata_sync", side_effect=lambda p, m: m), \
             patch.object(sc_downloader, "_embed_cover_async", AsyncMock(return_value="")):
            (p1, _), (p2, _) = await asyncio.gather(
                sc_downloader.download("https://soundcloud.com/a/1", 77),
                sc_downloader.download("https://soundcloud.com/a/2", 77),
            )
            try:
                self.assertNotEqual(p1, p2)
                self.assertEqual(len(set(seen_templates)), 2)
            finally:
                for p in (p1, p2):
                    if os.path.exists(p):
                        os.remove(p)

        # Partial artifacts are cleaned up when post-download step raises
        created_part: list[str] = []

        def failing_download_sync(url: str, output_template: str):
            part = f"{output_template}.mp3.part"
            Path(part).parent.mkdir(parents=True, exist_ok=True)
            Path(part).write_bytes(b"partial")
            created_part.append(part)
            raise RuntimeError("network reset")

        with patch.object(sc_downloader, "_download_sync", side_effect=failing_download_sync), \
             patch.object(sc_downloader.asyncio, "sleep", AsyncMock()):
            with self.assertRaises(RuntimeError):
                await sc_downloader.download("https://soundcloud.com/a/fail", 77)
        self.assertTrue(created_part)
        for p in created_part:
            self.assertFalse(os.path.exists(p), f"Leaked temp artifact: {p}")

    def test_check_main_ip_sync_fails_closed_on_exception_or_empty(self) -> None:
        class _RaisingYDL:
            def __init__(self, opts):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def extract_info(self, *a, **kw):
                raise OSError("dns failure")

        class _EmptyYDL(_RaisingYDL):
            def extract_info(self, *a, **kw):
                return {"entries": [None]}

        class _OkYDL(_RaisingYDL):
            def extract_info(self, *a, **kw):
                return {"entries": [{"id": "1", "title": "ok"}]}

        with patch.dict("sys.modules", {"yt_dlp": SimpleNamespace(YoutubeDL=_RaisingYDL)}):
            self.assertFalse(sc_downloader._check_main_ip_sync())
        with patch.dict("sys.modules", {"yt_dlp": SimpleNamespace(YoutubeDL=_EmptyYDL)}):
            self.assertFalse(sc_downloader._check_main_ip_sync())
        with patch.dict("sys.modules", {"yt_dlp": SimpleNamespace(YoutubeDL=_OkYDL)}):
            self.assertTrue(sc_downloader._check_main_ip_sync())

    async def test_db_spotify_filter_sql_and_atomic_history_insert(self) -> None:
        conn = _FakeConn()
        with patch.object(db, "_pool", _FakePool(conn)):
            await db.get_events_dashboard(limit=15, source="spotify", offset=0)
            self.assertEqual(len(conn.fetched), 1)
            sql = conn.fetched[0][0]
            self.assertIn("('spotify_export')", sql)
            self.assertNotIn("('spotify_export',)", sql)

            await db.save_track_to_history(
                10, "fid_1", "Artist", "Title", "sc", 180, "th_1",
                message_id=999, object_key="md5key",
            )
            self.assertEqual(len(conn.executed), 1)
            ins_sql, ins_args = conn.executed[0]
            self.assertIn("message_id", ins_sql)
            self.assertIn("object_key", ins_sql)
            self.assertEqual(ins_args[-2:], (999, "md5key"))

    def test_zero_reply_markup_none_in_handlers(self) -> None:
        self.assertEqual(keyboards.EMPTY_KB.inline_keyboard, [])
        handlers_dir = Path(sc_router.__file__).parent
        offenders: list[str] = []
        pattern = re.compile(r"edit_(?:text|reply_markup|caption)\([^)]*reply_markup\s*=\s*None\b", re.DOTALL)
        for py_file in sorted(handlers_dir.rglob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            for m in pattern.finditer(text):
                line_no = text.count("\n", 0, m.start()) + 1
                offenders.append(f"{py_file.name}:{line_no}")
        self.assertEqual(offenders, [], f"Found edit_* with reply_markup=None sites: {offenders}")

    async def test_single_track_sends_and_uploads_concurrently_with_atomic_history(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
            tmp.write(b"fake mp3 bytes")
            tmp_path = tmp.name

        from aiogram.methods import SendAudio

        class _UnhashableSendAudio:
            """Mimics aiogram 3.x SendAudio (Pydantic TelegramMethod: awaitable, unhashable)."""
            __hash__ = None

            def __init__(self, result):
                self._result = result

            def __await__(self):
                async def _send():
                    return self._result
                return _send().__await__()

        self.assertIsNone(SendAudio.__hash__)

        sent_msg = SimpleNamespace(
            message_id=4321,
            audio=SimpleNamespace(file_id="tg_fid_123", duration=180, thumbnail=None),
        )
        send_calls: list[dict] = []

        def fake_answer_audio(**kwargs):
            send_calls.append(kwargs)
            return _UnhashableSendAudio(sent_msg)

        msg = SimpleNamespace(
            bot=SimpleNamespace(),
            chat=SimpleNamespace(id=55),
            edit_text=AsyncMock(),
            answer_audio=fake_answer_audio,
            delete=AsyncMock(),
        )
        state = SimpleNamespace(get_state=AsyncMock(return_value=None))
        result = sc_downloader.SCResult(
            url="https://soundcloud.com/a/b", title="Song", artist="Artist", duration=180,
        )

        log_calls: list[tuple] = []

        async def fake_log_track_sent(*args, **kwargs):
            log_calls.append((args, kwargs))

        with patch.object(sc_delivery, "get_cached_entry", AsyncMock(return_value=None)), \
             patch.object(sc_delivery, "download_with_proxy_rotation", AsyncMock(return_value=(tmp_path, {"artist": "Artist", "title": "Song", "duration": 180}))), \
             patch.object(sc_delivery._s3, "upload_if_needed", AsyncMock(return_value="s3_md5_key")), \
             patch.object(sc_delivery, "save_cached_file_id", AsyncMock()), \
             patch.object(sc_delivery, "remember_delivered_track", AsyncMock()), \
             patch.object(sc_delivery, "log_track_sent", side_effect=fake_log_track_sent), \
             patch.object(sc_delivery, "save_object_key", AsyncMock()) as mock_save_key, \
             patch.object(sc_delivery, "log_event", AsyncMock()):
            await sc_router._sc_download_and_send(msg, state, result, 55, return_to_menu=False, source="sc")
            await asyncio.sleep(0)  # let create_task(log_track_sent) run

        # File cleaned up; single atomic log_track_sent carried both message_id & object_key
        self.assertEqual(len(send_calls), 1)
        self.assertFalse(os.path.exists(tmp_path))
        mock_save_key.assert_not_awaited()
        self.assertEqual(len(log_calls), 1)
        self.assertEqual(log_calls[0][1]["message_id"], 4321)
        self.assertEqual(log_calls[0][1]["object_key"], "s3_md5_key")

    async def test_batch_prefetch_window_is_bounded_and_cleans_up_on_cancel(self) -> None:
        tracks = [{"artist": f"Art{i}", "title": f"Song{i}"} for i in range(12)]
        active = 0
        peak_active = 0
        created_tmp_files: list[str] = []

        async def fake_fetch(track, user_id, bot, *, dl_sem, skip_cache=False):
            nonlocal active, peak_active
            active += 1
            peak_active = max(peak_active, active)
            try:
                await asyncio.sleep(0.02)
                with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
                    f.write(b"x")
                    fpath = f.name
                created_tmp_files.append(fpath)
                return TrackFetchResult(
                    track=track, artist=track["artist"], title=track["title"],
                    cache_key=f"k:{track['title']}", path=fpath, meta={"duration": 100},
                    cached_file_id=None, provider="sc", source_url="https://soundcloud.com/x",
                    duration=100,
                )
            finally:
                active -= 1

        sent_count = 0

        async def fake_answer_audio(**kwargs):
            nonlocal sent_count
            sent_count += 1
            if sent_count == 2:
                sc_router._cancel_events[777].set()
            return SimpleNamespace(
                message_id=100 + sent_count,
                audio=SimpleNamespace(file_id=f"fid_{sent_count}", duration=100, thumbnail=None),
            )

        progress_msg = SimpleNamespace(
            message_id=10,
            bot=SimpleNamespace(),
            edit_text=AsyncMock(),
            answer=AsyncMock(),
            answer_audio=AsyncMock(side_effect=fake_answer_audio),
        )
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={"zip_mode": False}),
            get_state=AsyncMock(return_value=None),
            set_state=AsyncMock(),
        )

        with patch.object(sc_batch, "_fetch_track", side_effect=fake_fetch), \
             patch.object(sc_batch, "update_batch_live", AsyncMock()), \
             patch.object(sc_batch, "save_cached_file_id", AsyncMock()), \
             patch.object(sc_batch, "remember_delivered_track", AsyncMock()), \
             patch.object(sc_batch, "log_track_sent", AsyncMock()), \
             patch.object(sc_batch, "log_event", AsyncMock()), \
             patch.object(sc_batch, "_process_queue", AsyncMock()), \
             patch.object(sc_batch._s3, "upload_if_needed", AsyncMock(return_value="s3k")):
            await sc_router._run_batch_download(progress_msg, state, 777, "tester", tracks, 0)

        self.assertLessEqual(peak_active, sc_router._BATCH_PREFETCH)
        for p in created_tmp_files:
            self.assertFalse(os.path.exists(p), f"Unsent batch temp file leaked: {p}")

    async def test_minio_stream_closes_body_and_handles_invalid_range_without_telegram_fallback(self) -> None:
        security.player_media_limiter.clear()
        bot = SimpleNamespace(get_file=AsyncMock())
        app = aiohttp_web.Application()
        app["bot"] = bot
        app["redis"] = None
        app.router.add_get("/api/player/stream/{file_id}", app_main._api_player_stream)
        server = TestServer(app)
        client = TestClient(server)
        await client.start_server()
        try:
            init_ok = make_init_data(101, auth_date=int(__import__("time").time()))

            # 1) Normal stream closes boto3 Body
            closed = False

            class _FakeBody:
                def __init__(self):
                    self._chunks = [b"abc", b"def", b""]
                def read(self, n):
                    return self._chunks.pop(0)
                def close(self):
                    nonlocal closed
                    closed = True

            fake_s3_client = MagicMock()
            fake_s3_client.get_object.return_value = {
                "Body": _FakeBody(),
                "ContentLength": 6,
                "ContentType": "audio/mpeg",
            }
            with patch.object(app_main.db, "is_banned", AsyncMock(return_value=False)), \
                 patch.object(app_main.db, "user_owns_file", AsyncMock(return_value=True)), \
                 patch.object(app_main.db, "get_object_key", AsyncMock(return_value="k1")), \
                 patch("utils.s3._client", return_value=fake_s3_client):
                resp = await client.get("/api/player/stream/fid_ok", headers={"X-Tg-Init-Data": init_ok})
                self.assertEqual(resp.status, 200)
                self.assertEqual(await resp.read(), b"abcdef")
                for _ in range(20):
                    if closed:
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(closed, "boto3 streaming Body was not closed")
                bot.get_file.assert_not_awaited()

            # 2) InvalidRange returns 416 directly without falling back to Telegram
            err = ClientError(
                {"Error": {"Code": "InvalidRange"}, "ResponseMetadata": {"HTTPStatusCode": 416}},
                "GetObject",
            )
            fake_s3_client.get_object.side_effect = err
            with patch.object(app_main.db, "is_banned", AsyncMock(return_value=False)), \
                 patch.object(app_main.db, "user_owns_file", AsyncMock(return_value=True)), \
                 patch.object(app_main.db, "get_object_key", AsyncMock(return_value="k1")), \
                 patch("utils.s3._client", return_value=fake_s3_client):
                resp_416 = await client.get(
                    "/api/player/stream/fid_ok",
                    headers={"X-Tg-Init-Data": init_ok, "Range": "bytes=999999-"},
                )
                self.assertEqual(resp_416.status, 416)
                bot.get_file.assert_not_awaited()
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
