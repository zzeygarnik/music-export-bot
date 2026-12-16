# Stage 3 Design: Mini App Overhaul, Inline UX, Monolith Refactoring & Deploy Hygiene

**Date:** 2026-12-16  
**Project:** `music-export-bot` (`@FvckCensxrship_bot`)  
**Approach:** Approach A — 2-stage Docker build (Node Vite Mini App + slim Python runtime) and layered monolith refactoring preserving backward-compatible facades in `main.py` and `bot/handlers/sc_router.py`.

---

## 1. Scoring Micro-Fix (`core/resolver.py`)
- Pass `processor=rapidfuzz.utils.default_process` to `fuzz.ratio`, `fuzz.token_set_ratio`, `fuzz.token_sort_ratio`, and `fuzz.partial_ratio` in `score_candidate` and `is_fuzzy_cache_match` so comma-separated multi-artist names (e.g. `"Lil Peep, Lil Tracy"`) tokenize `"peep"` instead of `"peep,"`.
- Add a `+3.0` tie-break preference for studio `ytm` candidates in the free-text rescue branch (`not title`) inside `pick_best_candidate`.

## 2. Database Extensions (`utils/db.py`)
- Deduplicate `get_user_track_history` by `file_id` (most recent `sent_at` per `file_id`) and include `is_favorite: bool` via `LEFT JOIN user_favorites`.
- Add `get_user_recent_inline_tracks(user_id, limit=15)` returning the user's most recent distinct tracks for empty inline queries.
- Idempotent schema additions in `_create_tables()`:
  - `user_favorites (user_id BIGINT, file_id TEXT, added_at TIMESTAMPTZ DEFAULT NOW(), PRIMARY KEY (user_id, file_id))` + index `(user_id, added_at DESC)`.
  - `user_playlists (id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, name TEXT NOT NULL, created_at TIMESTAMPTZ DEFAULT NOW())` + index `(user_id, created_at DESC)`.
  - `user_playlist_tracks (playlist_id BIGINT REFERENCES user_playlists(id) ON DELETE CASCADE, file_id TEXT NOT NULL, position INTEGER NOT NULL DEFAULT 0, added_at TIMESTAMPTZ DEFAULT NOW(), PRIMARY KEY (playlist_id, file_id))` + index `(playlist_id, position, added_at)`.
- Keep referential consistency:
  - `update_track_file_id` also updates `user_favorites` and `user_playlist_tracks` (for that user's playlists).
  - `delete_track_from_history` also removes the track from `user_favorites` and that user's `user_playlist_tracks`.
- CRUD helpers: `set_track_favorite`, `get_user_playlists`, `create_user_playlist`, `rename_user_playlist`, `delete_user_playlist`, `add_track_to_playlist`, `remove_track_from_playlist`.

## 3. Empty Inline Query UX (`bot/handlers/inline_router.py`)
- When `query.query.strip() == ""`:
  - Fetch up to 15 recent distinct tracks for `query.from_user.id` via `get_user_recent_inline_tracks`.
  - If tracks exist: return `InlineQueryResultCachedAudio(id=f"rec:{i}", audio_file_id=hit["file_id"])` with `switch_pm_text="🔍 Найти другой трек в боте →"`, `switch_pm_parameter="start"`, `cache_time=10`, `is_personal=True`.
  - If no tracks exist: return `[]` with `switch_pm_text="🔍 Найти трек в боте"`, `switch_pm_parameter="start"`, `cache_time=10`, `is_personal=True`.
- Update `on_chosen_inline_result` to resolve `rec:<idx>` selections against `get_user_recent_inline_tracks` for accurate event logging.

## 4. Monolith Refactoring & Streaming Fixes
### `main.py` → `web/` package
- `web/security.py`: retire `?tma=` query auth on media endpoints (`allow_query_tma=False`), relying on `HttpOnly` `player_session` cookie + `X-Tg-Init-Data` header.
- `web/http_client.py`: shared `aiohttp.ClientSession` attached to `app["http_session"]` on startup and closed on shutdown.
- `web/proxies.py`: proxy normalization, SSRF-safe validation, testing, Redis persistence, and `/api/network-status`, `/api/proxies*`.
- `web/dashboard.py`: dashboard HTML/login/logout, `/api/ws`, stats/cache/events/chart/batch-live/users/renames/system/bans/whitelist/batch-requests/cookies, `/health`, and Spotify OAuth callback.
- `web/streaming.py`:
  - Pure helper `parse_byte_range(range_header: str, file_size: int)` supporting normal ranges (`bytes=a-b`), open-ended (`bytes=a-`), suffix ranges (`bytes=-N`), 0-byte files, and returning RFC 9110 `416` with `Content-Range: bytes */{file_size}`.
  - Support both `GET` and `HEAD` on `/api/player/stream/{file_id}` (for status/size probes and WebKit compatibility).
  - Reuse `app["http_session"]` for Local Bot API / Telegram CDN / Pyrogram fallbacks.
  - `/api/player/thumb/{thumb_id}` using `authenticate_player_request(..., allow_query_tma=False, media=True)`.
- `web/player.py`: Mini App static handlers (`Cache-Control: no-store` on `/player`, immutable cache on `/player/assets/*`), `/api/player/session`, `/api/player/tracks*`, `/api/player/favorites/{file_id}`, `/api/player/playlists*`, `/api/player/import/start`.
- `web/background.py`: `_spawn_bg_task`, `_check_sc_cookies_task`, `_daily_digest_task`, and `_audio_gc_task` with synchronous `os.walk`/`os.stat`/`os.remove` offloaded to `asyncio.to_thread`.
- `main.py`: thin bootstrap (~250 lines) with compatibility re-exports for existing tests and imports.

### `bot/handlers/sc_router.py` → `bot/handlers/sc/` package
- `bot/handlers/sc/delivery.py`: `_safe_audio_filename`, `remember_delivered_track`, `_sc_download_and_send`, `_send_as_zip`, `_fetch_track`.
- `bot/handlers/sc/search.py`: chat search, cache pick/miss, SC/YT search/pick/URL/fallback, `bt:` bad-track feedback (unreachable `inline_search:` removed).
- `bot/handlers/sc/batch.py`: queue/concurrency, batch approvals, YM/playlist selection, filters, track selection (`tsel:*`), `_run_batch_download`.
- `bot/handlers/sc_router.py`: thin facade including sub-routers and re-exporting public symbols used by other routers and tests.

### Dead Code & Deploy Hygiene
- Remove 9 unreachable `url_detect:*` callback handlers from `bot/handlers/url_router.py`.
- Remove unused `streamlit==1.41.1` and `pandas==2.2.3` from `requirements.txt`; delete stale `start_all.sh` and `start_dashboard.sh`.
- Fix 3 undefined `var(--bdr)` references → `var(--border)` in `dashboard_web/index.html`.
- Update `Dockerfile.prod` to a 2-stage build (Node 22 Alpine builds `MiniApp/` → Python 3.11 slim runtime copying `/app/miniapp_dist`, keeping `entrypoint.sh` + `gosu botuser`).
- Update `.env.example`, `docker-compose.prod.yml`, and `deploy.sh` (release-based deployment to `zgrnk-server` with active-download guard and rollback).

## 5. Mini App Complete Rebuild (`MiniApp/`)
- Reconstruct missing project files (`index.html`, `tsconfig.json`, `src/main.tsx`, `src/types.ts`, `src/lib/utils.ts`, `src/components/MarqueeText.tsx`, `src/components/BottomNav.tsx`) and remove unused starter deps (`@google/genai`, `express`, `@types/express`, `dotenv`, `tsx`).
- Unified Russian UI: tabs **Библиотека**, **Избранное**, **Плейлисты** (replacing `"🚧 В разработке"` stubs), «Сейчас играет», confirmation dialog for deletion, inline toast notifications instead of `alert()`, removal of `b52` and `[DIAG]` logs.
- Cookie session auth (`POST /api/player/session`, `credentials: 'same-origin'`, single auto-refresh retry on `401`) — zero `?tma=` query tokens in URLs.
- Streaming HTML5 `<audio>` engine (`src/lib/audioEngine.ts`): single reusable `HTMLAudioElement` (`preload="auto"`), Range streaming, monotonic `loadId` race guard, `AbortController` next-track warm-up keyed by `track.id`, `HEAD` probe on error for `401`/`404`/`410`.
- UX fixes:
  - ❤️ toggles Favorite; Trash button + swipe delete require explicit confirmation (`Telegram.WebApp.showConfirm` with modal fallback).
  - Desktop + Mobile metadata editing (pencil button in `FullPlayer` header + touch long-press for title, artist, cover).
  - Playlist CRUD & track membership bottom sheet (with inline create-playlist).
  - Fix delete-at-index-0, empty-queue guard, pause-during-buffering cancellation, queue scoped to active view/filter, shuffle history stack for Previous, `mediaSession.setPositionState()`, lock-screen `play` bootstrap, Telegram `BackButton` & `HapticFeedback`, `var(--tg-viewport-height, 100dvh)` on `FullPlayer`, live dragged-time preview during scrubbing, `TrackItem` swipe/image state reset on Virtuoso recycle (`overscan={300}`), and `ytm` source mapping.

## 6. Verification & Rollout
- Add `tests/test_stage3_refactor_and_player.py` covering all new backend & refactoring behaviors.
- Build the full 2-stage release Docker image (verifying `tsc --noEmit` + `vite build` for Mini App) and run all Stages 1–3 tests inside the image.
- Push to `origin/main`, deploy via `/root/music-bot-releases/stage3-<date>-<sha>/` with `switch.sh` + `rollback.sh`, and verify health, webhook, `/player`, `/api/player/session`, and new PostgreSQL tables live.
