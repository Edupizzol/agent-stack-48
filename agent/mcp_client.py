"""Cliente MCP (SDK 1.x, Streamable HTTP)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

DEFAULT_URL = "http://localhost:8000/mcp"


def default_url() -> str:
    return os.environ.get("SPENDPROOF_MCP_URL") or DEFAULT_URL


@asynccontextmanager
async def connect(url: str | None = None) -> AsyncIterator[ClientSession]:
    """Abre uma sessão MCP já inicializada. Sem ``url``, usa ``SPENDPROOF_MCP_URL``."""
    async with streamablehttp_client(url or default_url()) as (read, write, _get_session_id):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session
