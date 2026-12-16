"""PostgreSQL connection pool and schema management — uses asyncpg."""
import logging
from datetime import datetime, timedelta
import zoneinfo

import asyncpg
from rapidfuzz import fuzz

log = logging.getLogger(__name__)

_pool: asyncpg.Pool | None = None


async def init_pool(dsn: str) -> None:
    global _pool
    _pool = await asyncpg.create_pool(dsn, min_size=1, max_size=12, command_timeout=15)
    await _create_tables()
    log.info("PostgreSQL pool initialized (asyncpg)")


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        pool = _pool
        _pool = None
        await pool.close()
        log.info("PostgreSQL pool closed")


async def _create_tables() -> None:
    async with _pool.acquire() as conn:
        await conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS banned_users (
                user_id   BIGINT PRIMARY KEY,
                username  TEXT,
                banned_at TIMESTAMPTZ DEFAULT NOW(),
                reason    TEXT
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS batch_whitelist (
                user_id   BIGINT PRIMARY KEY,
                username  TEXT,
                added_at  TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id          SERIAL PRIMARY KEY,
                ts          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                user_hash   VARCHAR(8)  NOT NULL,
                username    VARCHAR(255),
                action      VARCHAR(50) NOT NULL,
                result      VARCHAR(20) NOT NULL,
                track_count INTEGER,
                detail      TEXT
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS events_ts_idx     ON events (ts)")
        await conn.execute("CREATE INDEX IF NOT EXISTS events_action_idx ON events (action)")
        await conn.execute("CREATE INDEX IF NOT EXISTS events_user_idx   ON events (user_hash)")
        await conn.execute("CREATE INDEX IF NOT EXISTS events_username_idx ON events (username)")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS batch_live (
                user_hash     VARCHAR(8)  PRIMARY KEY,
                user_label    VARCHAR(255),
                started_at    TIMESTAMPTZ,
                finished_at   TIMESTAMPTZ,
                total         INTEGER     DEFAULT 0,
                current_idx   INTEGER     DEFAULT 0,
                current_track TEXT        DEFAULT '',
                downloaded    INTEGER     DEFAULT 0,
                failed        TEXT[]      DEFAULT '{}',
                status        VARCHAR(20) DEFAULT 'running'
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS track_cache (
                cache_key  TEXT PRIMARY KEY,
                file_id    TEXT NOT NULL,
                source     TEXT,
                cached_at  TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute("ALTER TABLE track_cache ADD COLUMN IF NOT EXISTS artist     TEXT DEFAULT ''")
        await conn.execute("ALTER TABLE track_cache ADD COLUMN IF NOT EXISTS title      TEXT DEFAULT ''")
        await conn.execute("ALTER TABLE track_cache ADD COLUMN IF NOT EXISTS duration   INTEGER")
        await conn.execute("ALTER TABLE track_cache ADD COLUMN IF NOT EXISTS provider   TEXT DEFAULT ''")
        await conn.execute("ALTER TABLE track_cache ADD COLUMN IF NOT EXISTS source_url TEXT DEFAULT ''")
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS track_cache_title_trgm_idx
            ON track_cache USING GIN (title gin_trgm_ops)
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS track_cache_artist_title_trgm_idx
            ON track_cache USING GIN ((artist || ' ' || title) gin_trgm_ops)
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS track_cache_cached_at_idx
            ON track_cache (cached_at DESC)
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS track_cache_key_md5_idx
            ON track_cache (LEFT(MD5(cache_key), 16))
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS batch_access_requests (
                id            SERIAL PRIMARY KEY,
                user_id       BIGINT NOT NULL,
                username      TEXT,
                status        VARCHAR(20) DEFAULT 'pending',
                created_at    TIMESTAMPTZ DEFAULT NOW(),
                admin_msg_id  BIGINT,
                admin_chat_id BIGINT
            )
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS batch_access_requests_user_status_idx
            ON batch_access_requests (user_id, status)
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS contact_messages (
                id         SERIAL PRIMARY KEY,
                user_id    BIGINT NOT NULL,
                username   TEXT,
                sent_at    TIMESTAMPTZ DEFAULT NOW(),
                replied    BOOLEAN DEFAULT FALSE
            )
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS contact_messages_user_idx
            ON contact_messages (user_id, sent_at DESC)
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS proxy_state (
                platform   VARCHAR(5) PRIMARY KEY,
                active_url TEXT,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS track_renames (
                id               SERIAL PRIMARY KEY,
                ts               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                user_hash        VARCHAR(8)  NOT NULL,
                username         TEXT,
                original_title   TEXT,
                original_artist  TEXT,
                new_title        TEXT,
                new_artist       TEXT
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS track_renames_ts_idx ON track_renames (ts DESC)")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS user_track_history (
                id         BIGSERIAL PRIMARY KEY,
                user_id    BIGINT      NOT NULL,
                file_id    TEXT        NOT NULL,
                artist     TEXT        DEFAULT '',
                title      TEXT        DEFAULT '',
                source     TEXT        DEFAULT '',
                duration   INTEGER,
                thumb_id   TEXT,
                sent_at    TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS user_track_history_user_idx
            ON user_track_history (user_id, sent_at DESC)
        """)
        await conn.execute("ALTER TABLE user_track_history ADD COLUMN IF NOT EXISTS thumb_id TEXT")
        await conn.execute("ALTER TABLE user_track_history ADD COLUMN IF NOT EXISTS message_id BIGINT")
        await conn.execute("ALTER TABLE user_track_history ADD COLUMN IF NOT EXISTS custom_title TEXT")
        await conn.execute("ALTER TABLE user_track_history ADD COLUMN IF NOT EXISTS custom_artist TEXT")
        await conn.execute("ALTER TABLE user_track_history ADD COLUMN IF NOT EXISTS custom_cover_path TEXT")
        await conn.execute("ALTER TABLE user_track_history ADD COLUMN IF NOT EXISTS object_key TEXT")
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS user_track_history_file_idx
            ON user_track_history (file_id)
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS user_track_history_user_file_idx
            ON user_track_history (user_id, file_id)
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS user_favorites (
                user_id  BIGINT      NOT NULL,
                file_id  TEXT        NOT NULL,
                added_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (user_id, file_id)
            )
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS user_favorites_user_added_idx
            ON user_favorites (user_id, added_at DESC)
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS user_playlists (
                id         BIGSERIAL   PRIMARY KEY,
                user_id    BIGINT      NOT NULL,
                name       TEXT        NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS user_playlists_user_created_idx
            ON user_playlists (user_id, created_at DESC)
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS user_playlist_tracks (
                playlist_id BIGINT      NOT NULL REFERENCES user_playlists(id) ON DELETE CASCADE,
                file_id     TEXT        NOT NULL,
                position    INTEGER     NOT NULL DEFAULT 0,
                added_at    TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (playlist_id, file_id)
            )
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS user_playlist_tracks_order_idx
            ON user_playlist_tracks (playlist_id, position, added_at)
        """)


async def save_track_to_history(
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
    try:
        async with _pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO user_track_history
                    (user_id, file_id, artist, title, source, duration, thumb_id, message_id, object_key)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            """, user_id, file_id, artist, title, source, duration, thumb_id, message_id, object_key)
    except Exception as e:
        log.warning("save_track_to_history failed: %s", e)


async def user_owns_file(user_id: int, file_id: str) -> bool:
    """Return True if user_id has a track history entry referencing file_id (as audio or thumb)."""
    if not file_id:
        return False
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT 1 FROM user_track_history "
                "WHERE user_id = $1 AND (file_id = $2 OR thumb_id = $2) LIMIT 1",
                user_id, file_id,
            )
            return row is not None
    except Exception as e:
        log.warning("user_owns_file check failed: %s", e)
        return False


async def count_uploaded_since(user_id: int, since_iso: str) -> int:
    """Count tracks with source='upload' added by user since given ISO timestamp."""
    try:
        from datetime import datetime
        since_dt = datetime.fromisoformat(since_iso)
        async with _pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT COUNT(*) FROM user_track_history "
                "WHERE user_id=$1 AND source='upload' AND sent_at >= $2",
                user_id, since_dt,
            ) or 0
    except Exception as e:
        log.warning("count_uploaded_since failed: %s", e)
        return 0


async def get_user_track_history(user_id: int, limit: int = 50) -> list[dict]:
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT h.file_id, h.artist, h.title, h.source, h.duration, h.thumb_id, h.sent_at,
                       h.custom_title, h.custom_artist, h.custom_cover_path,
                       (f.file_id IS NOT NULL) AS is_favorite
                FROM (
                    SELECT DISTINCT ON (file_id)
                           file_id, artist, title, source, duration, thumb_id, sent_at,
                           custom_title, custom_artist, custom_cover_path
                    FROM user_track_history
                    WHERE user_id = $1
                    ORDER BY file_id, sent_at DESC, id DESC
                ) h
                LEFT JOIN user_favorites f
                  ON f.user_id = $1 AND f.file_id = h.file_id
                ORDER BY h.sent_at DESC
                LIMIT $2
            """, user_id, limit)
            return [
                {
                    "file_id":           r["file_id"],
                    "artist":            r["artist"] or "",
                    "title":             r["title"] or "",
                    "source":            r["source"] or "",
                    "duration":          r["duration"],
                    "thumb_id":          r["thumb_id"] or "",
                    "sent_at":           r["sent_at"].isoformat() if r["sent_at"] else None,
                    "custom_title":      r["custom_title"] or "",
                    "custom_artist":     r["custom_artist"] or "",
                    "custom_cover_path": r["custom_cover_path"] or "",
                    "is_favorite":       bool(r["is_favorite"]),
                }
                for r in rows
            ]
    except Exception as e:
        log.warning("get_user_track_history failed: %s", e)
        return []


async def get_user_recent_inline_tracks(user_id: int, limit: int = 15) -> list[dict]:
    """Return user's most recent distinct downloaded tracks for empty inline queries."""
    if _pool is None:
        return []
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT file_id,
                       COALESCE(NULLIF(custom_artist, ''), artist, '') AS artist,
                       COALESCE(NULLIF(custom_title, ''), title, '')   AS title
                FROM (
                    SELECT DISTINCT ON (file_id)
                           file_id, artist, title, custom_artist, custom_title, sent_at, id
                    FROM user_track_history
                    WHERE user_id = $1 AND file_id IS NOT NULL AND file_id != ''
                    ORDER BY file_id, sent_at DESC, id DESC
                ) sub
                ORDER BY sent_at DESC
                LIMIT $2
            """, user_id, limit)
            return [
                {
                    "file_id": r["file_id"],
                    "artist": r["artist"] or "",
                    "title": r["title"] or "",
                }
                for r in rows
            ]
    except Exception as e:
        log.warning("get_user_recent_inline_tracks failed: %s", e)
        return []



async def get_track_message_id(user_id: int, file_id: str) -> int | None:
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT message_id FROM user_track_history WHERE user_id=$1 AND file_id=$2",
                user_id, file_id,
            )
            return row["message_id"] if row else None
    except Exception as e:
        log.warning("get_track_message_id failed: %s", e)
        return None


async def update_track_file_id(user_id: int, old_file_id: str, new_file_id: str) -> None:
    """Replace a stale file_id with a freshly obtained one from Telegram across user tables."""
    try:
        async with _pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE user_track_history SET file_id=$1 WHERE user_id=$2 AND file_id=$3",
                    new_file_id, user_id, old_file_id,
                )
                await conn.execute("""
                    INSERT INTO user_favorites (user_id, file_id, added_at)
                    SELECT user_id, $1, added_at FROM user_favorites
                    WHERE user_id=$2 AND file_id=$3
                    ON CONFLICT (user_id, file_id) DO NOTHING
                """, new_file_id, user_id, old_file_id)
                await conn.execute(
                    "DELETE FROM user_favorites WHERE user_id=$1 AND file_id=$2",
                    user_id, old_file_id,
                )
                await conn.execute("""
                    INSERT INTO user_playlist_tracks (playlist_id, file_id, position, added_at)
                    SELECT pt.playlist_id, $1, pt.position, pt.added_at
                    FROM user_playlist_tracks pt
                    JOIN user_playlists p ON p.id = pt.playlist_id
                    WHERE p.user_id=$2 AND pt.file_id=$3
                    ON CONFLICT (playlist_id, file_id) DO NOTHING
                """, new_file_id, user_id, old_file_id)
                await conn.execute("""
                    DELETE FROM user_playlist_tracks pt
                    USING user_playlists p
                    WHERE pt.playlist_id = p.id AND p.user_id=$1 AND pt.file_id=$2
                """, user_id, old_file_id)
            log.info("update_track_file_id: user=%s old=%s new=%s", user_id, old_file_id, new_file_id)
    except Exception as e:
        log.warning("update_track_file_id failed: %s", e)


async def update_track_custom_meta(
    user_id: int,
    file_id: str,
    *,
    custom_title: str | None = None,
    custom_artist: str | None = None,
    custom_cover_path: str | None = None,
) -> None:
    parts: list[str] = []
    params: list = [user_id, file_id]
    if custom_title is not None:
        params.append(custom_title)
        parts.append(f"custom_title = ${len(params)}")
    if custom_artist is not None:
        params.append(custom_artist)
        parts.append(f"custom_artist = ${len(params)}")
    if custom_cover_path is not None:
        params.append(custom_cover_path)
        parts.append(f"custom_cover_path = ${len(params)}")
    if not parts:
        return
    try:
        async with _pool.acquire() as conn:
            await conn.execute(
                f"UPDATE user_track_history SET {', '.join(parts)} WHERE user_id = $1 AND file_id = $2",
                *params,
            )
    except Exception as e:
        log.warning("update_track_custom_meta failed: %s", e)


async def get_track_custom_cover(user_id: int, file_id: str) -> str | None:
    try:
        async with _pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT custom_cover_path FROM user_track_history WHERE user_id = $1 AND file_id = $2",
                user_id, file_id,
            )
    except Exception as e:
        log.warning("get_track_custom_cover failed: %s", e)
        return None


async def get_cached_entry(cache_key: str) -> dict | None:
    """Return full track_cache row dict for cache_key, or None."""
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT cache_key, file_id, source, artist, title, duration, "
                "COALESCE(provider, '') AS provider, COALESCE(source_url, '') AS source_url "
                "FROM track_cache WHERE cache_key = $1",
                cache_key,
            )
            return dict(row) if row else None
    except Exception as e:
        log.warning("track_cache entry lookup failed: %s", e)
        return None


async def get_cached_file_id(cache_key: str) -> str | None:
    """Return Telegram file_id for a cached track, or None if not cached."""
    try:
        async with _pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT file_id FROM track_cache WHERE cache_key = $1", cache_key
            )
    except Exception as e:
        log.warning("track_cache lookup failed: %s", e)
        return None


async def save_cached_file_id(
    cache_key: str,
    file_id: str,
    source: str,
    artist: str = '',
    title: str = '',
    *,
    duration: int | None = None,
    provider: str = '',
    source_url: str = '',
) -> None:
    """Insert or update a track's file_id and quality metadata in the cache."""
    try:
        async with _pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO track_cache (cache_key, file_id, source, artist, title, duration, provider, source_url)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                ON CONFLICT (cache_key) DO UPDATE SET
                    file_id    = EXCLUDED.file_id,
                    source     = EXCLUDED.source,
                    artist     = EXCLUDED.artist,
                    title      = EXCLUDED.title,
                    duration   = EXCLUDED.duration,
                    provider   = EXCLUDED.provider,
                    source_url = EXCLUDED.source_url,
                    cached_at  = NOW()
            """, cache_key, file_id, source, artist, title, duration, provider, source_url)
    except Exception as e:
        log.warning("track_cache save failed: %s", e)


async def delete_cached_file_id(cache_key: str) -> None:
    """Remove a stale/expired file_id from the cache."""
    try:
        async with _pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM track_cache WHERE cache_key = $1", cache_key
            )
    except Exception as e:
        log.warning("track_cache delete failed: %s", e)


async def delete_cached_by_hash(key_hash: str, file_id: str | None = None) -> dict | None:
    """Delete the reported cached recording without evicting a newer replacement."""
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow(
                "DELETE FROM track_cache WHERE LEFT(MD5(cache_key), 16) = $1 "
                "AND ($2::text IS NULL OR file_id = $2) "
                "RETURNING cache_key, artist, title, source, provider, source_url, duration",
                key_hash, file_id,
            )
            return dict(row) if row else None
    except Exception as e:
        log.warning("track_cache delete_by_hash failed: %s", e)
        return None


async def search_cache_fuzzy(query: str, threshold: int = 75) -> list[dict]:
    """
    Fuzzy-search track_cache by title and full artist+title.
    Uses pg_trgm GIN indexes to pre-filter and rank top-50 candidates on PG side,
    then re-scores with rapidfuzz. Returns up to 5 best matches above threshold.
    """
    q = query.lower().strip()
    if not q:
        return []
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT cache_key, file_id, artist, title, duration, COALESCE(provider, '') AS provider
                FROM track_cache
                WHERE title <> ''
                  AND (title % $1 OR (artist || ' ' || title) % $1)
                ORDER BY GREATEST(similarity(artist || ' ' || title, $1), similarity(title, $1)) DESC
                LIMIT 50
            """, q)
    except Exception as e:
        log.warning("track_cache fuzzy search failed: %s", e)
        return []

    scored = []
    top_misses = []
    for r in rows:
        cache_key, file_id, artist, title, duration, provider = r[0], r[1], r[2], r[3], r[4], r[5]
        if title:
            t_low = title.lower()
            full = f"{artist} {title}".lower()
            # Only use partial_ratio when the cached title is at least as long as the query;
            # otherwise a short title (e.g. "Blue") matches inside "drake blue tint" at 100.0.
            title_score = fuzz.partial_ratio(q, t_low) if len(t_low) >= len(q) else fuzz.ratio(q, t_low)
            score = max(
                title_score,
                fuzz.token_sort_ratio(q, full),
                fuzz.token_set_ratio(q, full),
            )
        else:
            score = max(
                fuzz.token_sort_ratio(q, cache_key),
                fuzz.token_set_ratio(q, cache_key),
            )
        if score >= threshold:
            scored.append((score, {
                "cache_key": cache_key,
                "file_id": file_id,
                "artist": artist,
                "title": title,
                "duration": duration,
                "provider": provider,
            }))
        elif score >= 50:
            top_misses.append((score, f"{artist} — {title}"))

    if not scored and top_misses:
        top_misses.sort(reverse=True)
        log.info("search_cache_fuzzy: query=%r no hits (threshold=%d), top misses: %s",
                 q, threshold, top_misses[:3])
    elif scored:
        log.info("search_cache_fuzzy: query=%r found %d hits (candidates=%d)", q, len(scored), len(rows))
    else:
        log.info("search_cache_fuzzy: query=%r no hits (candidates=%d)", q, len(rows))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored[:5]]


# ── Ban management ────────────────────────────────────────────────────────

async def is_banned(user_id: int) -> bool:
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT 1 FROM banned_users WHERE user_id = $1", user_id
            )
            return row is not None
    except Exception as e:
        log.warning("is_banned check failed: %s", e)
        return False


async def ban_user(user_id: int, username: str | None, reason: str | None = None) -> None:
    try:
        async with _pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO banned_users (user_id, username, reason)
                VALUES ($1, $2, $3)
                ON CONFLICT (user_id) DO UPDATE SET
                    username = EXCLUDED.username,
                    reason   = EXCLUDED.reason
            """, user_id, username, reason)
    except Exception as e:
        log.warning("ban_user failed: %s", e)


async def unban_user(user_id: int) -> None:
    try:
        async with _pool.acquire() as conn:
            await conn.execute("DELETE FROM banned_users WHERE user_id = $1", user_id)
    except Exception as e:
        log.warning("unban_user failed: %s", e)


async def get_banned_users() -> list[dict]:
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id, username, banned_at, reason FROM banned_users ORDER BY banned_at DESC"
            )
            return [{"user_id": r[0], "username": r[1], "banned_at": r[2], "reason": r[3]}
                    for r in rows]
    except Exception as e:
        log.warning("get_banned_users failed: %s", e)
        return []


# ── Batch whitelist ───────────────────────────────────────────────────────

async def _check_db_whitelist(user_id: int) -> bool:
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT 1 FROM batch_whitelist WHERE user_id = $1", user_id
            )
            return row is not None
    except Exception as e:
        log.warning("batch_whitelist check failed: %s", e)
        return False


async def is_batch_allowed(user_id: int, username: str | None) -> bool:
    """Check if user is allowed to run batch downloads."""
    from config import settings  # local import to avoid circular
    val = settings.BATCH_ALLOWED_USERS.strip()
    if not val:
        return await _check_db_whitelist(user_id)
    if val == "*":
        return True
    for entry in val.split(","):
        entry = entry.strip()
        if entry.startswith("@"):
            if username and username.lower() == entry[1:].lower():
                return True
        else:
            try:
                if int(entry) == user_id:
                    return True
            except ValueError:
                pass
    return await _check_db_whitelist(user_id)


async def add_batch_whitelist(user_id: int, username: str | None) -> None:
    try:
        async with _pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("""
                    INSERT INTO batch_whitelist (user_id, username)
                    VALUES ($1, $2)
                    ON CONFLICT (user_id) DO UPDATE SET username = EXCLUDED.username
                """, user_id, username)
    except Exception as e:
        log.warning("add_batch_whitelist failed: %s", e)


async def remove_batch_whitelist(user_id: int) -> None:
    try:
        async with _pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM batch_whitelist WHERE user_id = $1", user_id)
    except Exception as e:
        log.warning("remove_batch_whitelist failed: %s", e)


async def get_batch_whitelist() -> list[dict]:
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id, username, added_at FROM batch_whitelist ORDER BY added_at DESC"
            )
            return [{"user_id": r[0], "username": r[1], "added_at": r[2]} for r in rows]
    except Exception as e:
        log.warning("get_batch_whitelist failed: %s", e)
        return []


# ── Batch access requests ─────────────────────────────────────────────────

async def create_batch_request(user_id: int, username: str | None) -> int:
    """Create a new pending batch access request. Returns the new request id, or -1 on error."""
    try:
        async with _pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "INSERT INTO batch_access_requests (user_id, username) VALUES ($1, $2) RETURNING id",
                    user_id, username,
                )
                return row[0]
    except Exception as e:
        log.warning("create_batch_request failed: %s", e)
        return -1


async def get_pending_request(user_id: int) -> dict | None:
    """Return the pending batch access request for a user, or None."""
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT id, user_id, username, status, created_at, admin_msg_id, admin_chat_id
                FROM batch_access_requests
                WHERE user_id = $1 AND status = 'pending'
                ORDER BY created_at DESC LIMIT 1
            """, user_id)
            if not row:
                return None
            return {"id": row[0], "user_id": row[1], "username": row[2], "status": row[3],
                    "created_at": row[4], "admin_msg_id": row[5], "admin_chat_id": row[6]}
    except Exception as e:
        log.warning("get_pending_request failed: %s", e)
        return None


async def get_request_by_id(request_id: int) -> dict | None:
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT id, user_id, username, status, created_at, admin_msg_id, admin_chat_id
                FROM batch_access_requests WHERE id = $1
            """, request_id)
            if not row:
                return None
            return {"id": row[0], "user_id": row[1], "username": row[2], "status": row[3],
                    "created_at": row[4], "admin_msg_id": row[5], "admin_chat_id": row[6]}
    except Exception as e:
        log.warning("get_request_by_id failed: %s", e)
        return None


async def get_pending_requests() -> list[dict]:
    """Return all pending batch access requests ordered by creation time."""
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT id, user_id, username, created_at
                FROM batch_access_requests
                WHERE status = 'pending'
                ORDER BY created_at ASC
            """)
            return [{"id": r[0], "user_id": r[1], "username": r[2], "created_at": r[3]}
                    for r in rows]
    except Exception as e:
        log.warning("get_pending_requests failed: %s", e)
        return []


async def resolve_batch_request(request_id: int, status: str) -> None:
    """Update request status to 'approved' or 'rejected'."""
    try:
        async with _pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE batch_access_requests SET status = $1 WHERE id = $2",
                    status, request_id,
                )
    except Exception as e:
        log.warning("resolve_batch_request failed: %s", e)


async def set_request_admin_msg(request_id: int, admin_msg_id: int, admin_chat_id: int) -> None:
    """Save the admin notification message location for later editing."""
    try:
        async with _pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE batch_access_requests SET admin_msg_id = $1, admin_chat_id = $2 WHERE id = $3",
                    admin_msg_id, admin_chat_id, request_id,
                )
    except Exception as e:
        log.warning("set_request_admin_msg failed: %s", e)


# ── Admin stats ───────────────────────────────────────────────────────────

async def get_admin_stats() -> dict:
    try:
        async with _pool.acquire() as conn:
            result = {}
            for interval, key in [("1 day", "today"), ("7 days", "week")]:
                row = await conn.fetchrow(f"""
                    SELECT
                        COUNT(DISTINCT user_hash),
                        COALESCE(SUM(CASE WHEN action IN ('sc_search','yt_search','sc_batch') AND result='success'
                                         THEN COALESCE(track_count,1) ELSE 0 END), 0),
                        COUNT(CASE WHEN action='sc_batch' AND result IN ('success','stopped') THEN 1 END),
                        COUNT(CASE WHEN result='error' THEN 1 END)
                    FROM events WHERE ts >= NOW() - INTERVAL '{interval}'
                """)
                result[key] = {"users": row[0], "tracks": row[1], "batches": row[2], "errors": row[3]}
            rows = await conn.fetch("""
                SELECT username, SUM(COALESCE(track_count,1)) as total
                FROM events
                WHERE ts >= NOW() - INTERVAL '7 days'
                  AND action IN ('sc_search','yt_search','sc_batch')
                  AND result IN ('success','stopped')
                  AND username IS NOT NULL
                GROUP BY username
                ORDER BY total DESC
                LIMIT 5
            """)
            result["top_users"] = [{"username": r[0], "tracks": r[1]} for r in rows]
            return result
    except Exception as e:
        log.warning("get_admin_stats failed: %s", e)
        return {}


# ── Contact message cooldown ──────────────────────────────────────────────

async def create_contact_message(user_id: int, username: str | None) -> None:
    """Record a new contact message from the user."""
    try:
        async with _pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO contact_messages (user_id, username) VALUES ($1, $2)",
                    user_id, username,
                )
    except Exception as e:
        log.warning("create_contact_message failed: %s", e)


async def get_active_contact(user_id: int) -> dict | None:
    """Return the unanswered contact message sent within the last 24 hours, or None."""
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT id, sent_at FROM contact_messages
                WHERE user_id = $1
                  AND replied = FALSE
                  AND sent_at >= NOW() - INTERVAL '24 hours'
                ORDER BY sent_at DESC LIMIT 1
            """, user_id)
            if not row:
                return None
            return {"id": row[0], "sent_at": row[1]}
    except Exception as e:
        log.warning("get_active_contact failed: %s", e)
        return None


async def mark_contact_replied(user_id: int) -> None:
    """Mark all pending contact messages from user as replied."""
    try:
        async with _pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE contact_messages SET replied = TRUE WHERE user_id = $1 AND replied = FALSE",
                    user_id,
                )
    except Exception as e:
        log.warning("mark_contact_replied failed: %s", e)


async def set_proxy_state(platform: str, active_url: str | None) -> None:
    """Upsert current active proxy URL for 'sc' or 'yt' platform (None = main IP)."""
    try:
        async with _pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO proxy_state (platform, active_url, updated_at)
                VALUES ($1, $2, NOW())
                ON CONFLICT (platform) DO UPDATE SET
                    active_url = EXCLUDED.active_url,
                    updated_at = NOW()
            """, platform, active_url)
    except Exception as e:
        log.warning("set_proxy_state failed: %s", e)


async def get_proxy_states() -> dict:
    """Return {platform: active_url_or_none} dict for all tracked platforms."""
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch("SELECT platform, active_url FROM proxy_state")
            return {r[0]: r[1] for r in rows}
    except Exception as e:
        log.warning("get_proxy_states failed: %s", e)
        return {}


async def get_user_stats(user_id: int) -> dict:
    """Return per-user statistics based on the events table."""
    import hashlib
    user_hash = hashlib.sha256(str(user_id).encode()).hexdigest()[:8]
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT
                    COALESCE(SUM(CASE WHEN action IN ('sc_search','yt_search','ytm_search') AND result='success'
                                     THEN COALESCE(track_count,1) ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN action='sc_batch' AND result IN ('success','stopped')
                                     THEN COALESCE(track_count,0) ELSE 0 END), 0),
                    COUNT(CASE WHEN action='sc_batch' AND result IN ('success','stopped') THEN 1 END),
                    COALESCE(SUM(CASE WHEN action IN ('export_liked','export_playlist','export_by_link','export_filtered')
                                      AND result='success'
                                     THEN COALESCE(track_count,0) ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN action='spotify_export' AND result='success'
                                     THEN COALESCE(track_count,0) ELSE 0 END), 0),
                    MIN(ts)
                FROM events WHERE user_hash = $1
            """, user_hash)

            if not row or row[5] is None:
                return {}

            week_row = await conn.fetchrow("""
                SELECT
                    COALESCE(SUM(CASE WHEN action IN ('sc_search','yt_search','ytm_search') AND result='success'
                                     THEN COALESCE(track_count,1) ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN action='sc_batch' AND result IN ('success','stopped')
                                     THEN COALESCE(track_count,0) ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN action IN ('export_liked','export_playlist','export_by_link','export_filtered')
                                      AND result='success'
                                     THEN COALESCE(track_count,0) ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN action='spotify_export' AND result='success'
                                     THEN COALESCE(track_count,0) ELSE 0 END), 0)
                FROM events WHERE user_hash = $1 AND ts >= NOW() - INTERVAL '7 days'
            """, user_hash)

        return {
            "all": {
                "single":           int(row[0]),
                "batch":            int(row[1]),
                "batches":          int(row[2]),
                "ym_exported":      int(row[3]),
                "spotify_exported": int(row[4]),
                "first_ts":         row[5],
            },
            "week": {
                "single":           int(week_row[0]),
                "batch":            int(week_row[1]),
                "ym_exported":      int(week_row[2]),
                "spotify_exported": int(week_row[3]),
            },
        }
    except Exception as e:
        log.warning("get_user_stats failed: %s", e)
        return {}


async def get_dashboard_stats() -> dict:
    """Summary stats for all dashboard tabs."""
    try:
        async with _pool.acquire() as conn:
            ym = await conn.fetchrow("""
                SELECT
                    COALESCE(SUM(CASE WHEN result='success' THEN COALESCE(track_count,0) ELSE 0 END), 0),
                    COUNT(CASE WHEN result='success' THEN 1 END),
                    COALESCE(SUM(CASE WHEN result='success' AND ts >= NOW() - INTERVAL '7 days'
                                     THEN COALESCE(track_count,0) ELSE 0 END), 0),
                    COUNT(DISTINCT CASE WHEN result='success' THEN user_hash END)
                FROM events
                WHERE action IN ('export_liked','export_playlist','export_by_link','export_filtered')
            """)
            sp = await conn.fetchrow("""
                SELECT
                    COALESCE(SUM(CASE WHEN result='success' THEN COALESCE(track_count,0) ELSE 0 END), 0),
                    COUNT(CASE WHEN result='success' THEN 1 END),
                    COALESCE(SUM(CASE WHEN result='success' AND ts >= NOW() - INTERVAL '7 days'
                                     THEN COALESCE(track_count,0) ELSE 0 END), 0)
                FROM events WHERE action = 'spotify_export'
            """)
            sc = await conn.fetchrow("""
                SELECT
                    COALESCE(SUM(CASE WHEN result IN ('success','stopped') THEN COALESCE(track_count,1) ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN result IN ('success','stopped') AND ts >= NOW() - INTERVAL '7 days'
                                     THEN COALESCE(track_count,1) ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN action IN ('sc_search','sc_batch') AND result IN ('success','stopped')
                                     THEN COALESCE(track_count,1) ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN action IN ('yt_search','ytm_search') AND result IN ('success','stopped')
                                     THEN COALESCE(track_count,1) ELSE 0 END), 0)
                FROM events WHERE action IN ('sc_search','yt_search','ytm_search','sc_batch')
            """)
            active_batches = await conn.fetchval(
                "SELECT COUNT(*) FROM batch_live WHERE status='running'"
            )
        return {
            "ym": {
                "total":  int(ym[0]), "events": int(ym[1]),
                "week":   int(ym[2]), "users":  int(ym[3]),
            },
            "spotify": {
                "total":  int(sp[0]), "events": int(sp[1]),
                "week":   int(sp[2]),
            },
            "sc": {
                "total":          int(sc[0]), "week":      int(sc[1]),
                "sc_tracks":      int(sc[2]), "yt_tracks": int(sc[3]),
                "active_batches": int(active_batches),
            },
        }
    except Exception as e:
        log.warning("get_dashboard_stats failed: %s", e)
        return {}


async def get_cache_stats() -> dict:
    """Stats for the Cache dashboard tab."""
    try:
        async with _pool.acquire() as conn:
            total = int(await conn.fetchval("SELECT COUNT(*) FROM track_cache") or 0)
            source_rows = await conn.fetch("""
                SELECT COALESCE(source, 'unknown') as source, COUNT(*) as cnt
                FROM track_cache GROUP BY source ORDER BY cnt DESC
            """)
            recent = await conn.fetch("""
                SELECT artist, title, source, cached_at
                FROM track_cache
                ORDER BY cached_at DESC LIMIT 50
            """)
        return {
            "total": total,
            "by_source": [{"source": r["source"], "count": int(r["cnt"])} for r in source_rows],
            "recent": [
                {
                    "artist": r["artist"] or "",
                    "title":  r["title"]  or "",
                    "source": r["source"] or "?",
                    "cached_at": r["cached_at"].isoformat() if r["cached_at"] else "",
                }
                for r in recent
            ],
        }
    except Exception as e:
        log.warning("get_cache_stats failed: %s", e)
        return {"total": 0, "by_source": [], "recent": []}


async def get_chart_data(source: str, days: int = 7) -> list[dict]:
    """Per-day track counts for the given source over the last N days (MSK timezone)."""
    _FILTERS = {
        "ym":      "action IN ('export_liked','export_playlist','export_by_link','export_filtered')",
        "spotify": "action = 'spotify_export'",
        "sc":      "action IN ('sc_search','yt_search','ytm_search','sc_batch')",
    }
    filter_sql = _FILTERS.get(source, "")
    if not filter_sql:
        return []
    days = max(1, min(int(days), 365))
    tz = zoneinfo.ZoneInfo("Europe/Moscow")
    today = datetime.now(tz).date()
    start_dt = datetime.combine(today - timedelta(days=days - 1), datetime.min.time(), tzinfo=tz)
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch(f"""
                SELECT DATE(ts AT TIME ZONE 'Europe/Moscow') AS day,
                       COALESCE(SUM(COALESCE(track_count, 1)), 0) AS tracks
                FROM events
                WHERE {filter_sql}
                  AND result IN ('success','stopped')
                  AND ts >= $1
                GROUP BY day ORDER BY day ASC
            """, start_dt)
        day_map = {r[0]: int(r[1]) for r in rows}
        return [
            {
                "day":    (today - timedelta(days=days - 1 - i)).isoformat(),
                "tracks": day_map.get(today - timedelta(days=days - 1 - i), 0),
            }
            for i in range(days)
        ]
    except Exception as e:
        log.warning("get_chart_data failed: %s", e)
        return []


async def get_events_dashboard(limit: int = 50, source: str = "", offset: int = 0, username: str = "") -> list[dict]:
    """Events for the dashboard with source/username filtering and datetime serialization."""
    _SOURCE_FILTERS = {
        "ym":      "('export_liked','export_playlist','export_by_link','export_filtered')",
        "spotify": "('spotify_export')",
        "sc":      "('sc_search','yt_search','ytm_search','sc_batch')",
    }
    try:
        async with _pool.acquire() as conn:
            conditions: list[str] = []
            extra_params: list = []

            if source in _SOURCE_FILTERS:
                conditions.append(f"action IN {_SOURCE_FILTERS[source]}")

            if username:
                extra_params.append(f"%{username.strip()}%")
                conditions.append(f"username ILIKE ${len(extra_params) + 2}")

            where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            rows = await conn.fetch(f"""
                SELECT ts, username, action, result, track_count, detail
                FROM events {where}
                ORDER BY ts DESC LIMIT $1 OFFSET $2
            """, limit, offset, *extra_params)
            return [
                {
                    "ts":          r[0].isoformat() if r[0] else None,
                    "username":    r[1] or "—",
                    "action":      r[2],
                    "result":      r[3],
                    "track_count": r[4],
                    "detail":      r[5],
                }
                for r in rows
            ]
    except Exception as e:
        log.warning("get_events_dashboard failed: %s", e)
        return []


async def get_batch_live_data() -> list[dict]:
    """Currently running batch downloads."""
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT user_label, total, current_idx, current_track, downloaded, status
                FROM batch_live WHERE status = 'running' ORDER BY started_at ASC
            """)
            return [
                {
                    "user_label":    r[0] or "unknown",
                    "total":         r[1] or 0,
                    "current_idx":   r[2] or 0,
                    "current_track": r[3] or "",
                    "downloaded":    r[4] or 0,
                    "status":        r[5],
                }
                for r in rows
            ]
    except Exception as e:
        log.warning("get_batch_live_data failed: %s", e)
        return []


async def get_recent_events(n: int = 20) -> list[dict]:
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT ts, username, user_hash, action, result, track_count, detail
                FROM events ORDER BY ts DESC LIMIT $1
            """, n)
            return [
                {"ts": r[0], "username": r[1], "user_hash": r[2],
                 "action": r[3], "result": r[4], "track_count": r[5], "detail": r[6]}
                for r in rows
            ]
    except Exception as e:
        log.warning("get_recent_events failed: %s", e)
        return []


async def get_users_dashboard() -> list[dict]:
    """User activity stats for the dashboard Users tab."""
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT
                    username,
                    COALESCE(SUM(CASE WHEN action IN ('sc_search','yt_search','sc_batch')
                                          AND result IN ('success','stopped')
                                     THEN COALESCE(track_count,1) ELSE 0 END), 0) AS tracks_total,
                    COALESCE(SUM(CASE WHEN ts >= NOW() - INTERVAL '1 day'
                                          AND action IN ('sc_search','yt_search','sc_batch')
                                          AND result IN ('success','stopped')
                                     THEN COALESCE(track_count,1) ELSE 0 END), 0) AS tracks_today,
                    MAX(ts) AS last_seen,
                    MIN(ts) AS first_seen
                FROM events
                WHERE username IS NOT NULL
                GROUP BY username
                ORDER BY last_seen DESC
                LIMIT 100
            """)
            banned_rows = await conn.fetch(
                "SELECT username FROM banned_users WHERE username IS NOT NULL"
            )
            wl_rows = await conn.fetch(
                "SELECT username FROM batch_whitelist WHERE username IS NOT NULL"
            )
            banned_names = {r[0].lstrip("@").lower() for r in banned_rows}
            wl_names     = {r[0].lstrip("@").lower() for r in wl_rows}

            return [
                {
                    "username":     r[0],
                    "tracks_total": int(r[1]),
                    "tracks_today": int(r[2]),
                    "last_seen":    r[3].isoformat() if r[3] else None,
                    "first_seen":   r[4].isoformat() if r[4] else None,
                    "is_banned":    (r[0] or "").lstrip("@").lower() in banned_names,
                    "in_whitelist": (r[0] or "").lstrip("@").lower() in wl_names,
                }
                for r in rows
            ]
    except Exception as e:
        log.warning("get_users_dashboard failed: %s", e)
        return []


async def get_daily_digest_stats() -> dict:
    """Yesterday's stats for the daily admin digest."""
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT
                    COUNT(DISTINCT user_hash) AS users,
                    COALESCE(SUM(CASE WHEN action IN ('sc_search','yt_search','ytm_search','sc_batch')
                                          AND result IN ('success','stopped')
                                     THEN COALESCE(track_count,1) ELSE 0 END), 0) AS tracks,
                    COUNT(CASE WHEN action='sc_batch' AND result IN ('success','stopped') THEN 1 END) AS batches,
                    COALESCE(SUM(CASE WHEN action IN ('export_liked','export_playlist','export_by_link',
                                                      'export_filtered','spotify_export')
                                          AND result='success'
                                     THEN COALESCE(track_count,0) ELSE 0 END), 0) AS exported,
                    COUNT(CASE WHEN result='error' THEN 1 END) AS errors
                FROM events
                WHERE ts >= NOW() - INTERVAL '1 day'
            """)
            top_rows = await conn.fetch("""
                SELECT username, SUM(COALESCE(track_count,1)) AS total
                FROM events
                WHERE ts >= NOW() - INTERVAL '1 day'
                  AND action IN ('sc_search','yt_search','ytm_search','sc_batch')
                  AND result IN ('success','stopped')
                  AND username IS NOT NULL
                GROUP BY username
                ORDER BY total DESC
                LIMIT 5
            """)
        return {
            "users":     int(row[0]),
            "tracks":    int(row[1]),
            "batches":   int(row[2]),
            "exported":  int(row[3]),
            "errors":    int(row[4]),
            "top_users": [{"username": r[0], "tracks": int(r[1])} for r in top_rows],
        }
    except Exception as e:
        log.warning("get_daily_digest_stats failed: %s", e)
        return {}


async def resolve_user_id_by_username(username: str) -> int | None:
    """Try to find a user_id for a given username by searching known tables."""
    username_clean = username.lstrip("@").lower()
    try:
        async with _pool.acquire() as conn:
            for table in ("batch_whitelist", "banned_users", "batch_access_requests", "contact_messages"):
                row = await conn.fetchrow(
                    f"SELECT user_id FROM {table} WHERE LTRIM(LOWER(username), '@') = $1 LIMIT 1",
                    username_clean,
                )
                if row:
                    return row[0]
    except Exception as e:
        log.warning("resolve_user_id_by_username failed: %s", e)
    return None


async def get_system_stats() -> dict:
    """DB-level system stats for the System dashboard tab."""
    result: dict = {
        "db_size_bytes":    None,
        "tables":           [],
        "events_count":     0,
        "cache_entries":    0,
        "banned_users":     0,
        "whitelist_users":  0,
        "pending_requests": 0,
    }
    try:
        async with _pool.acquire() as conn:
            try:
                db_size = await conn.fetchval("SELECT pg_database_size(current_database())")
                result["db_size_bytes"] = int(db_size or 0)
            except Exception as e:
                log.warning("get_system_stats db_size failed: %s", e)

            try:
                tables = await conn.fetch("""
                    SELECT relname, n_live_tup, pg_total_relation_size(oid)
                    FROM pg_stat_user_tables
                    WHERE schemaname = 'public'
                    ORDER BY n_live_tup DESC
                """)
                result["tables"] = [{"name": r[0], "rows": int(r[1]), "size_bytes": int(r[2])} for r in tables]
            except Exception as e:
                log.warning("get_system_stats tables failed: %s", e)

            try:
                result["events_count"]     = int(await conn.fetchval("SELECT COUNT(*) FROM events") or 0)
                result["cache_entries"]    = int(await conn.fetchval("SELECT COUNT(*) FROM track_cache") or 0)
                result["banned_users"]     = int(await conn.fetchval("SELECT COUNT(*) FROM banned_users") or 0)
                result["whitelist_users"]  = int(await conn.fetchval("SELECT COUNT(*) FROM batch_whitelist") or 0)
                result["pending_requests"] = int(await conn.fetchval(
                    "SELECT COUNT(*) FROM batch_access_requests WHERE status='pending'"
                ) or 0)
            except Exception as e:
                log.warning("get_system_stats counts failed: %s", e)
    except Exception as e:
        log.warning("get_system_stats pool acquire failed: %s", e)
    return result


async def log_rename(
    user_id: int,
    username: str | None,
    original_title: str,
    original_artist: str,
    new_title: str,
    new_artist: str,
) -> None:
    """Insert one row into track_renames."""
    import hashlib
    user_hash = hashlib.sha256(str(user_id).encode()).hexdigest()[:8]
    try:
        async with _pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO track_renames
                    (user_hash, username, original_title, original_artist, new_title, new_artist)
                VALUES ($1, $2, $3, $4, $5, $6)
            """, user_hash, username, original_title, original_artist, new_title, new_artist)
    except Exception as e:
        log.warning("log_rename failed: %s", e)


async def get_renames_dashboard(limit: int = 30, offset: int = 0) -> list[dict]:
    """Return recent track renames for the dashboard."""
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT ts, username, original_title, original_artist, new_title, new_artist
                FROM track_renames
                ORDER BY ts DESC
                LIMIT $1 OFFSET $2
            """, limit, offset)
            return [dict(r) for r in rows]
    except Exception as e:
        log.warning("get_renames_dashboard failed: %s", e)
        return []


async def cleanup_old_batch_live() -> int:
    """Delete finished batch_live records older than 7 days. Returns count deleted."""
    try:
        async with _pool.acquire() as conn:
            result = await conn.execute("""
                DELETE FROM batch_live
                WHERE status != 'running'
                  AND finished_at < NOW() - INTERVAL '7 days'
            """)
            count = int(result.split()[-1]) if result else 0
            if count:
                log.info("cleanup_old_batch_live: deleted %d stale records", count)
            return count
    except Exception as e:
        log.warning("cleanup_old_batch_live failed: %s", e)
        return 0

async def get_object_key(file_id: str) -> str | None:
    """Return the S3 object_key for a given Telegram file_id, or None if not stored."""
    try:
        async with _pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT object_key FROM user_track_history WHERE file_id = $1 AND object_key IS NOT NULL LIMIT 1",
                file_id,
            )
    except Exception as e:
        log.warning("get_object_key failed: %s", e)
        return None


async def save_object_key(file_id: str, object_key: str) -> None:
    """Attach an S3 object_key to all user_track_history rows with the given file_id."""
    try:
        async with _pool.acquire() as conn:
            await conn.execute(
                "UPDATE user_track_history SET object_key = $1 WHERE file_id = $2",
                object_key, file_id,
            )
    except Exception as e:
        log.warning("save_object_key failed: %s", e)


async def delete_track_from_history(user_id: int, file_id: str) -> None:
    try:
        async with _pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM user_track_history WHERE user_id = $1 AND file_id = $2",
                    user_id, file_id,
                )
                await conn.execute(
                    "DELETE FROM user_favorites WHERE user_id = $1 AND file_id = $2",
                    user_id, file_id,
                )
                await conn.execute("""
                    DELETE FROM user_playlist_tracks pt
                    USING user_playlists p
                    WHERE pt.playlist_id = p.id AND p.user_id = $1 AND pt.file_id = $2
                """, user_id, file_id)
    except Exception as e:
        log.warning('delete_track_from_history failed: %s', e)


# ── Mini App Favorites & Playlists ────────────────────────────────────────

async def set_track_favorite(user_id: int, file_id: str, favorite: bool) -> bool:
    try:
        async with _pool.acquire() as conn:
            if favorite:
                await conn.execute("""
                    INSERT INTO user_favorites (user_id, file_id)
                    VALUES ($1, $2)
                    ON CONFLICT (user_id, file_id) DO NOTHING
                """, user_id, file_id)
            else:
                await conn.execute(
                    "DELETE FROM user_favorites WHERE user_id = $1 AND file_id = $2",
                    user_id, file_id,
                )
            return True
    except Exception as e:
        log.warning("set_track_favorite failed: %s", e)
        return False


async def get_user_playlists(user_id: int) -> list[dict]:
    try:
        async with _pool.acquire() as conn:
            pl_rows = await conn.fetch("""
                SELECT id, name, created_at
                FROM user_playlists
                WHERE user_id = $1
                ORDER BY created_at DESC, id DESC
            """, user_id)
            if not pl_rows:
                return []
            tr_rows = await conn.fetch("""
                SELECT pt.playlist_id, pt.file_id
                FROM user_playlist_tracks pt
                JOIN user_playlists p ON p.id = pt.playlist_id
                WHERE p.user_id = $1
                ORDER BY pt.position ASC, pt.added_at ASC
            """, user_id)
            tracks_by_pl: dict[int, list[str]] = {}
            for r in tr_rows:
                tracks_by_pl.setdefault(int(r["playlist_id"]), []).append(r["file_id"])
            return [
                {
                    "id": int(r["id"]),
                    "name": r["name"],
                    "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                    "file_ids": tracks_by_pl.get(int(r["id"]), []),
                    "track_count": len(tracks_by_pl.get(int(r["id"]), [])),
                }
                for r in pl_rows
            ]
    except Exception as e:
        log.warning("get_user_playlists failed: %s", e)
        return []


async def create_user_playlist(user_id: int, name: str) -> dict | None:
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow("""
                INSERT INTO user_playlists (user_id, name)
                VALUES ($1, $2)
                RETURNING id, name, created_at
            """, user_id, name)
            if not row:
                return None
            return {
                "id": int(row["id"]),
                "name": row["name"],
                "created_at": row["created_at"].isoformat() if row["created_at"] else None,
                "file_ids": [],
                "track_count": 0,
            }
    except Exception as e:
        log.warning("create_user_playlist failed: %s", e)
        return None


async def rename_user_playlist(user_id: int, playlist_id: int, name: str) -> bool:
    try:
        async with _pool.acquire() as conn:
            res = await conn.execute(
                "UPDATE user_playlists SET name = $1 WHERE id = $2 AND user_id = $3",
                name, playlist_id, user_id,
            )
            return res.endswith("1")
    except Exception as e:
        log.warning("rename_user_playlist failed: %s", e)
        return False


async def delete_user_playlist(user_id: int, playlist_id: int) -> bool:
    try:
        async with _pool.acquire() as conn:
            res = await conn.execute(
                "DELETE FROM user_playlists WHERE id = $1 AND user_id = $2",
                playlist_id, user_id,
            )
            return res.endswith("1")
    except Exception as e:
        log.warning("delete_user_playlist failed: %s", e)
        return False


async def add_track_to_playlist(user_id: int, playlist_id: int, file_id: str) -> bool:
    try:
        async with _pool.acquire() as conn:
            async with conn.transaction():
                owner = await conn.fetchval(
                    "SELECT user_id FROM user_playlists WHERE id = $1",
                    playlist_id,
                )
                if owner != user_id:
                    return False
                next_pos = await conn.fetchval(
                    "SELECT COALESCE(MAX(position) + 1, 0) FROM user_playlist_tracks WHERE playlist_id = $1",
                    playlist_id,
                )
                await conn.execute("""
                    INSERT INTO user_playlist_tracks (playlist_id, file_id, position)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (playlist_id, file_id) DO NOTHING
                """, playlist_id, file_id, int(next_pos or 0))
                return True
    except Exception as e:
        log.warning("add_track_to_playlist failed: %s", e)
        return False


async def remove_track_from_playlist(user_id: int, playlist_id: int, file_id: str) -> bool:
    try:
        async with _pool.acquire() as conn:
            res = await conn.execute("""
                DELETE FROM user_playlist_tracks pt
                USING user_playlists p
                WHERE pt.playlist_id = p.id
                  AND p.id = $1
                  AND p.user_id = $2
                  AND pt.file_id = $3
            """, playlist_id, user_id, file_id)
            return not res.endswith("0")
    except Exception as e:
        log.warning("remove_track_from_playlist failed: %s", e)
        return False
