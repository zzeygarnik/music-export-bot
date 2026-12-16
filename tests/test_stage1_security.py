"""Stage 1 security tests covering auth, CSRF, IDOR, SSRF, path traversal, OAuth, and XSS."""
from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

# Ensure Settings() can be imported without a local .env file.
os.environ.setdefault("BOT_TOKEN", "123456:TEST_SECRET_BOT_TOKEN_DO_NOT_LEAK")
os.environ.setdefault("DASHBOARD_TOKEN", "super-secret-dashboard-token")
os.environ.setdefault("WEBHOOK_URL", "https://mus111cbot.duckdns.org")
os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")
os.environ.setdefault("ADMIN_ID", "999999")

from aiohttp import web as aiohttp_web
from aiohttp.test_utils import TestClient, TestServer

import main as app_main
from web import security

import_router = importlib.import_module("bot.handlers.import_router")


class FakeRedis:
    """Minimal async Redis double for session, OAuth nonce, and proxy tests."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None):
        if nx and key in self.store:
            return False
        self.store[key] = str(value)
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def getdel(self, key: str) -> str | None:
        return self.store.pop(key, None)

    async def exists(self, key: str) -> int:
        return 1 if key in self.store else 0

    async def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0


def make_init_data(
    user_id: int,
    *,
    bot_token: str | None = None,
    auth_date: int | None = None,
    tamper_hash: bool = False,
) -> str:
    token = bot_token or app_main.settings.BOT_TOKEN
    params: dict[str, str] = {
        "user": json.dumps({"id": user_id, "username": f"user{user_id}"}, separators=(",", ":")),
    }
    if auth_date is not None:
        params["auth_date"] = str(auth_date)
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    sig = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if tamper_hash:
        sig = ("0" if sig[0] != "0" else "1") + sig[1:]
    params["hash"] = sig
    return urlencode(params)


class SecurityUnitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        security.login_limiter.clear()
        security.player_api_limiter.clear()
        security.player_media_limiter.clear()

    def test_validate_tg_init_data_valid_tampered_expired_and_skewed(self) -> None:
        now = 1_800_000_000
        valid = make_init_data(42, auth_date=now - 30)
        self.assertEqual(security.validate_tg_init_data(valid, now=now), 42)
        self.assertEqual(import_router._validate_init_data(valid, now=now), 42)

        tampered = make_init_data(42, auth_date=now - 30, tamper_hash=True)
        self.assertIsNone(security.validate_tg_init_data(tampered, now=now))

        expired = make_init_data(42, auth_date=now - 86401)
        self.assertIsNone(security.validate_tg_init_data(expired, now=now))
        self.assertIsNone(import_router._validate_init_data(expired, now=now))

        missing_date = make_init_data(42, auth_date=None)
        self.assertIsNone(security.validate_tg_init_data(missing_date, now=now))

        future_skew = make_init_data(42, auth_date=now + 600)
        self.assertIsNone(security.validate_tg_init_data(future_skew, now=now))

    def test_get_client_ip_uses_rightmost_xff_behind_caddy(self) -> None:
        req = SimpleNamespace(
            remote="127.0.0.1",
            headers={"X-Forwarded-For": "1.2.3.4, 203.0.113.99"},
        )
        self.assertEqual(security.get_client_ip(req), "203.0.113.99")

        # Non-loopback client cannot spoof X-Forwarded-For
        direct = SimpleNamespace(
            remote="198.51.100.7",
            headers={"X-Forwarded-For": "9.9.9.9"},
        )
        self.assertEqual(security.get_client_ip(direct), "198.51.100.7")

    def test_rate_limiter_blocks_and_prunes(self) -> None:
        lim = security.SlidingWindowRateLimiter(max_requests=2, window_seconds=10)
        self.assertFalse(lim.check_and_record("ip1", now=100))
        self.assertFalse(lim.check_and_record("ip1", now=101))
        self.assertTrue(lim.check_and_record("ip1", now=102))
        self.assertFalse(lim.check_and_record("ip1", now=115))
        # Stale keys evicted on later check
        lim.record("old_key", now=100)
        lim.is_limited("other", now=130)
        self.assertNotIn("old_key", lim._hits)

    def test_csrf_rejects_loopback_missing_origin_and_spoofed_substring(self) -> None:
        with patch.object(security.settings, "WEBHOOK_URL", "https://mus111cbot.duckdns.org"):
            no_origin = SimpleNamespace(
                remote="127.0.0.1", scheme="http", host="localhost:8889",
                headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "mus111cbot.duckdns.org"},
            )
            self.assertFalse(security.check_csrf(no_origin))

            spoofed = SimpleNamespace(
                remote="127.0.0.1", scheme="http", host="localhost:8889",
                headers={
                    "Origin": "https://mus111cbot.duckdns.org.evil.com",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": "mus111cbot.duckdns.org",
                },
            )
            self.assertFalse(security.check_csrf(spoofed))

            valid = SimpleNamespace(
                remote="127.0.0.1", scheme="http", host="localhost:8889",
                headers={
                    "Origin": "https://mus111cbot.duckdns.org",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": "mus111cbot.duckdns.org",
                },
            )
            self.assertTrue(security.check_csrf(valid))

    async def test_proxy_ssrf_and_masking(self) -> None:
        for bad in (
            "http://127.0.0.1:8080",
            "http://169.254.169.254:80",
            "http://10.0.0.5:3128",
            "http://172.16.0.1:9000",
            "http://192.168.1.1:8080",
            "http://[::1]:8080",
            "http://localhost:8889",
            "ftp://8.8.8.8:21",
        ):
            ok, _ = await security.is_safe_proxy_url(bad)
            self.assertFalse(ok, f"Expected SSRF block for {bad}")

        ok_pub, _ = await security.is_safe_proxy_url("http://alice:topsecret@8.8.8.8:8080")
        self.assertTrue(ok_pub)
        self.assertEqual(
            security.mask_proxy_url("http://alice:topsecret@8.8.8.8:8080"),
            "http://alice:***@8.8.8.8:8080",
        )
        self.assertNotIn("topsecret", security.mask_proxy_url("http://alice:topsecret@8.8.8.8:8080"))

    def test_resolve_asset_path_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / "assets"
            assets.mkdir()
            (assets / "app.js").write_text("console.log(1);", encoding="utf-8")
            (root / ".env").write_text("BOT_TOKEN=secret", encoding="utf-8")

            self.assertEqual(security.resolve_asset_path(assets, "app.js"), (assets / "app.js").resolve())
            self.assertIsNone(security.resolve_asset_path(assets, "../.env"))
            self.assertIsNone(security.resolve_asset_path(assets, "..\\.env"))
            self.assertIsNone(security.resolve_asset_path(assets, "/etc/passwd"))
            self.assertIsNone(security.resolve_asset_path(assets, "missing.js"))

    def test_webhook_secret_required_when_webhook_url_set(self) -> None:
        with patch.object(app_main.settings, "WEBHOOK_URL", "https://example.com"), \
             patch.object(app_main.settings, "WEBHOOK_SECRET", ""):
            with self.assertRaises(RuntimeError):
                app_main._validate_webhook_config()

        with patch.object(app_main.settings, "WEBHOOK_URL", ""), \
             patch.object(app_main.settings, "WEBHOOK_SECRET", ""):
            app_main._validate_webhook_config()

    def test_dashboard_html_escapes_and_uses_post_logout(self) -> None:
        html = (Path(app_main._DASHBOARD_DIR) / "index.html").read_text(encoding="utf-8")
        self.assertIn("function escapeHtml(", html)
        self.assertIsNone(re.search(r'\bonclick\s*=', html, re.IGNORECASE))
        self.assertIn("fetch('/dashboard/logout', { method: 'POST' })", html)


class SecurityHttpIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        security.login_limiter.clear()
        security.player_api_limiter.clear()
        security.player_media_limiter.clear()
        app_main._pending_spotify_codes.clear()

        self.redis = FakeRedis()
        self.bot = SimpleNamespace(
            get_file=AsyncMock(),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=77)),
        )
        self.app = aiohttp_web.Application(
            middlewares=[security.security_headers_middleware],
            client_max_size=8 * 1024 * 1024,
        )
        self.app["redis"] = self.redis
        self.app["bot"] = self.bot
        self.app["storage"] = SimpleNamespace(set_state=AsyncMock(), set_data=AsyncMock())

        self.app.router.add_get("/dashboard", app_main._dashboard_handler)
        self.app.router.add_get("/dashboard/login", app_main._dashboard_login_get)
        self.app.router.add_post("/dashboard/login", app_main._dashboard_login_post)
        self.app.router.add_post("/dashboard/logout", app_main._dashboard_logout)
        self.app.router.add_get("/api/stats", app_main._api_stats)
        self.app.router.add_get("/api/ws", app_main._ws_handler)
        self.app.router.add_post("/api/proxies", app_main._api_proxies_add)
        self.app.router.add_get("/spotify/callback", app_main._make_spotify_callback(self.bot))
        self.app.router.add_get("/player", app_main._miniapp_handler)
        self.app.router.add_get("/player/assets/{filename}", app_main._miniapp_asset)
        self.app.router.add_post("/api/player/session", app_main._api_player_session)
        self.app.router.add_get("/api/player/tracks", app_main._api_player_tracks)
        self.app.router.add_get("/api/player/stream/{file_id}", app_main._api_player_stream)
        self.app.router.add_get("/api/player/thumb/{file_id}", app_main._api_player_thumb)
        self.app.router.add_post("/api/player/tracks/{file_id}/meta", app_main._api_player_update_meta)
        self.app.router.add_post("/api/player/import/start", import_router._api_player_import_start)

        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()
        self.origin = f"http://{self.server.host}:{self.server.port}"

    async def asyncTearDown(self) -> None:
        await self.client.close()

    async def test_dashboard_session_login_csrf_logout_and_headers(self) -> None:
        # Raw master token as cookie is rejected (must be a Redis session)
        r = await self.client.get(
            "/api/stats", cookies={"dashboard_auth": app_main.settings.DASHBOARD_TOKEN}
        )
        self.assertEqual(r.status, 401)

        # Cross-origin login POST is rejected by CSRF
        r = await self.client.post(
            "/dashboard/login",
            data={"token": app_main.settings.DASHBOARD_TOKEN},
            headers={"Origin": "https://evil.example"},
            allow_redirects=False,
        )
        self.assertEqual(r.status, 403)

        # Valid login behind HTTPS reverse proxy issues random Secure Redis session cookie
        r = await self.client.post(
            "/dashboard/login",
            data={"token": app_main.settings.DASHBOARD_TOKEN},
            headers={
                "Origin": "https://mus111cbot.duckdns.org",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "mus111cbot.duckdns.org",
            },
            allow_redirects=False,
        )
        self.assertEqual(r.status, 302)
        cookie = r.cookies.get("dashboard_auth")
        self.assertIsNotNone(cookie)
        self.assertNotEqual(cookie.value, app_main.settings.DASHBOARD_TOKEN)
        self.assertTrue(cookie["httponly"])
        self.assertTrue(cookie["secure"])

        # Authenticated dashboard request (explicit cookie since TestClient uses plain HTTP and cookie is Secure)
        auth_cookies = {"dashboard_auth": cookie.value}
        r_dash = await self.client.get("/dashboard/login", cookies=auth_cookies, allow_redirects=False)
        self.assertEqual(r_dash.status, 302)
        self.assertEqual(r_dash.headers.get("X-Frame-Options"), "DENY")
        self.assertIn("frame-ancestors 'none'", r_dash.headers.get("Content-Security-Policy", ""))

        # GET /dashboard/logout is not allowed
        r_get_lo = await self.client.get("/dashboard/logout", cookies=auth_cookies)
        self.assertEqual(r_get_lo.status, 405)

        # WebSocket rejects bad Origin
        r_ws = await self.client.get("/api/ws", cookies=auth_cookies, headers={"Origin": "https://evil.example"})
        self.assertEqual(r_ws.status, 403)

        # Proxy add blocks SSRF target and returns masked URL for public proxy
        r_ssrf = await self.client.post(
            "/api/proxies",
            cookies=auth_cookies,
            json={"url": "http://127.0.0.1:9000"},
            headers={"Origin": self.origin},
        )
        self.assertEqual(r_ssrf.status, 422)

        r_pub = await self.client.post(
            "/api/proxies",
            cookies=auth_cookies,
            json={"url": "http://u1:secretpass@8.8.8.8:8080"},
            headers={"Origin": self.origin},
        )
        self.assertEqual(r_pub.status, 201)
        body = await r_pub.json()
        self.assertEqual(body["url"], "http://u1:***@8.8.8.8:8080")
        self.assertNotIn("secretpass", json.dumps(body))

        # POST /dashboard/logout revokes Redis session
        r_lo = await self.client.post("/dashboard/logout", cookies=auth_cookies, headers={"Origin": self.origin})
        self.assertEqual(r_lo.status, 200)
        with patch.object(app_main.db, "get_dashboard_stats", AsyncMock(return_value={})):
            r_after = await self.client.get("/api/stats", cookies=auth_cookies)
            self.assertEqual(r_after.status, 401)

    async def test_player_idor_ban_session_and_no_bot_token_redirect(self) -> None:
        now = int(time.time())
        init_a = make_init_data(101, auth_date=now)
        init_b = make_init_data(202, auth_date=now)

        # Banned user rejected with 403 on tracks and import
        with patch.object(app_main.db, "is_banned", AsyncMock(return_value=True)):
            r_ban = await self.client.get("/api/player/tracks", headers={"X-Tg-Init-Data": init_a})
            self.assertEqual(r_ban.status, 403)
            r_imp = await self.client.post("/api/player/import/start", headers={"X-Tg-Init-Data": init_a})
            self.assertEqual(r_imp.status, 403)

        # IDOR: user B cannot stream/thumb/update user A's file
        with patch.object(app_main.db, "is_banned", AsyncMock(return_value=False)), \
             patch.object(app_main.db, "user_owns_file", AsyncMock(return_value=False)):
            r_s = await self.client.get("/api/player/stream/secret_fid", headers={"X-Tg-Init-Data": init_b})
            self.assertEqual(r_s.status, 403)
            r_t = await self.client.get("/api/player/thumb/secret_fid", headers={"X-Tg-Init-Data": init_b})
            self.assertEqual(r_t.status, 403)
            r_m = await self.client.post(
                "/api/player/tracks/secret_fid/meta",
                json={"title": "pwned"},
                headers={"X-Tg-Init-Data": init_b},
            )
            self.assertEqual(r_m.status, 403)

        # Thumb endpoint NEVER emits 302 / BOT_TOKEN even when falling back to cloud CDN
        self.bot.get_file = AsyncMock(return_value=SimpleNamespace(file_path="thumbnails/t1.jpg"))
        with patch.object(app_main.db, "is_banned", AsyncMock(return_value=False)), \
             patch.object(app_main.db, "user_owns_file", AsyncMock(return_value=True)), \
             patch.object(app_main.db, "get_track_custom_cover", AsyncMock(return_value=None)), \
             patch.object(app_main.settings, "LOCAL_API_URL", ""), \
             patch("aiohttp.ClientSession.get", side_effect=OSError("blocked in test")):
            r_th = await self.client.get(
                "/api/player/thumb/owned_fid",
                headers={"X-Tg-Init-Data": init_a},
                allow_redirects=False,
            )
            self.assertEqual(r_th.status, 404)
            self.assertNotIn("Location", r_th.headers)
            self.assertNotIn(app_main.settings.BOT_TOKEN, await r_th.text())

        # Session cookie exchange works and authenticates subsequent /api/player/tracks
        with patch.object(app_main.db, "is_banned", AsyncMock(return_value=False)), \
             patch.object(app_main.db, "get_user_track_history", AsyncMock(return_value=[{"file_id": "f1"}])):
            r_sess = await self.client.post("/api/player/session", headers={"X-Tg-Init-Data": init_a})
            self.assertEqual(r_sess.status, 200)
            self.assertIsNotNone(r_sess.cookies.get("player_session"))
            r_tr = await self.client.get("/api/player/tracks")
            self.assertEqual(r_tr.status, 200)
            self.assertEqual(await r_tr.json(), [{"file_id": "f1"}])

    async def test_spotify_oauth_requires_single_use_nonce(self) -> None:
        # Forged raw user_id state is rejected without spamming user
        r_forged = await self.client.get("/spotify/callback?state=12345&code=evil")
        self.assertEqual(r_forged.status, 400)
        self.assertNotIn(12345, app_main._pending_spotify_codes)
        self.bot.send_message.assert_not_awaited()

        # Valid nonce works once and cannot be replayed
        nonce = await security.create_spotify_oauth_state(self.redis, 555)
        r_ok = await self.client.get(f"/spotify/callback?state={nonce}&code=goodcode")
        self.assertEqual(r_ok.status, 200)
        self.assertEqual(app_main._pending_spotify_codes.get(555), "goodcode")
        self.bot.send_message.assert_awaited_once()

        r_replay = await self.client.get(f"/spotify/callback?state={nonce}&code=replay")
        self.assertEqual(r_replay.status, 400)
        self.assertEqual(app_main._pending_spotify_codes.get(555), "goodcode")

    async def test_player_route_has_no_frame_denial_and_assets_block_traversal(self) -> None:
        r_p = await self.client.get("/player")
        self.assertNotIn("X-Frame-Options", r_p.headers)
        self.assertEqual(r_p.headers.get("X-Content-Type-Options"), "nosniff")

        r_trav = await self.client.get("/player/assets/..%2f.env")
        self.assertEqual(r_trav.status, 404)


if __name__ == "__main__":
    unittest.main()
