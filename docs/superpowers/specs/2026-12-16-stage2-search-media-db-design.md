# Stage 2 Design: Search Speed, YouTube Music Provider, Media Quality & DB Cache (`music-export-bot`)

**Date:** 2026-12-16  
**Baseline commit:** `e03fc24` (Stage 1 deployed as `music-export-bot:stage1-20261216-e03fc24`)  
**Scope:** Stage 2 of the 3-stage improvement roadmap. Delivers 5–10x faster YouTube search, adds `YTMusicProvider` (`ytmusicapi`) for studio audio matching, fixes scoring/metadata/cover/container bugs, optimizes PostgreSQL fuzzy cache and indexes, and expands supported short/mobile music URLs without altering user-facing Telegram bot copy.

---

## 1. Search Speed & Downloader Improvements (`core/sc_downloader.py`, `utils/s3.py`)

1. **Fast YouTube search & single geo-block resilience**
   - In `_search_sync(..., platform="yt")`: set `"extract_flat": "in_playlist"` and expand bare YouTube video IDs into `https://www.youtube.com/watch?v=<id>`, reducing 5-result search from ~10–15s to ~0.5–1s.
   - Only raise `SCBanError` from `_search_sync` when `ban_logger.has_ban()` is true AND `results` is empty (a single geo-blocked item no longer discards 4 valid results).
   - Add `"socket_timeout": 15` across all `yt-dlp` option dicts and `"noplaylist": True` in `_download_sync`.
   - Remove erroneous fallback from `_yt_cookie_opts()` to `settings.SC_COOKIE_FILE`.
   - Classify YouTube `"sign in to confirm you're not a bot"` on the final extraction attempt as `SCBanError` to trigger YT proxy rotation.
   - Replace substring checks in `_is_youtube_url` / `_is_soundcloud_url` with `urlsplit(url).hostname` checks.

2. **Audio container quality, iOS seek safety & honest extensions/MIME**
   - SoundCloud format selector: `"bestaudio[ext=mp3]/bestaudio[ext=m4a]/bestaudio/best"` (prefers 128k MP3 / 160k AAC over 64k Opus).
   - YouTube format selector stays `"140/bestaudio[ext=m4a]/bestaudio/best"`. If yt-dlp falls back to `.webm` or `.opus`, transcode only that fallback to `.m4a` (`ffmpeg -y -i <in> -vn -c:a aac -b:a 128k -movflags +faststart <out.m4a>`, `timeout=120`) so iOS Telegram & Safari seeking always work.
   - Add `timeout=60` to `_remux_mp3_sync`.
   - In `_fix_metadata_sync`: when `meta["duration"] == 0`, populate duration from `int(audio.info.length)` via `mutagen`.
   - Cover art normalization: convert embedded cover bytes (YouTube WebP, Bandcamp PNG, etc.) to valid JPEG via Pillow (`_normalize_jpeg_sync`) before writing `ID3 APIC` (`image/jpeg`) or `MP4Cover.FORMAT_JPEG`.
   - Avoid redundant double cover fetch/embed: add `skip_cover: bool = False` to `download()` (passed through proxy-rotation helpers when a canonical `cover_url` will be embedded immediately afterwards).
   - Honest filenames & S3 `ContentType`:
     - `sc_router.py` (`_sc_download_and_send`, `_run_batch_download`, `_send_as_zip`) derives the filename extension from the actual downloaded file path (`.mp3`, `.m4a`, `.ogg`, `.flac`, defaulting to `.mp3`) and strips Windows-illegal filename characters (`: * ? " < > | / \`).
     - `utils/s3.py::_upload` detects `ContentType` from file extension (`audio/mp4` for `.m4a`, `audio/mpeg` for `.mp3`, `audio/ogg`, `audio/flac`, `audio/wav`), sets `botocore.Config(signature_version="s3v4", connect_timeout=10, read_timeout=30, retries={"max_attempts": 3})`, and removes unused broken `_presign` / `get_presigned_url`.

---

## 2. `YTMusicProvider` & Upgraded `TrackResolver` (`core/ytmusic_provider.py`, `core/resolver.py`)

1. **`YTMusicProvider`** (`requirements.txt`: `ytmusicapi>=1.9.0`)
   - `name = "ytm"`, `is_available()` checks `not yt_circuit_open()`.
   - Lazily creates `YTMusic()` (gracefully degrades to `[]` if `ytmusicapi` is missing or errors).
   - `search(query, max_results=5)` calls `ytm.search(query, filter="songs", limit=max_results)` inside `asyncio.to_thread`, returning `SCResult(url=f"https://music.youtube.com/watch?v={vid}", title=..., artist=..., duration=duration_seconds)`.
   - `download(url, user_id, bot=...)` delegates to `download_yt_with_proxy_rotation` (supports `skip_cover`).

2. **`TrackResolver` ranking & batch pipeline**
   - Default providers: `[YTMusicProvider(), SoundCloudProvider(), YouTubeProvider()]`.
   - `search_candidates`: runs all available providers concurrently (`timeout=12s`). Existing `_provider_url_key` collapses duplicate `music.youtube.com` and `youtube.com` hits for the same `video_id`, keeping the higher-scored (`ytm`) entry.
   - `resolve_for_batch`:
     - Holds `dl_sem` ONLY around actual downloads, not search queries.
     - First queries `YTMusicProvider` (`timeout=15s`); if top candidate scores `>= 88` (and passes duration compatibility), downloads immediately.
     - Otherwise queries remaining providers (`SC`, `YT`) concurrently (`timeout=15s`), merges & ranks all valid candidates across providers (including any sub-88 `ytm` candidates), and tries up to top-2 overall (`timeout=180s` per download) — preventing mediocre SoundCloud reuploads from beating clean studio YouTube hits.
     - Propagates `allow_long_mix` to both `_lookup_cache` and post-download `is_duration_compatible` so long mixes (>15 min) requested by name are not downloaded and immediately discarded.

3. **Scoring & metadata accuracy fixes (`core/resolver.py`, `core/metadata_resolver.py`, `core/spotify_source.py`, `core/ym_source.py`, `bot/handlers/url_router.py`)**
   - Word-boundary regexes (`\b`) for `_VARIANT_KEYWORDS` (metadata enrichment) and `_JUNK_KEYWORDS` (candidate scoring) so words like *Olivia*, *Alive*, *Believe*, *Recovery*, *Discover*, *Credit* are never falsely penalized or skipped.
   - Add `remix`, `mashup`, `bootleg`, `acoustic`, `8d`, `live` to `_JUNK_KEYWORDS` (applied only when absent from the user query).
   - `_clean_text` strips trailing `" - Topic"` from official YouTube auto-generated channels.
   - Free-text rescue in `search_candidates` (`title == ""`) respects `_JUNK_KEYWORDS` penalties; `pick_best_candidate` no longer rescues candidates rejected (`None`) by `score_candidate`.
   - `is_confident_match`: if `ranked[0]` and `ranked[1]` represent the same recording across different platforms (matching normalized title + similar artist + duration within 5s), the small score margin (`< 8`) does not block instant delivery.
   - `core/metadata_resolver.py`:
     - Fix `_extract_meta_content` regex to balanced quotes `content=(["'])(.*?)\1` so YM SSR titles/artists with apostrophes (`Don't Stop Me Now`) parse intact.
     - `_pick_metadata_hit`: penalize unrequested karaoke/tribute/live/remix/slowed hits and require reasonable title overlap on short single-word queries.
     - `_ym_track_sync`: filter `None` entries from `client.tracks([ref])` before falling back to `client.tracks([track_id])`.
     - Support slugless Apple Music URLs (`music.apple.com/.../album/<id>`), `link.deezer.com`, `m.youtube.com`, and `spotify.link` redirects (also added to `bot/handlers/url_router.py::_PATTERNS`).
   - `core/spotify_source.py`: share `SpotifyClientCredentials(..., cache_handler=MemoryCacheHandler())` (eliminates `.cache` file races), add `re.DOTALL` to `__NEXT_DATA__` regex, guard `None` names on local tracks.
   - `core/ym_source.py`: support full `music.yandex.(ru|com)/album/<id>` URLs and trailing slashes, case-insensitive UUID matching, batched `get_liked_tracks` via `_batch_fetch_tracks`, guard `None` artist names.

---

## 3. PostgreSQL Fuzzy Cache, Indexes & Hygiene (`utils/db.py`, `utils/event_log.py`)

- Add indexes in `_create_tables()`:
  - `track_cache_artist_title_trgm_idx`: `GIN ((artist || ' ' || title) gin_trgm_ops)`
  - `track_cache_cached_at_idx`: `(cached_at DESC)`
  - `track_cache_key_md5_idx`: `(LEFT(MD5(cache_key), 16))`
  - `events_username_idx`: `(username)`
  - `batch_access_requests_user_status_idx`: `(user_id, status)`
- `search_cache_fuzzy`: drop `OR title = ''` and add `ORDER BY GREATEST(similarity(artist || ' ' || title, $1), similarity(title, $1)) DESC LIMIT 50` so `pg_trgm` indexes are used and top matches are never truncated arbitrarily.
- `init_pool`: raise `max_size=12` with `command_timeout=15`; drop redundant single-statement `conn.transaction()` wrappers.
- `save_cached_file_id`: overwrite `duration`, `provider`, `source_url` cleanly when replacing an entry (avoiding stale `source_url` carryover).
- `resolve_user_id_by_username`: compare `LTRIM(LOWER(username), '@') = LOWER($1)`.
- `get_chart_data`: clamp `days = max(1, min(days, 365))` and align cutoff with Moscow timezone boundary.
- `utils/event_log.py`: guard `if db._pool is None: return` before executing writes.

---

## 4. Verification & Deployment Plan

1. Add `tests/test_stage2_search_and_media.py` covering every Stage 2 requirement.
2. Build `music-export-bot:stage2-20261216-<hash>` on `zgrnk-server` (installing `ytmusicapi>=1.9.0` on top of Stage 1 image), run full Stage 1 + Stage 2 test suite inside the image, run live smoke/latency probe (`lil peep castles`, `olivia rodrigo vampire`, YM SSR apostrophe track), and switch via `switch.sh` with `rollback.sh` ready.
