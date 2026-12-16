"""Stage 3 tests: scoring fix, Range/HEAD streaming, cookie auth, favorites/playlists, inline UX, GC, hygiene."""
from __future__ import annotations

import importlib
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "123456:TEST_SECRET_BOT_TOKEN_DO_NOT_LEAK")
os.environ.setdefault("DASHBOARD_TOKEN", "super-secret-dashboard-token")
os.environ.setdefault("WEBHOOK_URL", "https://mus111cbot.duckdns.org")
os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")
os.environ.setdefault("ADMIN_ID", "999999")

from aiohttp.test_utils import TestClient, TestServer

import main as app_main
from core.resolver import AudioProvider, TrackResolver, score_candidate
from core.sc_downloader import SCResult
from tests.test_stage1_security import FakeRedis, make_init_data
from utils import db
from web import background, security, streaming

inline_router = importlib.import_module("bot.handlers.inline_router")

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _DummyProvider(AudioProvider):
    def __init__(self, name: str, results: list[SCResult]) -> None:
        self.name = name
        self._results = results

    async def search(self, query: str, max_results: int = 5, *, bot=None) -> list[SCResult]:
        return list(self._results)

    async def download(self, url: str, user_id: int, *, bot=None, skip_cover: bool = False):
        raise NotImplementedError


class Stage3UnitTests(unittest.IsolatedAsyncioTestCase):
    def test_comma_multi_artist_scoring_prefers_studio_ytm(self) -> None:
        studio = SCResult(
            url="https://music.youtube.com/watch?v=studio1",
            title="castles",
            artist="Lil Peep, Lil Tracy",
            duration=145,
        )
        reupload = SCResult(
            url="https://www.youtube.com/watch?v=reup1",
            title="Lil Peep & Lil Tracy - Castles (Lyrics)",
            artist="Aquila",
            duration=145,
        )
        s_studio = score_candidate("Lil Peep", "castles", 145, studio, provider="ytm")
        s_reup = score_candidate("Lil Peep", "castles", 145, reupload, provider="yt")
        self.assertIsNotNone(s_studio)
        self.assertIsNotNone(s_reup)
        self.assertGreater(s_studio, s_reup)

    async def test_free_text_rescue_prefers_studio_ytm_on_tie(self) -> None:
        studio = SCResult(
            url="https://music.youtube.com/watch?v=studio1",
            title="castles",
            artist="Lil Peep, Lil Tracy",
            duration=145,
        )
        reupload = SCResult(
            url="https://www.youtube.com/watch?v=reup1",
            title="Lil Peep & Lil Tracy - Castles",
            artist="RandomChannel",
            duration=145,
        )
        resolver = TrackResolver([
            _DummyProvider("ytm", [studio]),
            _DummyProvider("yt", [reupload]),
        ])
        ranked = await resolver.search_candidates("lil peep castles", bot=None)
        self.assertTrue(ranked)
        self.assertEqual(ranked[0][1], "ytm")
        self.assertEqual(ranked[0][2].url, studio.url)

    def test_parse_byte_range_normal_open_suffix_empty_and_invalid(self) -> None:
        self.assertEqual(streaming.parse_byte_range("bytes=0-99", 1000), (0, 99))
        self.assertEqual(streaming.parse_byte_range("bytes=900-", 1000), (900, 999))
        self.assertEqual(streaming.parse_byte_range("bytes=900-5000", 1000), (900, 999))
        self.assertEqual(streaming.parse_byte_range("bytes=-100", 1000), (900, 999))
        self.assertEqual(streaming.parse_byte_range("bytes=-5000", 1000), (0, 999))
        self.assertIsNone(streaming.parse_byte_range("", 1000))
        self.assertIsNone(streaming.parse_byte_range("bytes=0-10, 20-30", 1000))

        for bad, size in (
            ("bytes=0-0", 0),
            ("bytes=1000-", 1000),
            ("bytes=50-10", 1000),
            ("bytes=-0", 1000),
            ("bytes=abc-def", 1000),
            ("bytes=-", 1000),
        ):
            with self.assertRaises(streaming.InvalidRangeError, msg=f"Expected error for {bad!r} size={size}"):
                streaming.parse_byte_range(bad, size)

    def test_audio_gc_sync_removes_only_expired_audio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now = 2_000_000.0
            old_mp3 = Path(tmp) / "old.mp3"
            fresh_m4a = Path(tmp) / "fresh.m4a"
            old_txt = Path(tmp) / "notes.txt"
            old_mp3.write_bytes(b"12345")
            fresh_m4a.write_bytes(b"67890")
            old_txt.write_text("keep", encoding="utf-8")
            os.utime(old_mp3, (now - 100_000, now - 100_000))
            os.utime(fresh_m4a, (now - 100, now - 100))
            os.utime(old_txt, (now - 100_000, now - 100_000))

            deleted, freed, errors = background._run_audio_gc_sync(tmp, max_age_seconds=86400, now=now)
            self.assertEqual((deleted, freed, errors), (1, 5, 0))
            self.assertFalse(old_mp3.exists())
            self.assertTrue(fresh_m4a.exists())
            self.assertTrue(old_txt.exists())

    async def test_empty_inline_query_returns_recent_tracks_or_switch_pm(self) -> None:
        q_empty = SimpleNamespace(
            query="   ",
            from_user=SimpleNamespace(id=77, username="u77"),
            answer=AsyncMock(),
        )
        with patch.object(inline_router, "get_user_recent_inline_tracks", AsyncMock(return_value=[])):
            await inline_router.on_inline_query(q_empty)
        q_empty.answer.assert_awaited_once()
        args, kwargs = q_empty.answer.call_args
        self.assertEqual(args[0], [])
        self.assertEqual(kwargs["switch_pm_text"], "🔍 Найти трек в боте")
        self.assertTrue(kwargs["is_personal"])

        q_recent = SimpleNamespace(
            query="",
            from_user=SimpleNamespace(id=77, username="u77"),
            answer=AsyncMock(),
        )
        recent = [
            {"file_id": "fid_a", "artist": "Artist A", "title": "Song A"},
            {"file_id": "fid_b", "artist": "Artist B", "title": "Song B"},
        ]
        with patch.object(inline_router, "get_user_recent_inline_tracks", AsyncMock(return_value=recent)):
            await inline_router.on_inline_query(q_recent)
        args, kwargs = q_recent.answer.call_args
        self.assertEqual(len(args[0]), 2)
        self.assertEqual(args[0][0].id, "rec:0")
        self.assertEqual(args[0][0].audio_file_id, "fid_a")
        self.assertEqual(kwargs["switch_pm_text"], "🔍 Найти другой трек в боте →")
        self.assertTrue(kwargs["is_personal"])

        chosen = SimpleNamespace(
            from_user=SimpleNamespace(id=77, username="u77"),
            query="",
            result_id="rec:1",
        )
        log_mock = AsyncMock()
        with patch.object(inline_router, "get_user_recent_inline_tracks", AsyncMock(return_value=recent)), \
             patch.object(inline_router, "log_event", log_mock):
            await inline_router.on_chosen_inline_result(chosen)
        log_mock.assert_awaited_once()
        self.assertEqual(log_mock.call_args.kwargs["detail"], "Artist B — Song B")

    def test_refactor_and_dead_code_hygiene(self) -> None:
        self.assertLess(len((PROJECT_ROOT / "main.py").read_text(encoding="utf-8").splitlines()), 400)
        self.assertLess(
            len((PROJECT_ROOT / "bot/handlers/sc_router.py").read_text(encoding="utf-8").splitlines()),
            100,
        )
        self.assertNotIn("url_detect:", (PROJECT_ROOT / "bot/handlers/url_router.py").read_text(encoding="utf-8"))
        for py in (PROJECT_ROOT / "bot/handlers/sc").glob("*.py"):
            self.assertNotIn("inline_search:", py.read_text(encoding="utf-8"))

        reqs = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
        self.assertNotIn("streamlit", reqs)
        self.assertNotIn("pandas", reqs)
        self.assertFalse((PROJECT_ROOT / "start_all.sh").exists())
        self.assertFalse((PROJECT_ROOT / "start_dashboard.sh").exists())

        dash_html = (PROJECT_ROOT / "dashboard_web/index.html").read_text(encoding="utf-8")
        self.assertNotIn("var(--bdr)", dash_html)

        dockerfile = (PROJECT_ROOT / "Dockerfile.prod").read_text(encoding="utf-8")
        self.assertIn("getent group 101", dockerfile)

        main_src = (PROJECT_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('TCPSite(runner, "127.0.0.1"', main_src)

        miniapp_src = PROJECT_ROOT / "MiniApp/src"
        for f in miniapp_src.rglob("*.ts*"):
            txt = f.read_text(encoding="utf-8")
            self.assertNotIn("?tma=", txt, f"Found retired ?tma= in {f.name}")
            self.assertNotIn("fetchAndDecode", txt, f"Found legacy PCM decode in {f.name}")
            self.assertNotIn("[DIAG", txt, f"Found debug log in {f.name}")
            self.assertNotIn("alert(", txt, f"Found alert() in {f.name}")


class Stage3PlayerHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        security.player_api_limiter.clear()
        security.player_media_limiter.clear()
        self.redis = FakeRedis()
        self.bot = SimpleNamespace(get_file=AsyncMock())
        self.app = app_main.build_web_app(self.bot, self.redis, SimpleNamespace())
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()

    async def test_tma_query_retired_and_cookie_head_range_streaming_works(self) -> None:
        init_a = make_init_data(101, auth_date=int(time.time()))

        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
            tmp.write(b"0123456789")
            audio_path = tmp.name
        try:
            self.bot.get_file = AsyncMock(return_value=SimpleNamespace(file_path=audio_path))
            with patch.object(db, "is_banned", AsyncMock(return_value=False)), \
                 patch.object(db, "user_owns_file", AsyncMock(return_value=True)), \
                 patch.object(db, "get_object_key", AsyncMock(return_value=None)), \
                 patch.object(streaming, "_bg_upload_to_minio", AsyncMock()):
                # 1) Query ?tma= is rejected with 401 on stream and thumb
                r_q = await self.client.get("/api/player/stream/f1", params={"tma": init_a})
                self.assertEqual(r_q.status, 401)
                r_qt = await self.client.get("/api/player/thumb/f1", params={"tma": init_a})
                self.assertEqual(r_qt.status, 401)

                # 2) Exchange initData for HttpOnly player_session cookie
                r_sess = await self.client.post("/api/player/session", headers={"X-Tg-Init-Data": init_a})
                self.assertEqual(r_sess.status, 200)

                # 3) HEAD returns 200 + Content-Length without body
                r_head = await self.client.head("/api/player/stream/f1")
                self.assertEqual(r_head.status, 200)
                self.assertEqual(r_head.headers.get("Content-Length"), "10")
                self.assertEqual(await r_head.read(), b"")

                # 4) Suffix range bytes=-4 returns last 4 bytes
                r_suf = await self.client.get("/api/player/stream/f1", headers={"Range": "bytes=-4"})
                self.assertEqual(r_suf.status, 206)
                self.assertEqual(r_suf.headers.get("Content-Range"), "bytes 6-9/10")
                self.assertEqual(await r_suf.read(), b"6789")

                # 5) Unsatisfiable range returns 416 with RFC 9110 Content-Range
                r_416 = await self.client.get("/api/player/stream/f1", headers={"Range": "bytes=500-600"})
                self.assertEqual(r_416.status, 416)
                self.assertEqual(r_416.headers.get("Content-Range"), "bytes */10")
        finally:
            if os.path.exists(audio_path):
                os.remove(audio_path)

    async def test_favorites_and_playlists_api_with_ownership_checks(self) -> None:
        init_a = make_init_data(101, auth_date=int(time.time()))
        headers = {"X-Tg-Init-Data": init_a}

        with patch.object(db, "is_banned", AsyncMock(return_value=False)):
            # Favorite requires file ownership
            with patch.object(db, "user_owns_file", AsyncMock(return_value=False)):
                r_forb = await self.client.post("/api/player/favorites/other_fid", headers=headers)
                self.assertEqual(r_forb.status, 403)

            with patch.object(db, "user_owns_file", AsyncMock(return_value=True)), \
                 patch.object(db, "set_track_favorite", AsyncMock(return_value=True)):
                r_fav = await self.client.post("/api/player/favorites/my_fid", headers=headers)
                self.assertEqual(r_fav.status, 200)
                self.assertEqual(await r_fav.json(), {"ok": True, "is_favorite": True})

                r_unfav = await self.client.delete("/api/player/favorites/my_fid", headers=headers)
                self.assertEqual(r_unfav.status, 200)
                self.assertEqual(await r_unfav.json(), {"ok": True, "is_favorite": False})

            # Playlist validation + CRUD
            r_bad_name = await self.client.post("/api/player/playlists", json={"name": "   "}, headers=headers)
            self.assertEqual(r_bad_name.status, 422)

            created_pl = {"id": 5, "name": "Ночные поездки", "created_at": None, "file_ids": [], "track_count": 0}
            with patch.object(db, "create_user_playlist", AsyncMock(return_value=created_pl)):
                r_cr = await self.client.post("/api/player/playlists", json={"name": "Ночные поездки"}, headers=headers)
                self.assertEqual(r_cr.status, 201)
                self.assertEqual((await r_cr.json())["id"], 5)

            with patch.object(db, "rename_user_playlist", AsyncMock(return_value=False)):
                r_rn404 = await self.client.patch("/api/player/playlists/999", json={"name": "X"}, headers=headers)
                self.assertEqual(r_rn404.status, 404)

            with patch.object(db, "user_owns_file", AsyncMock(return_value=False)):
                r_add403 = await self.client.post(
                    "/api/player/playlists/5/tracks", json={"file_id": "stolen"}, headers=headers
                )
                self.assertEqual(r_add403.status, 403)

            with patch.object(db, "user_owns_file", AsyncMock(return_value=True)), \
                 patch.object(db, "add_track_to_playlist", AsyncMock(return_value=True)):
                r_add = await self.client.post(
                    "/api/player/playlists/5/tracks", json={"file_id": "my_fid"}, headers=headers
                )
                self.assertEqual(r_add.status, 201)

            with patch.object(db, "delete_user_playlist", AsyncMock(return_value=True)):
                r_del = await self.client.delete("/api/player/playlists/5", headers=headers)
                self.assertEqual(r_del.status, 200)

    async def test_pwa_magic_link_single_use_and_pwa_assets(self) -> None:
        init_a = make_init_data(101, auth_date=int(time.time()))

        with patch.object(db, "is_banned", AsyncMock(return_value=False)), \
             patch.object(db, "get_user_track_history", AsyncMock(return_value=[{"file_id": "f_pwa"}])):
            # Issue single-use magic URL from authenticated Mini App session
            r_magic = await self.client.post("/api/player/magic", headers={"X-Tg-Init-Data": init_a})
            self.assertEqual(r_magic.status, 200)
            payload = await r_magic.json()
            self.assertTrue(payload["ok"])
            self.assertIn("/player/auth?token=", payload["url"])
            token = payload["url"].split("token=", 1)[1]

            # Redeem once -> 302 to /player/ with 90-day HttpOnly player_session cookie
            r_auth = await self.client.get(
                f"/player/auth?token={token}",
                allow_redirects=False,
            )
            self.assertEqual(r_auth.status, 302)
            self.assertEqual(r_auth.headers.get("Location"), "/player/")
            self.assertEqual(r_auth.headers.get("Referrer-Policy"), "no-referrer")
            cookie = r_auth.cookies.get("player_session")
            self.assertIsNotNone(cookie)
            self.assertTrue(cookie["httponly"])
            self.assertEqual(int(cookie["max-age"]), security.PWA_SESSION_TTL)

            # Replay same magic token -> 400 expired
            r_replay = await self.client.get(f"/player/auth?token={token}", allow_redirects=False)
            self.assertEqual(r_replay.status, 400)

            # Issued PWA cookie authenticates /api/player/tracks without X-Tg-Init-Data
            r_tracks = await self.client.get("/api/player/tracks", cookies={"player_session": cookie.value})
            self.assertEqual(r_tracks.status, 200)
            self.assertEqual(await r_tracks.json(), [{"file_id": "f_pwa"}])

        # Icon traversal is blocked
        r_trav = await self.client.get("/player/icons/..%2findex.html")
        self.assertEqual(r_trav.status, 404)

    async def test_stream_sniffs_legacy_mp4_mime_and_sets_immutable_cache(self) -> None:
        from unittest.mock import MagicMock
        from utils import s3 as _s3

        init_a = make_init_data(101, auth_date=int(time.time()))
        mp4_payload = b"\x00\x00\x00\x1cftypisom\x00\x00\x02\x00isomiso2mp41"

        class _FakeBody:
            def __init__(self, data: bytes) -> None:
                self._chunks = [data, b""]
            def read(self, _n: int) -> bytes:
                return self._chunks.pop(0)
            def close(self) -> None:
                pass

        fake_client = MagicMock()
        fake_client.get_object.return_value = {
            "Body": _FakeBody(mp4_payload),
            "ContentLength": len(mp4_payload),
            "ContentType": "audio/mpeg",  # legacy wrong MIME stored in MinIO
            "ContentRange": f"bytes 0-{len(mp4_payload) - 1}/{len(mp4_payload)}",
        }

        with patch.object(db, "is_banned", AsyncMock(return_value=False)), \
             patch.object(db, "user_owns_file", AsyncMock(return_value=True)), \
             patch.object(db, "get_object_key", AsyncMock(return_value="legacy_m4a_key")), \
             patch.object(_s3, "_client", return_value=fake_client):
            r = await self.client.get(
                "/api/player/stream/legacy_m4a",
                headers={"X-Tg-Init-Data": init_a, "Range": "bytes=0-31"},
            )
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers.get("Content-Type"), "audio/mp4")
            self.assertEqual(r.headers.get("Cache-Control"), "private, max-age=604800, immutable")
            self.assertEqual(await r.read(), mp4_payload)

        # Unit checks for magic-byte sniffer
        self.assertEqual(streaming._sniff_audio_mime(b"OggS\x00\x02rest", "audio/mpeg"), "audio/ogg")
        self.assertEqual(streaming._sniff_audio_mime(b"fLaC\x00\x00rest", "audio/mpeg"), "audio/flac")
        self.assertEqual(streaming._sniff_audio_mime(b"ID3\x03\x00rest", "audio/mp4"), "audio/mpeg")
        self.assertEqual(streaming._sniff_audio_mime(b"unknown-data", "audio/mp4"), "audio/mp4")

    async def test_failed_dashboard_login_alerts_admin_with_escaped_fields(self) -> None:
        import asyncio
        security.login_limiter.clear()
        self.bot.send_message = AsyncMock()
        origin = f"http://{self.server.host}:{self.server.port}"
        r = await self.client.post(
            "/dashboard/login",
            data={"token": "wrong-token"},
            headers={
                "Origin": origin,
                "X-Forwarded-For": "203.0.113.55",
                "User-Agent": "<script>evil</script>",
            },
            allow_redirects=False,
        )
        self.assertEqual(r.status, 302)
        await asyncio.sleep(0.05)
        self.bot.send_message.assert_awaited_once()
        sent_text = self.bot.send_message.call_args.args[1]
        self.assertIn("203.0.113.55", sent_text)
        self.assertIn("&lt;script&gt;evil&lt;/script&gt;", sent_text)
        self.assertNotIn("<script>", sent_text)


if __name__ == "__main__":
    unittest.main()
