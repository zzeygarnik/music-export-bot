# Stage 1 Design: Security Hardening & Production Stability (`music-export-bot`)

**Date:** 2026-12-16  
**Baseline commit:** `6a10e89` (matches prod `music-export-bot:faq-20261130-3f1cb456` byte-for-byte across all 37 Python files and `dashboard_web/index.html`)  
**Scope:** Stage 1 of the 3-stage improvement roadmap. Fixes all identified security vulnerabilities and silent production reliability bugs without refactoring the `main.py` / `sc_router.py` monoliths (scheduled for Stage 3) and without modifying user-facing Telegram bot copy.

---

## 1. Architecture Approach (Approach A)

Introduce one focused, self-contained security module `web/security.py` (with `web/__init__.py`) that owns all authentication, CSRF, rate-limiting, client-IP resolution, proxy SSRF/masking, and safe asset-path checks. Both `main.py` and `bot/handlers/import_router.py` call into `web/security.py`, eliminating duplicated auth logic and keeping security invariants unit-testable in isolation. All other fixes are targeted, minimal patches in their existing modules.

---

## 2. Security Design

### 2.1 Unified `web/security.py`

1. **Telegram WebApp `initData` validation (`validate_tg_init_data`)**
   - Verifies HMAC-SHA256 using `WebAppData` + `BOT_TOKEN` with `hmac.compare_digest`.
   - Enforces `auth_date` presence and validity: rejects missing/non-int `auth_date`, rejects `now - auth_date > 86400` (24h expiry), and rejects future timestamps `auth_date - now > 300` (5-minute clock-skew allowance).
   - Used by both `main.py` and `bot/handlers/import_router.py` (replacing `_validate_init_data` and wiring `_api_player_import_start` through `authenticate_player_request` so it also gets `auth_date`, ban, and rate-limit checks).

2. **Player request authentication & rate limiting (`authenticate_player_request`)**
   - Resolves `user_id` from (in order):
     1. `player_session` HttpOnly cookie (verified via Redis `player:sess:<token>` → `user_id`, 24h TTL — created by new `POST /api/player/session` after validating `X-Tg-Init-Data`, with `SameSite=None; Secure` on HTTPS for Telegram Web iframe compatibility and `SameSite=Lax` on local HTTP).
     2. `X-Tg-Init-Data` header.
     3. `?tma=` query param (kept intentionally in Stage 1 for backwards compatibility with the existing compiled Mini App build in prod; will be retired in Stage 3 after Mini App switches to cookie sessions).
   - Rejects banned users (`await db.is_banned(user_id)` → `403`, admin exempt only if `ADMIN_ID` matches, matching `BanMiddleware`).
   - Enforces per-user sliding-window rate limit (`60 req / 60s` for API routes; higher burst bucket `180 req / 60s` for `/api/player/stream` and `/api/player/thumb` so virtualized thumbnail grids and Range seeks do not falsely 429) with periodic pruning of expired keys so memory stays bounded.

3. **Dashboard sessions & login rate limiting**
   - `verify_dashboard_token(candidate, expected)`: uses `hmac.compare_digest` (rejects empty `expected`).
   - On successful login (`POST /dashboard/login`): generate `secrets.token_urlsafe(32)`, store `dash:sess:<sid> = "1"` in Redis with `ex=86400 * 30`, set `dashboard_auth=<sid>` cookie with `httponly=True`, `samesite="Strict"`, `path="/"`, and `secure=is_https_request(request)` (checks `request.scheme == "https"` or `X-Forwarded-Proto == "https"`).
   - `check_dashboard_auth(request)` (async): reads `dashboard_auth` cookie and verifies `await redis.exists(f"dash:sess:{sid}")`. (If Redis is temporarily unavailable, fails closed → `401`.)
   - `POST /dashboard/logout`: requires valid CSRF origin; deletes `dash:sess:<sid>` from Redis and clears `dashboard_auth` cookie. Remove `GET /dashboard/logout`.
   - `get_client_ip(request)`: when `request.remote` is loopback (`127.0.0.1` / `::1`, i.e. Caddy reverse proxy) and `X-Forwarded-For` is present, return the **rightmost** non-empty IP in `X-Forwarded-For` (Caddy appends the real client IP to the end; taking `[0]` allowed spoofing). Otherwise return `request.remote`.
   - Login brute-force tracker (`5 attempts / 600s` per IP) prunes stale IP entries on check/record.

4. **Strict CSRF & WebSocket Origin validation (`check_csrf`)**
   - **Removes the `127.0.0.1` loopback bypass** (which disabled CSRF entirely behind Caddy).
   - Computes allowed origin(s):
     - Exact origin (`scheme://host[:port]`) of `settings.WEBHOOK_URL` when configured.
     - Exact origin constructed from `(X-Forwarded-Proto or request.scheme) + "://" + (first X-Forwarded-Host if remote is loopback else request.host)`.
   - For mutating dashboard requests (`POST`/`DELETE`/`PUT`/`PATCH`) and WebSocket upgrade (`/api/ws`): extracts `Origin` (falling back to `Referer` parsed to `scheme://netloc` for form POSTs if `Origin` is absent), and requires exact case-insensitive equality with one of the allowed origins. Missing both `Origin` and `Referer` is rejected (`403`).

5. **Proxy SSRF guard & credential masking**
   - `mask_proxy_url(url)`: masks `user:pass@` to `***@` cleanly via `urlsplit`. Applied in `_api_proxies_get`, `_api_proxies_add`, `_api_proxies_test` logs, `_ws_handler` (`sc`/`yt` active proxy state — also fixes `_updateProxyUsage` mismatch in dashboard), and `common.py::get_network_status` + rotation logs.
   - `is_safe_proxy_url(url)` (async): verifies scheme in `{http, https, socks4, socks5}`, valid port `1..65535`, resolves hostname via `loop.getaddrinfo`, and rejects any IP that is `is_private`, `is_loopback`, `is_link_local`, `is_multicast`, `is_reserved`, or `is_unspecified` (covering IPv4, IPv6, and IPv4-mapped IPv6). Both currently configured prod proxies were verified to be public HTTP hosts.

6. **Safe Mini App asset resolution (`resolve_asset_path`)**
   - Resolves `base_dir = Path(_MINIAPP_DIR, "assets").resolve()` and `target = (base_dir / filename).resolve()`. Rejects any path where `not target.is_relative_to(base_dir)` or `not target.is_file()` → `404`.

### 2.2 Endpoint & Dashboard Fixes

1. **`BOT_TOKEN` leak removal (`main.py::_api_player_thumb`)**
   - Remove `raise aiohttp_web.HTTPFound(f"https://api.telegram.org/file/bot{settings.BOT_TOKEN}/{file_path}")`.
   - Instead, proxy the image bytes server-side using `aiohttp.ClientSession` (timeout `sock_connect=10, sock_read=20`) and return `aiohttp_web.Response(body=data, content_type=ct)` or `404` on failure.

2. **Cross-user IDOR fix (`main.py::_api_player_stream`, `_api_player_thumb`, `utils/db.py`)**
   - Add `db.user_owns_file(user_id: int, file_id: str) -> bool`: checks `SELECT 1 FROM user_track_history WHERE user_id = $1 AND (file_id = $2 OR thumb_id = $2) LIMIT 1`.
   - Call `user_owns_file` in both `_api_player_stream` (for `file_id`) and `_api_player_thumb` (checking `audio_file_id` and `file_id`) before reading MinIO, local covers, or Telegram `bot.get_file`. Return `403` if not owned.

3. **Spotify OAuth CSRF nonce (`bot/handlers/spotify_router.py`, `main.py::_make_spotify_callback`)**
   - When generating the Spotify auth URL in `spotify_router.py`, create `nonce = secrets.token_urlsafe(24)` and store `spotify_oauth:{nonce} -> str(user_id)` in Redis (`ex=600`) via `state.storage.redis`. Pass `state=nonce` to `get_auth_url`.
   - In `/spotify/callback`: atomically consume `GETDEL spotify_oauth:{state}` (fallback `get` + `delete` if needed) from `request.app["redis"]`. Missing/expired nonce returns `400 Bad Request` without notifying any user or mutating `_pending_spotify_codes`.

4. **Mandatory `WEBHOOK_SECRET` in webhook mode (`main.py`)**
   - If `settings.WEBHOOK_URL` is non-empty and `not settings.WEBHOOK_SECRET.strip()`, raise `RuntimeError("WEBHOOK_SECRET must be set when WEBHOOK_URL is enabled")` on startup before starting the HTTP server.

5. **Dashboard XSS & security headers (`dashboard_web/index.html`, `main.py`)**
   - Add `function escapeHtml(s)` in `dashboard_web/index.html` and escape every dynamic value in `loadRenames`, `loadCache`, `renderRows`, `_renderProxies`, `loadUsers`, `loadBans`, `loadBatchRequests`, `loadBatchWhitelist`, `_renderNetStatus`, and `loadSystem`.
   - Replace inline `onclick="...${...}..."` handlers with `data-action` / `data-idx` / `data-id` attributes and delegated event listeners.
   - Change `#logout-btn` handler to `fetch('/dashboard/logout', {method: 'POST'}).finally(() => { window.location.href = '/dashboard/login'; })`.
   - Add an `aiohttp` middleware adding `X-Content-Type-Options: nosniff` and `Referrer-Policy: strict-origin-when-cross-origin` globally, plus `X-Frame-Options: DENY` and a tailored `Content-Security-Policy` on `/dashboard*` (`default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self' ws: wss:; object-src 'none'; base-uri 'self'; frame-ancestors 'none'`) — intentionally excluding `/player` so Telegram WebView/iframe embedding continues working.

---

## 3. Production Stability & Bug Fixes

### 3.1 Unique `/tmp` paths, temp-file cleanup & IP recovery (`core/sc_downloader.py`, `core/vk_source.py`)
- Replace `f"/tmp/sc_{user_id}_{int(time.time())}"` with `f"/tmp/sc_{user_id}_{uuid.uuid4().hex[:12]}"` in `core/sc_downloader.py::download` and `f"/tmp/vk_{user_id}_{uuid.uuid4().hex[:12]}.mp3"` in `core/vk_source.py::_download_sync`.
- On any failure or `CancelledError` inside `download()`, remove matching `{output_template}*` files (`.part`, downloaded audio, `_cover.jpg`) so `/tmp` never leaks. Same cleanup on mid-stream error in `core/vk_source.py::_download_sync`.
- In `core/sc_downloader.py::_check_main_ip_sync`: return `False` if an exception occurs or `info` has no non-null `entries` (preventing transient network failures from falsely disabling a working proxy).

### 3.2 Atomic `user_track_history` writes, `message_id`, DB index & SQL fix (`utils/db.py`, `bot/handlers/common.py`, `bot/handlers/sc_router.py`)
- Extend `db.save_track_to_history(...)` and `common.log_track_sent(...)` with optional `message_id: int | None = None` and `object_key: str | None = None`, persisting both in the single `INSERT`.
- In `sc_router.py::_sc_download_and_send`: run `msg.answer_audio(...)` and `_s3.upload_if_needed(path)` concurrently via `asyncio.gather(..., return_exceptions=True)` (both only read `path`; `finally` cleans up `path` after both complete). Then call `log_track_sent(..., message_id=sent_msg.message_id, object_key=_s3_key)` once — zero UPDATE-before-INSERT race, faster audio delivery, and `message_id` recovery becomes functional.
- In `sc_router.py::_run_batch_download`: pass `message_id=sent_msg.message_id` and `object_key=_s3_key_batch` into the single `log_track_sent` call (removing the racing `save_object_key` task).
- In `utils/db.py`:
  - Add `CREATE INDEX IF NOT EXISTS user_track_history_file_idx ON user_track_history (file_id)` and `user_track_history_user_file_idx ON user_track_history (user_id, file_id)`.
  - Add `user_owns_file(user_id, file_id)` and `close_pool()`.
  - Fix `_SOURCE_FILTERS["spotify"] = "('spotify_export')"` (removes trailing comma SQL syntax error).

### 3.3 Bounded prefetch window for batch downloads (`bot/handlers/sc_router.py`)
- Replace eager `all_tasks = [create_task(...) for t in track_slice]` in `_run_batch_download` with a sliding prefetch window (`_BATCH_PREFETCH = 4`): at most 4 tasks exist ahead of the currently sending index at any moment.
- In `finally`: cancel any remaining active tasks in the window, await them with `return_exceptions=True`, and remove any `r.path` / `r.cover_path` from already-completed unsent tasks so `/tmp` cannot fill up on cancel or exception.

### 3.4 Clear keyboards cleanly (`bot/keyboards.py`, `bot/handlers/*.py`)
- Add `EMPTY_KB = InlineKeyboardMarkup(inline_keyboard=[])` in `bot/keyboards.py`.
- Replace all 12 `reply_markup=None` sites across `sc_router.py` (lines 305, 333, 468, 900, 2071, 2432), `admin_router.py` (467), `audio_tag_router.py` (530), `spotify_router.py` (420), `yms_router.py` (349), `ym_router.py` (791), plus `import_router.py::stop_import` (`edit_text` missing `reply_markup=EMPTY_KB`).

### 3.5 Streaming fixes, `import_router` hygiene & graceful shutdown (`main.py`, `bot/handlers/import_router.py`)
- `_api_player_stream` (MinIO path):
  - Always close `_body.close()` in a `finally` block.
  - On `ClientError` with `InvalidRange` / `416`, return `aiohttp_web.Response(status=416)` directly instead of falling back to Telegram.
  - Once `_stream_resp.prepared` is `True`, catch client disconnect errors (`ConnectionResetError`, `aiohttp.ClientConnectionResetError`, `asyncio.CancelledError`) and return cleanly without logging a MinIO failure or falling through to Telegram.
- In `main.py`:
  - Set `aiohttp_web.Application(client_max_size=8 * 1024 * 1024)` so valid 1–5 MB cover uploads are not rejected with `413`.
  - Add module-level `_minio_uploading: set[str]` in-flight dedup guard around `_bg_upload_to_minio` (and reuse in `import_router._upload_to_minio_bg`).
  - Track background tasks in `_bg_tasks: set[asyncio.Task]` with `add_done_callback(_bg_tasks.discard)`.
  - In webhook mode, install `SIGTERM`/`SIGINT` handlers setting a `stop_event` and run clean teardown in `finally`: cancel `_bg_tasks`, `runner.cleanup()`, `bot.session.close()`, `dp.storage.close()`, `_redis.aclose()`, `db.close_pool()`.
  - Change `drop_pending_updates=(attempt == 0)` to `drop_pending_updates=False` so messages arriving during restarts/deploys are processed rather than dropped (`DeduplicateUpdateMiddleware` already prevents double-processing).
- In `import_router.py`:
  - Reuse `state_storage.redis` (when available) instead of opening/closing a new Redis pool per uploaded file.
  - Offload `_cover_path.write_bytes(...)` via `asyncio.to_thread`.

---

## 4. Verification & Deployment Plan

1. **Automated test suite (`tests/test_stage1_security.py`, `tests/test_stage1_stability.py`)**:
   - Security unit & aiohttp integration tests: `validate_tg_init_data` (valid, tampered, expired, future skew), `authenticate_player_request` (header, `?tma=`, session cookie, banned user, rate limit + pruning), dashboard Redis sessions + `hmac.compare_digest` + `POST /dashboard/logout`, strict CSRF/Origin (rejects cross-origin and missing origin even from `127.0.0.1`), `get_client_ip` rightmost XFF behind Caddy, `is_safe_proxy_url` (blocks `127.0.0.1`, `169.254.169.254`, `10.0.0.1`, `::1`, allows public IPs), `mask_proxy_url`, `resolve_asset_path` (blocks `../.env`, `%2f`), `_api_player_thumb` never emits `HTTPFound` or `BOT_TOKEN`, IDOR `403` on unowned `file_id`, Spotify OAuth nonce single-use consumption, `WEBHOOK_SECRET` startup enforcement, dashboard `escapeHtml` & zero raw inline `onclick` interpolation.
   - Stability tests: concurrent `/tmp` filenames unique across same-second calls + cleanup on error, `_check_main_ip_sync` returns `False` on exception, `save_track_to_history` writes `message_id` and `object_key`, `get_events_dashboard("spotify")` valid SQL without trailing comma, bounded batch prefetch window caps concurrent tasks and cleans up on cancel, zero `reply_markup=None` occurrences in `bot/handlers/`, MinIO stream closes `Body` and does not fall back after disconnect.
2. **Container & live prod verification**:
   - Run full test suite locally AND inside the newly built Docker image on `zgrnk-server` before switching containers.
   - Deploy using the `/root/music-bot-releases/stage1-20261216-<hash>/` release bundle with `switch.sh` and `rollback.sh`, verifying Docker health, `/health`, `/player`, Telegram webhook + menu, and dashboard login/CSP/XSS headers.
