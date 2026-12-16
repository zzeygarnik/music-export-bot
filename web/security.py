"""Unified web security primitives for Dashboard, Mini App, OAuth, and Proxy APIs."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from aiohttp import web as aiohttp_web

from config import settings
from utils import db

log = logging.getLogger(__name__)

DASH_SESSION_COOKIE = "dashboard_auth"
DASH_SESSION_PREFIX = "dash:sess:"
DASH_SESSION_TTL = 86400 * 30

PLAYER_SESSION_COOKIE = "player_session"
PLAYER_SESSION_PREFIX = "player:sess:"
PLAYER_SESSION_TTL = 86400
PWA_SESSION_TTL = 86400 * 90

PLAYER_MAGIC_PREFIX = "player:magic:"
PLAYER_MAGIC_TTL = 180

SPOTIFY_OAUTH_PREFIX = "spotify_oauth:"
SPOTIFY_OAUTH_TTL = 600

_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks5"})

DASHBOARD_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data:; "
    "connect-src 'self' ws: wss:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


def _is_loopback_remote(remote: str | None) -> bool:
    if not remote:
        return False
    try:
        ip = ipaddress.ip_address(remote)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return ip.is_loopback
    except ValueError:
        return False


def is_https_request(request: aiohttp_web.Request) -> bool:
    """Return True if the request arrived over HTTPS (directly or via local reverse proxy)."""
    if request.scheme == "https":
        return True
    if _is_loopback_remote(request.remote):
        proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        return proto == "https"
    return False


def get_client_ip(request: aiohttp_web.Request) -> str:
    """Resolve real client IP without trusting spoofable leftmost X-Forwarded-For values.

    Behind local Caddy/nginx on loopback, the proxy appends the real client IP to the
    right end of X-Forwarded-For; taking the rightmost entry prevents clients from
    bypassing login rate limits by prepending arbitrary X-Forwarded-For headers.
    """
    if _is_loopback_remote(request.remote):
        fwd = request.headers.get("X-Forwarded-For", "")
        if fwd:
            parts = [p.strip() for p in fwd.split(",") if p.strip()]
            if parts:
                return parts[-1]
        real_ip = request.headers.get("X-Real-IP", "").strip()
        if real_ip:
            return real_ip
    return request.remote or "unknown"


class SlidingWindowRateLimiter:
    """Bounded in-memory sliding-window rate limiter with stale-key eviction."""

    def __init__(self, max_requests: int, window_seconds: int, *, max_keys: int = 10_000) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._hits: dict[str, list[float]] = {}
        self._last_prune: float = 0.0

    def _prune(self, now: float) -> None:
        if len(self._hits) < self.max_keys and (now - self._last_prune) < self.window_seconds:
            return
        cutoff = now - self.window_seconds
        stale = [k for k, vals in self._hits.items() if not vals or vals[-1] <= cutoff]
        for k in stale:
            del self._hits[k]
        # Hard cap safeguard under synthetic key-flooding
        if len(self._hits) > self.max_keys:
            overflow = len(self._hits) - self.max_keys
            for k in list(self._hits.keys())[:overflow]:
                del self._hits[k]
        self._last_prune = now

    def is_limited(self, key: str | int, *, now: float | None = None) -> tuple[bool, int]:
        """Return (blocked, seconds_until_reset) without recording a new hit."""
        ts = time.time() if now is None else now
        self._prune(ts)
        k = str(key)
        cutoff = ts - self.window_seconds
        recent = [t for t in self._hits.get(k, []) if t > cutoff]
        if recent:
            self._hits[k] = recent
        else:
            self._hits.pop(k, None)
        if len(recent) >= self.max_requests:
            wait = max(1, int(self.window_seconds - (ts - recent[0])) + 1)
            return True, wait
        return False, 0

    def record(self, key: str | int, *, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        self._prune(ts)
        k = str(key)
        cutoff = ts - self.window_seconds
        recent = [t for t in self._hits.get(k, []) if t > cutoff]
        recent.append(ts)
        self._hits[k] = recent

    def check_and_record(self, key: str | int, *, now: float | None = None) -> bool:
        """Return True if request should be blocked; otherwise record and return False."""
        blocked, _ = self.is_limited(key, now=now)
        if blocked:
            return True
        self.record(key, now=now)
        return False

    def clear(self) -> None:
        self._hits.clear()


login_limiter = SlidingWindowRateLimiter(max_requests=5, window_seconds=600)
player_api_limiter = SlidingWindowRateLimiter(max_requests=60, window_seconds=60)
player_media_limiter = SlidingWindowRateLimiter(max_requests=180, window_seconds=60)


# ── Telegram WebApp initData ──────────────────────────────────────────────────

def validate_tg_init_data(
    init_data: str,
    bot_token: str | None = None,
    *,
    max_age: int = 86400,
    max_future_skew: int = 300,
    now: float | None = None,
) -> int | None:
    """Validate Telegram WebApp initData HMAC and auth_date freshness. Returns user_id or None."""
    if not init_data:
        return None
    token = settings.BOT_TOKEN if bot_token is None else bot_token
    if not token:
        return None
    try:
        params = dict(parse_qsl(init_data, strict_parsing=True))
        hash_value = params.pop("hash", None)
        if not hash_value:
            return None
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        computed = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(computed, hash_value):
            return None

        raw_auth_date = params.get("auth_date")
        if not raw_auth_date:
            log.warning("initData missing auth_date")
            return None
        auth_date = int(raw_auth_date)
        ts = time.time() if now is None else now
        if ts - auth_date > max_age or auth_date - ts > max_future_skew:
            log.warning("initData expired or skewed auth_date=%s now=%s", auth_date, int(ts))
            return None

        user = json.loads(params.get("user", "{}"))
        uid = user.get("id")
        if isinstance(uid, bool) or not uid:
            return None
        uid_int = int(uid)
        return uid_int if uid_int > 0 else None
    except Exception as exc:
        log.warning("validate_tg_init_data error: %s", exc)
        return None


async def create_player_session(
    redis,
    user_id: int,
    *,
    ttl: int = PLAYER_SESSION_TTL,
    pwa: bool = False,
) -> str:
    """Create a random Mini App / PWA session token in Redis bound to user_id."""
    sid = secrets.token_urlsafe(32)
    value = f"{user_id}:pwa" if pwa else str(user_id)
    await redis.set(f"{PLAYER_SESSION_PREFIX}{sid}", value, ex=ttl)
    return sid


async def resolve_player_session(redis, sid: str) -> int | None:
    if not redis or not sid or len(sid) < 20:
        return None
    try:
        key = f"{PLAYER_SESSION_PREFIX}{sid}"
        raw = await redis.get(key)
        if not raw:
            return None
        s = str(raw)
        uid_part, _, mode = s.partition(":")
        if not uid_part.isdigit():
            return None
        if mode == "pwa" and hasattr(redis, "expire"):
            try:
                await redis.expire(key, PWA_SESSION_TTL)
            except Exception:
                pass
        return int(uid_part)
    except Exception as exc:
        log.warning("resolve_player_session failed: %s", exc)
        return None


async def create_player_magic_token(redis, user_id: int, *, ttl: int = PLAYER_MAGIC_TTL) -> str:
    """Create a single-use short-lived token to sign into the standalone PWA browser."""
    token = secrets.token_urlsafe(32)
    await redis.set(f"{PLAYER_MAGIC_PREFIX}{token}", str(user_id), ex=ttl)
    return token


async def consume_player_magic_token(redis, token: str) -> int | None:
    """Atomically consume a single-use PWA magic token. Returns user_id or None."""
    if not redis or not token or len(token) < 20:
        return None
    key = f"{PLAYER_MAGIC_PREFIX}{token}"
    try:
        if hasattr(redis, "getdel"):
            raw = await redis.getdel(key)
        else:
            raw = await redis.get(key)
            if raw is not None:
                await redis.delete(key)
        return int(raw) if raw and str(raw).isdigit() else None
    except Exception as exc:
        log.warning("consume_player_magic_token failed: %s", exc)
        return None


async def authenticate_player_request(
    request: aiohttp_web.Request,
    *,
    allow_query_tma: bool = False,
    media: bool = False,
) -> tuple[int | None, aiohttp_web.Response | None]:
    """Authenticate a Mini App request, enforce ban check and per-user rate limit.

    Auth precedence:
      1. HttpOnly player_session cookie (Redis-backed)
      2. X-Tg-Init-Data header
      3. ?tma= query string only when explicitly enabled (retired in Stage 3)
    """
    user_id: int | None = None
    sid = request.cookies.get(PLAYER_SESSION_COOKIE, "")
    if sid:
        user_id = await resolve_player_session(request.app.get("redis"), sid)
    if not user_id:
        init_data = request.headers.get("X-Tg-Init-Data", "")
        if not init_data and allow_query_tma:
            init_data = request.query.get("tma", "")
        if init_data:
            user_id = validate_tg_init_data(init_data)

    if not user_id:
        return None, aiohttp_web.Response(
            status=401, text='{"error":"unauthorized"}', content_type="application/json",
        )

    if user_id != settings.ADMIN_ID:
        try:
            if await db.is_banned(user_id):
                return None, aiohttp_web.Response(
                    status=403, text='{"error":"banned"}', content_type="application/json",
                )
        except Exception as exc:
            log.warning("authenticate_player_request ban check failed: %s", exc)

    limiter = player_media_limiter if media else player_api_limiter
    if limiter.check_and_record(user_id):
        return None, aiohttp_web.Response(
            status=429, text='{"error":"rate_limited"}', content_type="application/json",
        )

    return user_id, None


# ── Dashboard sessions & CSRF ─────────────────────────────────────────────────

def verify_dashboard_token(candidate: str, expected: str | None = None) -> bool:
    """Constant-time comparison of the shared dashboard login token."""
    target = settings.DASHBOARD_TOKEN if expected is None else expected
    if not candidate or not target:
        return False
    return hmac.compare_digest(candidate, target)


async def create_dashboard_session(redis, *, ttl: int = DASH_SESSION_TTL) -> str:
    """Create a random revocable dashboard session ID in Redis."""
    sid = secrets.token_urlsafe(32)
    await redis.set(f"{DASH_SESSION_PREFIX}{sid}", "1", ex=ttl)
    return sid


async def check_dashboard_auth(request: aiohttp_web.Request) -> bool:
    """Verify the dashboard session cookie against Redis (fails closed)."""
    if not settings.DASHBOARD_TOKEN:
        return False
    sid = request.cookies.get(DASH_SESSION_COOKIE, "")
    if not sid or len(sid) < 20:
        return False
    redis = request.app.get("redis")
    if redis is None:
        return False
    try:
        return bool(await redis.exists(f"{DASH_SESSION_PREFIX}{sid}"))
    except Exception as exc:
        log.warning("check_dashboard_auth Redis error: %s", exc)
        return False


async def revoke_dashboard_session(request: aiohttp_web.Request) -> None:
    sid = request.cookies.get(DASH_SESSION_COOKIE, "")
    redis = request.app.get("redis")
    if sid and redis is not None:
        try:
            await redis.delete(f"{DASH_SESSION_PREFIX}{sid}")
        except Exception as exc:
            log.warning("revoke_dashboard_session Redis error: %s", exc)


def canonical_origin(raw: str) -> str | None:
    """Parse an Origin or Referer URL into canonical lowercase 'scheme://host[:port]'."""
    if not raw:
        return None
    try:
        p = urlsplit(raw.strip())
    except ValueError:
        return None
    scheme = p.scheme.lower()
    if scheme not in ("http", "https") or not p.hostname:
        return None
    host = p.hostname.lower()
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    try:
        port = p.port
    except ValueError:
        return None
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _allowed_origins_for_request(
    request: aiohttp_web.Request,
    extra_origins: set[str] | None = None,
) -> set[str]:
    allowed: set[str] = set()
    if settings.WEBHOOK_URL:
        orig = canonical_origin(settings.WEBHOOK_URL)
        if orig:
            allowed.add(orig)
    scheme = "https" if is_https_request(request) else request.scheme.lower()
    host = request.host
    if _is_loopback_remote(request.remote):
        fwd_host = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
        if fwd_host:
            host = fwd_host
    if host:
        orig = canonical_origin(f"{scheme}://{host}")
        if orig:
            allowed.add(orig)
    if extra_origins:
        for item in extra_origins:
            orig = canonical_origin(item)
            if orig:
                allowed.add(orig)
    return allowed


def check_csrf(
    request: aiohttp_web.Request,
    *,
    allowed_origins: set[str] | None = None,
) -> bool:
    """Strict exact-origin CSRF check (also valid behind local reverse proxy).

    Unlike the previous implementation, loopback remote addresses are NOT exempt:
    Caddy/nginx always connect from 127.0.0.1, so exempting loopback disabled CSRF.
    """
    raw = request.headers.get("Origin") or request.headers.get("Referer", "")
    req_origin = canonical_origin(raw)
    if not req_origin:
        return False
    expected = _allowed_origins_for_request(request, allowed_origins)
    return req_origin in expected


# ── Proxy masking & SSRF protection ───────────────────────────────────────────

def mask_proxy_url(url: str) -> str:
    """Mask proxy credentials for safe display in APIs, WebSockets, and logs."""
    if not url:
        return url
    try:
        p = urlsplit(url)
        if not p.hostname:
            return url
        if p.username is not None or p.password is not None:
            host = f"[{p.hostname}]" if ":" in p.hostname else p.hostname
            user_part = f"{p.username}:***" if p.username else "***"
            netloc = f"{user_part}@{host}"
            if p.port is not None:
                netloc += f":{p.port}"
            return urlunsplit((p.scheme, netloc, p.path, p.query, p.fragment))
    except Exception:
        pass
    return url


def _is_disallowed_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def is_safe_proxy_url(url: str) -> tuple[bool, str]:
    """Validate proxy URL syntax and reject loopback/private/link-local SSRF targets."""
    try:
        p = urlsplit(url)
    except ValueError:
        return False, "Invalid proxy URL"

    scheme = p.scheme.lower()
    if scheme not in _ALLOWED_PROXY_SCHEMES:
        return False, "Unsupported proxy scheme"
    host = (p.hostname or "").strip()
    if not host:
        return False, "Missing proxy host"
    try:
        port = p.port
    except ValueError:
        return False, "Invalid proxy port"
    if port is not None and not (1 <= port <= 65535):
        return False, "Invalid proxy port"

    # Literal IP check first
    try:
        if _is_disallowed_ip(host):
            return False, "Private or loopback proxy host is not allowed"
        return True, ""
    except ValueError:
        pass

    # Hostname: resolve and verify every address is public
    if host.lower() in ("localhost", "localhost.localdomain"):
        return False, "Private or loopback proxy host is not allowed"
    try:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, port or 80, type=socket.SOCK_STREAM)
    except OSError:
        return False, "Could not resolve proxy host"
    if not infos:
        return False, "Could not resolve proxy host"
    for info in infos:
        addr = info[4][0]
        try:
            if _is_disallowed_ip(addr):
                return False, "Proxy host resolves to private or loopback address"
        except ValueError:
            return False, "Invalid resolved proxy address"
    return True, ""


# ── Safe static asset resolution ──────────────────────────────────────────────

def resolve_asset_path(base_dir: str | Path, filename: str) -> Path | None:
    """Resolve `filename` strictly inside `base_dir`, preventing path traversal."""
    if not filename or "\x00" in filename:
        return None
    try:
        base = Path(base_dir).resolve()
        target = (base / filename).resolve()
        if target == base or not target.is_relative_to(base):
            return None
        if not target.is_file():
            return None
        return target
    except (OSError, ValueError):
        return None


# ── Spotify OAuth single-use nonce ────────────────────────────────────────────

async def create_spotify_oauth_state(redis, user_id: int, *, ttl: int = SPOTIFY_OAUTH_TTL) -> str:
    nonce = secrets.token_urlsafe(24)
    await redis.set(f"{SPOTIFY_OAUTH_PREFIX}{nonce}", str(user_id), ex=ttl)
    return nonce


async def consume_spotify_oauth_state(redis, state: str) -> int | None:
    if not redis or not state or len(state) < 16:
        return None
    key = f"{SPOTIFY_OAUTH_PREFIX}{state}"
    try:
        if hasattr(redis, "getdel"):
            raw = await redis.getdel(key)
        else:
            raw = await redis.get(key)
            if raw is not None:
                await redis.delete(key)
        return int(raw) if raw and str(raw).isdigit() else None
    except Exception as exc:
        log.warning("consume_spotify_oauth_state error: %s", exc)
        return None


# ── Security headers middleware ───────────────────────────────────────────────

@aiohttp_web.middleware
async def security_headers_middleware(
    request: aiohttp_web.Request,
    handler,
) -> aiohttp_web.StreamResponse:
    try:
        resp = await handler(request)
    except aiohttp_web.HTTPException as exc:
        resp = exc
        _apply_security_headers(request.path, resp)
        raise
    _apply_security_headers(request.path, resp)
    return resp


def _apply_security_headers(path: str, resp: aiohttp_web.StreamResponse) -> None:
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if path == "/dashboard" or path.startswith("/dashboard/"):
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Content-Security-Policy", DASHBOARD_CSP)
