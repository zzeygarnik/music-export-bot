"""Shared aiohttp ClientSession lifecycle helper for web handlers."""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

import aiohttp
from aiohttp import web as aiohttp_web


class HttpClientHolder:
    """Mutable holder stored on the aiohttp Application before freeze()."""

    def __init__(self) -> None:
        self.session: aiohttp.ClientSession | None = None

    async def start(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            connector = aiohttp.TCPConnector(limit=64, ttl_dns_cache=300)
            self.session = aiohttp.ClientSession(
                connector=connector,
                timeout=aiohttp.ClientTimeout(total=60),
            )
        return self.session

    async def close(self) -> None:
        if self.session is not None and not self.session.closed:
            await self.session.close()
        self.session = None


HTTP_CLIENT_KEY = aiohttp_web.AppKey("http_client", HttpClientHolder)


def setup_http_client(app: aiohttp_web.Application) -> None:
    holder = HttpClientHolder()
    app[HTTP_CLIENT_KEY] = holder

    async def _ctx(_app: aiohttp_web.Application):
        await holder.start()
        try:
            yield
        finally:
            await holder.close()

    app.cleanup_ctx.append(_ctx)


@asynccontextmanager
async def http_session_ctx(
    app: aiohttp_web.Application,
    *,
    timeout: aiohttp.ClientTimeout | None = None,
) -> AsyncIterator[aiohttp.ClientSession]:
    """Yield the shared app ClientSession, or a transient session in isolated tests."""
    holder = app.get(HTTP_CLIENT_KEY)
    if holder is not None and holder.session is not None and not holder.session.closed:
        yield holder.session
        return
    async with aiohttp.ClientSession(timeout=timeout or aiohttp.ClientTimeout(total=60)) as sess:
        yield sess
