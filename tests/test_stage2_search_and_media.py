"""Stage 2 tests: fast YT search, YTMusicProvider, scoring, metadata, covers, S3, and DB cache."""
from __future__ import annotations

import asyncio
import importlib
import io
import os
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

from core import metadata_resolver, resolver, sc_downloader, spotify_source, ym_source, ytmusic_provider
from core.sc_downloader import SCBanError, SCResult
from utils import db, event_log, s3

sc_router = importlib.import_module("bot.handlers.sc_router")
url_router = importlib.import_module("bot.handlers.url_router")


class _FakeConn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    async def fetch(self, sql: str, *args):
        self.calls.append((sql, args))
        return []

    async def fetchrow(self, sql: str, *args):
        self.calls.append((sql, args))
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


class Stage2DownloaderAndMediaTests(unittest.IsolatedAsyncioTestCase):
    def test_yt_search_uses_extract_flat_and_survives_single_geoblock(self) -> None:
        captured_opts: list[dict] = []

        class _PartialGeoYDL:
            def __init__(self, opts):
                captured_opts.append(opts)
                self.logger = opts["logger"]

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, query, download=False):
                # One result triggers geo-block error, another succeeds with bare video id
                self.logger.error("ERROR: This video is not available in your country")
                return {
                    "entries": [
                        None,
                        {"id": "dQw4w9WgXcQ", "title": "Never Gonna Give You Up", "uploader": "Rick Astley", "duration": 213},
                    ]
                }

        with patch.dict("sys.modules", {"yt_dlp": SimpleNamespace(YoutubeDL=_PartialGeoYDL, utils=SimpleNamespace(DownloadError=Exception))}):
            results = sc_downloader._search_sync("rick astley", max_results=5, platform="yt")

        self.assertEqual(captured_opts[0].get("extract_flat"), "in_playlist")
        self.assertEqual(captured_opts[0].get("socket_timeout"), 15)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

        # When ZERO results survive + ban logged, it raises SCBanError
        class _AllGeoYDL(_PartialGeoYDL):
            def extract_info(self, query, download=False):
                self.logger.error("ERROR: This video is not available in your country")
                return {"entries": [None]}

        with patch.dict("sys.modules", {"yt_dlp": SimpleNamespace(YoutubeDL=_AllGeoYDL, utils=SimpleNamespace(DownloadError=Exception))}):
            with self.assertRaises(SCBanError):
                sc_downloader._search_sync("blocked song", max_results=5, platform="yt")

    def test_url_host_checks_and_yt_cookies_never_use_sc_cookies(self) -> None:
        self.assertTrue(sc_downloader._is_youtube_url("https://m.youtube.com/watch?v=abc"))
        self.assertTrue(sc_downloader._is_youtube_url("https://music.youtube.com/watch?v=abc"))
        self.assertFalse(sc_downloader._is_youtube_url("https://evil.com/youtube.com/watch?v=abc"))
        self.assertTrue(sc_downloader._is_soundcloud_url("https://on.soundcloud.com/xyz"))
        self.assertFalse(sc_downloader._is_soundcloud_url("https://evil.com/?q=soundcloud.com"))

        with patch.object(sc_downloader.settings, "YT_COOKIE_FILE", ""), \
             patch.object(sc_downloader.settings, "SC_COOKIE_FILE", "/app/sc_cookies.txt"):
            self.assertEqual(sc_downloader._yt_cookie_opts(), {})

    def test_normalize_jpeg_converts_png_and_keeps_jpeg(self) -> None:
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGBA", (32, 32), (255, 0, 0, 255)).save(buf, format="PNG")
        png_bytes = buf.getvalue()
        self.assertTrue(png_bytes.startswith(b"\x89PNG"))

        converted = sc_downloader._normalize_jpeg_sync(png_bytes)
        self.assertTrue(converted.startswith(b"\xff\xd8\xff"))
        # Already JPEG passes through untouched
        self.assertEqual(sc_downloader._normalize_jpeg_sync(converted), converted)

    async def test_download_skip_cover_and_webm_transcode_fallback(self) -> None:
        def fake_dl_sync(url, output_template):
            p = f"{output_template}.webm"
            Path(p).parent.mkdir(parents=True, exist_ok=True)
            Path(p).write_bytes(b"webm")
            return "webm", {"artist": "A", "title": "B", "duration": 100, "thumbnail_url": "https://img/x.jpg"}

        def fake_transcode(path):
            m4a = path.rsplit(".", 1)[0] + ".m4a"
            Path(m4a).write_bytes(b"m4a")
            os.remove(path)
            return m4a

        embed_mock = AsyncMock(return_value="/tmp/should_not_run.jpg")
        with patch.object(sc_downloader, "_download_sync", side_effect=fake_dl_sync), \
             patch.object(sc_downloader, "_transcode_to_m4a_sync", side_effect=fake_transcode) as tr_mock, \
             patch.object(sc_downloader, "_fix_metadata_sync", side_effect=lambda p, m: m), \
             patch.object(sc_downloader, "_embed_cover_async", embed_mock):
            path, meta = await sc_downloader.download(
                "https://music.youtube.com/watch?v=abc123", 42, skip_cover=True,
            )
            try:
                self.assertTrue(path.endswith(".m4a"))
                tr_mock.assert_called_once()
                embed_mock.assert_not_awaited()
                self.assertEqual(meta["cover_path"], "")
            finally:
                if os.path.exists(path):
                    os.remove(path)

    def test_s3_content_type_and_safe_audio_filename(self) -> None:
        self.assertEqual(s3.content_type_for_path("/tmp/a.m4a"), "audio/mp4")
        self.assertEqual(s3.content_type_for_path("/tmp/a.mp3"), "audio/mpeg")
        self.assertEqual(s3.content_type_for_path("/tmp/a.flac"), "audio/flac")
        self.assertEqual(s3.content_type_for_path("/tmp/a.ogg"), "audio/ogg")
        self.assertFalse(hasattr(s3, "get_presigned_url"))

        self.assertEqual(
            sc_router._safe_audio_filename("AC/DC", 'Back: "In" Black?', "/tmp/x.m4a"),
            "AC-DC - Back- -In- Black-.m4a",
        )
        self.assertEqual(
            sc_router._safe_audio_filename("Artist", "Track", "/tmp/x.mp3"),
            "Artist - Track.mp3",
        )


class Stage2ResolverAndMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_ytmusic_provider_parses_songs(self) -> None:
        fake_client = MagicMock()
        fake_client.search.return_value = [
            {
                "videoId": "vid123",
                "title": "Castles",
                "artists": [{"name": "Lil Peep"}, {"name": "Lil Tracy"}],
                "duration_seconds": 175,
            },
            {
                "videoId": "vid456",
                "title": "Star Shopping",
                "artists": [{"name": "Lil Peep"}],
                "duration": "2:22",
            },
        ]
        with patch.object(ytmusic_provider, "_get_client", return_value=fake_client):
            results = await ytmusic_provider.search_ytmusic("lil peep castles", max_results=5)

        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].url, "https://music.youtube.com/watch?v=vid123")
        self.assertEqual(results[0].artist, "Lil Peep, Lil Tracy")
        self.assertEqual(results[0].duration, 175)
        self.assertEqual(results[1].duration, 142)

    def test_scoring_word_boundaries_topic_channels_and_confidence(self) -> None:
        # Word boundaries: Olivia / Alive / Recovery / Discover are NOT penalized
        cand_olivia = SCResult("https://music.youtube.com/watch?v=1", "vampire", "Olivia Rodrigo - Topic", 219)
        s_olivia = resolver.score_candidate("Olivia Rodrigo", "vampire", 219, cand_olivia, provider="ytm")
        self.assertIsNotNone(s_olivia)
        self.assertGreaterEqual(s_olivia, 100.0)

        cand_disc = SCResult("https://soundcloud.com/a/discover", "Discover", "Alive", 200)
        s_disc = resolver.score_candidate("Alive", "Discover", 200, cand_disc, provider="sc")
        self.assertIsNotNone(s_disc)
        self.assertGreaterEqual(s_disc, 100.0)

        # Unrequested remix/slowed/live IS penalized
        cand_remix = SCResult("https://youtube.com/watch?v=2", "vampire (remix)", "DJ X", 219)
        cand_studio = SCResult("https://music.youtube.com/watch?v=1", "vampire", "Olivia Rodrigo", 219)
        s_remix = resolver.score_candidate("Olivia Rodrigo", "vampire", 219, cand_remix, provider="yt")
        s_studio = resolver.score_candidate("Olivia Rodrigo", "vampire", 219, cand_studio, provider="ytm")
        self.assertTrue(s_remix is None or s_remix < s_studio - 25)

        # pick_best_candidate does NOT rescue candidates rejected by score_candidate
        cand_karaoke = SCResult("https://youtube.com/watch?v=3", "vampire karaoke", "Olivia Rodrigo", 219)
        self.assertIsNone(
            resolver.pick_best_candidate(
                "Olivia Rodrigo vampire", [cand_karaoke], provider="yt",
                req_artist="Olivia Rodrigo", req_title="vampire",
            )
        )

        # Same recording across YTM and SC with close scores still counts as confident match
        ranked = [
            (118.0, "ytm", SCResult("https://music.youtube.com/watch?v=1", "vampire", "Olivia Rodrigo", 219)),
            (115.0, "sc", SCResult("https://soundcloud.com/or/vampire", "vampire", "Olivia Rodrigo", 219)),
        ]
        self.assertTrue(resolver.is_confident_match(ranked, "Olivia Rodrigo", "vampire", 219))

    async def test_batch_resolver_fast_paths_ytm_and_prefers_better_cross_provider_match(self) -> None:
        class _StubProvider(resolver.AudioProvider):
            def __init__(self, name: str, hits: list[SCResult]):
                self.name = name
                self._hits = hits
                self.search_calls = 0
                self.download_calls: list[str] = []

            async def search(self, query: str, max_results: int = 5, *, bot=None):
                self.search_calls += 1
                return self._hits

            async def download(self, url: str, user_id: int, *, bot=None, skip_cover: bool = False):
                self.download_calls.append(url)
                with tempfile.NamedTemporaryFile(suffix=".m4a", delete=False) as f:
                    f.write(b"audio")
                    return f.name, {"duration": 180, "cover_path": ""}

        # 1) Strong YTM hit (>=88) fast-paths without calling SC or YT
        ytm_p = _StubProvider("ytm", [SCResult("https://music.youtube.com/watch?v=studio", "Castles", "Lil Peep", 175)])
        sc_p = _StubProvider("sc", [SCResult("https://soundcloud.com/x/bootleg", "Castles", "random", 175)])
        yt_p = _StubProvider("yt", [SCResult("https://youtube.com/watch?v=vid", "Castles", "Lil Peep", 175)])
        tr = resolver.TrackResolver(providers=[ytm_p, sc_p, yt_p])

        with patch.object(tr, "_lookup_cache", AsyncMock(return_value=None)), \
             patch.object(sc_downloader, "apply_canonical_metadata", AsyncMock(return_value="")):
            res = await tr.resolve_for_batch(
                {"artist": "Lil Peep", "title": "Castles", "duration": 175},
                user_id=1, bot=None, dl_sem=asyncio.Semaphore(2),
            )
            try:
                self.assertFalse(res.not_found)
                self.assertEqual(res.provider, "ytm")
                self.assertEqual(sc_p.search_calls, 0)
                self.assertEqual(yt_p.search_calls, 0)
            finally:
                if res.path and os.path.exists(res.path):
                    os.remove(res.path)

        # 2) When YTM returns nothing, compare SC vs YT and pick higher-scored YT studio over weak SC
        ytm_empty = _StubProvider("ytm", [])
        sc_weak = _StubProvider("sc", [SCResult("https://soundcloud.com/dj/castles", "Castles bootleg", "DJ Random", 175)])
        yt_good = _StubProvider("yt", [SCResult("https://youtube.com/watch?v=good", "Castles", "Lil Peep - Topic", 175)])
        tr2 = resolver.TrackResolver(providers=[ytm_empty, sc_weak, yt_good])

        with patch.object(tr2, "_lookup_cache", AsyncMock(return_value=None)), \
             patch.object(sc_downloader, "apply_canonical_metadata", AsyncMock(return_value="")):
            res2 = await tr2.resolve_for_batch(
                {"artist": "Lil Peep", "title": "Castles", "duration": 175},
                user_id=1, bot=None, dl_sem=asyncio.Semaphore(2),
            )
            try:
                self.assertFalse(res2.not_found)
                self.assertEqual(res2.provider, "yt")
                self.assertEqual(res2.source_url, "https://youtube.com/watch?v=good")
            finally:
                if res2.path and os.path.exists(res2.path):
                    os.remove(res2.path)

    async def test_metadata_resolver_apostrophes_word_boundaries_and_url_patterns(self) -> None:
        # YM SSR apostrophe handling
        html_doc = (
            '<meta property="og:title" content="Don\'t Stop Me Now">'
            '<meta property="og:description" content="Guns N\' Roses • Трек • 3:29">'
        )
        self.assertEqual(metadata_resolver._extract_meta_content(html_doc, "og:title"), "Don't Stop Me Now")
        self.assertEqual(metadata_resolver._extract_meta_content(html_doc, "og:description"), "Guns N' Roses • Трек • 3:29")

        # enrich_query_metadata does NOT skip "Olivia Rodrigo" (contains 'live') or "Recovery" ('cover')
        fake_dz = [{"artist": "Olivia Rodrigo", "title": "vampire", "duration": 219, "cover_url": "https://c/1.jpg"}]
        with patch.object(metadata_resolver, "_search_deezer_sync", return_value=fake_dz):
            hit = await metadata_resolver.enrich_query_metadata("olivia rodrigo vampire")
            self.assertIsNotNone(hit)
            self.assertEqual(hit["artist"], "Olivia Rodrigo")

            # Real variant keyword IS skipped
            self.assertIsNone(await metadata_resolver.enrich_query_metadata("olivia rodrigo vampire slowed"))

        # Expanded URL router detection
        self.assertEqual(url_router._detect("https://m.youtube.com/watch?v=abc123")[0], "yt_video")
        self.assertEqual(url_router._detect("https://spotify.link/AbCdEf")[0], "spotify_short")
        self.assertEqual(url_router._detect("https://link.deezer.com/s/12345")[0], "deezer_short")
        self.assertEqual(url_router._detect("https://music.apple.com/us/album/1440857781")[0], "apple_album")

    async def test_spotify_memory_cache_and_ym_full_album_url(self) -> None:
        # Spotify embed supports multiline JSON (re.DOTALL)
        import json as _json
        payload = {
            "props": {"pageProps": {"state": {"data": {"entity": {
                "title": "Test",
                "artists": [{"name": "Art"}],
                "duration": 180000,
                "visualIdentity": {"image": [{"url": "https://img/a.jpg"}]},
            }}}}}
        }
        sample_html = (
            '<script id="__NEXT_DATA__" type="application/json">\n'
            + _json.dumps(payload, indent=2)
            + '\n</script>'
        )

        class _Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return sample_html.encode()

        with patch("urllib.request.urlopen", return_value=_Resp()):
            title, tracks = spotify_source.fetch_spotify_embed_sync("track", "123")
            self.assertEqual(title, "Test")
            self.assertEqual(tracks[0]["artist"], "Art")

        # YM source parses full album URL with trailing slash & uppercase UUID
        ym = ym_source.YandexMusicSource("tok")
        with patch.object(ym, "_fetch_album", AsyncMock(return_value=("Alb", []))) as m_alb, \
             patch.object(ym, "_fetch_lk_playlist", AsyncMock(return_value=("PL", []))) as m_lk:
            await ym.get_playlist_by_url("https://music.yandex.ru/album/123456/?utm=1")
            m_alb.assert_awaited_once_with("123456")
            await ym.get_playlist_by_url("https://music.yandex.ru/playlists/lk.ABCDEF-1234/")
            m_lk.assert_awaited_once_with("ABCDEF-1234")


class Stage2DbAndEventLogTests(unittest.IsolatedAsyncioTestCase):
    async def test_fuzzy_cache_sql_uses_order_by_and_no_empty_title_scan(self) -> None:
        conn = _FakeConn()
        with patch.object(db, "_pool", _FakePool(conn)):
            await db.search_cache_fuzzy("lil peep castles")
            self.assertEqual(len(conn.calls), 1)
            sql = conn.calls[0][0]
            self.assertIn("ORDER BY GREATEST(similarity(", sql)
            self.assertIn("LIMIT 50", sql)
            self.assertNotIn("OR title = ''", sql)

            # get_chart_data clamps days <= 0 and uses bound $1 timestamp
            res = await db.get_chart_data("sc", days=0)
            self.assertEqual(len(res), 1)
            chart_sql, chart_args = conn.calls[1]
            self.assertIn("ts >= $1", chart_sql)
            self.assertIn("ytm_search", chart_sql)
            self.assertEqual(len(chart_args), 1)

            # resolve_user_id_by_username strips @ on DB side too
            await db.resolve_user_id_by_username("@Alice")
            resolve_sql = conn.calls[2][0]
            self.assertIn("LTRIM(LOWER(username), '@')", resolve_sql)

    async def test_event_log_safe_when_pool_none_and_empty_ts(self) -> None:
        self.assertIsNone(event_log._parse_ts(""))
        self.assertIsNone(event_log._parse_ts(None))
        with patch.object(db, "_pool", None):
            await event_log.log_event(1, "u", "ytm_search", "success")
            await event_log.update_batch_live(1, "u", {"started_at": ""})


if __name__ == "__main__":
    unittest.main()
