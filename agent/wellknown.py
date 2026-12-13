"""Descoberta somente-leitura de servidores MCP via Wellknown (B6, issue #14).

Consulta apenas ``wellknown.network`` (MCP ``resolve_agent`` + ``check_status`` e
API ``GET /api/v1/agents/<handle>/tools``). Nunca conecta a servidores terceiros
nem envia ``WELLKNOWN_API_KEY`` para fora de ``wellknown.network``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from agent.tools_bridge import result_payload

log = logging.getLogger("spendproof.wellknown")

WELLKNOWN_MCP_URL = "https://wellknown.network/mcp"
WELLKNOWN_API_BASE = "https://wellknown.network/api/v1"
WELLKNOWN_WEB_BASE = "https://wellknown.network/agents"
DEFAULT_TIMEOUT = 5.0
DEFAULT_LIMIT = 3
DEFAULT_MIN_SCORE = 0.30
NO_TOOL_FOUND = "No free, live tool for this was found in the Wellknown index."

# Qualquer menção a pagamento nas tools ou no resumo descarta o candidato.
_PAYMENT_RE = re.compile(r"\b(?:x402|price|prices|pricing|paid)\b", re.IGNORECASE)


@dataclass
class DiscoveredServer:
    """Servidor MCP descoberto no Wellknown e filtrado para sugestão (não executado)."""

    handle: str
    status: str
    wellknown_url: str
    tools: list[str] = field(default_factory=list)
    availability_30d: str = "n/a"

    def to_event_data(self) -> dict[str, Any]:
        return {
            "handle": self.handle,
            "status": self.status,
            "wellknown_url": self.wellknown_url,
            "tools": list(self.tools),
        }


# ``None`` = Wellknown indisponível (sem seção); ``[]`` = nenhum candidato passou nos filtros.
Discoverer = Callable[[list[str]], Awaitable[list[DiscoveredServer] | None]]


def is_wellknown_url(url: str) -> bool:
    """Confere se ``url`` aponta para ``wellknown.network`` sobre HTTPS."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (host == "wellknown.network" or host.endswith(".wellknown.network"))


def auth_headers(url: str, api_key: str | None) -> dict[str, str]:
    """Devolve o cabeçalho Bearer apenas para URLs de ``wellknown.network``."""
    key = (api_key or "").strip()
    if key and is_wellknown_url(url):
        return {"Authorization": f"Bearer {key}"}
    return {}


def _is_spendproof(handle: str, candidate: dict[str, Any]) -> bool:
    fields = (
        handle,
        str(candidate.get("name") or ""),
        str(candidate.get("publisherName") or ""),
    )
    return any("spendproof" in f.lower() for f in fields)


def _mentions_payment(candidate: dict[str, Any], tools: list[dict[str, Any]]) -> bool:
    parts: list[str] = [str(candidate.get("summary") or "")]
    pricing = candidate.get("pricing")
    if pricing:
        parts.append(json.dumps(pricing, ensure_ascii=False, default=str))
    for tool in tools:
        parts.append(str(tool.get("name") or ""))
        parts.append(str(tool.get("description") or ""))
        schema = tool.get("inputSchema")
        if schema:
            parts.append(json.dumps(schema, ensure_ascii=False, default=str))
    return any(_PAYMENT_RE.search(p) for p in parts if p)


def _format_availability_30d(status_data: dict[str, Any]) -> str:
    rel = status_data.get("reliability")
    if not isinstance(rel, dict):
        return "n/a"
    rate = rel.get("successRate")
    ok_count = rel.get("okCount")
    probes = rel.get("probes")
    if isinstance(rate, (int, float)) and not isinstance(rate, bool):
        pct = f"{rate * 100:.1f}".removesuffix(".0") + "%"
        if isinstance(ok_count, int) and isinstance(probes, int) and probes > 0:
            return f"{pct} ({ok_count}/{probes} probes in 30d)"
        return f"{pct} (30d)"
    return "n/a"


def _parse_mcp_json(result: Any) -> dict[str, Any] | None:
    if bool(getattr(result, "isError", False)):
        return None
    payload = result_payload(result)
    return payload if isinstance(payload, dict) else None


def format_suggestions(servers: list[DiscoveredServer] | None) -> str:
    """Formata a seção separada de sugestões para anexar ao texto da resposta.

    ``None`` (Wellknown fora do ar) não gera seção; lista vazia gera uma linha dizendo
    que nada grátis e live foi encontrado.
    """
    if servers is None:
        return ""
    if not servers:
        return NO_TOOL_FOUND
    lines = ["Suggested external tools (not called, no SpendProof receipt):"]
    for srv in servers:
        tools_part = f" — tools: {', '.join(srv.tools[:5])}" if srv.tools else ""
        lines.append(
            f"- {srv.handle} (status: {srv.status}, 30d availability: {srv.availability_30d})"
            f"{tools_part} — {srv.wellknown_url}"
        )
    return "\n".join(lines)


SessionFactory = Callable[[str, dict[str, str], float], AbstractAsyncContextManager[Any]]
HttpGet = Callable[[str, dict[str, str], float], Awaitable[dict[str, Any] | None]]


@asynccontextmanager
async def _default_mcp_session(url: str, headers: dict[str, str], timeout: float):
    async with streamablehttp_client(
        url,
        headers=headers or None,
        timeout=timeout,
        sse_read_timeout=timeout,
    ) as (read, write, _get_session_id):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def _default_http_get(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any] | None:
    async with httpx.AsyncClient(headers=headers, timeout=timeout) as client:
        resp = await client.get(url)
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None


def _env_timeout() -> float:
    raw = os.environ.get("SPENDPROOF_WELLKNOWN_TIMEOUT", "").strip()
    try:
        val = float(raw) if raw else DEFAULT_TIMEOUT
        return val if val > 0 else DEFAULT_TIMEOUT
    except ValueError:
        return DEFAULT_TIMEOUT


def _env_min_score() -> float:
    raw = os.environ.get("SPENDPROOF_WELLKNOWN_MIN_SCORE", "").strip()
    try:
        return float(raw) if raw else DEFAULT_MIN_SCORE
    except ValueError:
        return DEFAULT_MIN_SCORE


def _score(candidate: dict[str, Any]) -> float | None:
    raw = candidate.get("score")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def _env_enabled() -> bool:
    raw = os.environ.get("SPENDPROOF_WELLKNOWN_ENABLED", "").strip().lower()
    if not raw:
        return True
    return raw not in {"0", "false", "no", "off"}


class WellknownClient:
    """Cliente enxuto para descobrir servidores MCP no Wellknown sem executá-los."""

    def __init__(
        self,
        *,
        mcp_url: str = WELLKNOWN_MCP_URL,
        api_base: str = WELLKNOWN_API_BASE,
        api_key: str | None = None,
        timeout: float | None = None,
        limit: int = DEFAULT_LIMIT,
        min_score: float | None = None,
        session_factory: SessionFactory = _default_mcp_session,
        http_get: HttpGet = _default_http_get,
    ) -> None:
        self.mcp_url = mcp_url
        self.api_base = api_base.rstrip("/")
        self.api_key = os.environ.get("WELLKNOWN_API_KEY", "").strip() if api_key is None else api_key
        self.timeout = _env_timeout() if timeout is None else timeout
        self.limit = limit
        self.min_score = _env_min_score() if min_score is None else min_score
        self._session_factory = session_factory
        self._http_get = http_get

    async def discover(self, capabilities: list[str]) -> list[DiscoveredServer] | None:
        """Busca servidores MCP livres e seguros para ``capabilities``.

        Qualquer erro ou timeout devolve ``None`` sem interromper o agente.
        """
        cleaned = [c.strip() for c in capabilities if isinstance(c, str) and c.strip()]
        if not cleaned:
            return []
        try:
            async with asyncio.timeout(self.timeout):
                return await self._discover_inner(cleaned)
        except BaseException as exc:  # noqa: BLE001 - ExceptionGroup do anyio incluso
            if isinstance(exc, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
                raise
            log.warning("Wellknown discovery falhou (%s: %s); seguindo sem sugestão.", type(exc).__name__, exc)
            return None

    async def _discover_inner(self, capabilities: list[str]) -> list[DiscoveredServer]:
        mcp_headers = auth_headers(self.mcp_url, self.api_key)
        seen_handles: set[str] = set()
        found: list[DiscoveredServer] = []

        async with self._session_factory(self.mcp_url, mcp_headers, self.timeout) as session:
            for need in capabilities:
                resolved = _parse_mcp_json(
                    await session.call_tool(
                        "resolve_agent",
                        {
                            "need": need,
                            "protocols": ["mcp"],
                            "requireLive": True,
                            "remoteOnly": True,
                            "limit": self.limit,
                        },
                    )
                )
                if not resolved:
                    continue
                candidates = resolved.get("candidates")
                if not isinstance(candidates, list):
                    continue

                for cand in candidates:
                    if not isinstance(cand, dict):
                        continue
                    handle = str(cand.get("handle") or "").strip()
                    if not handle or handle in seen_handles:
                        continue
                    seen_handles.add(handle)
                    if _is_spendproof(handle, cand):
                        continue
                    score = _score(cand)
                    if score is None or score < self.min_score:
                        continue

                    server = await self._inspect_candidate(session, handle, cand)
                    if server is not None:
                        found.append(server)

        return found

    async def _inspect_candidate(
        self, session: Any, handle: str, candidate: dict[str, Any]
    ) -> DiscoveredServer | None:
        tools_url = f"{self.api_base}/agents/{quote(handle, safe='')}/tools"
        tools_headers = auth_headers(tools_url, self.api_key)
        tools_doc = await self._http_get(tools_url, tools_headers, self.timeout)
        if not isinstance(tools_doc, dict):
            return None
        current = tools_doc.get("current")
        if not isinstance(current, dict):
            return None

        hidden = current.get("hiddenText")
        if not isinstance(hidden, dict) or hidden.get("level") != "none":
            return None

        raw_tools = current.get("tools")
        tools_list = [t for t in raw_tools if isinstance(t, dict)] if isinstance(raw_tools, list) else []
        if _mentions_payment(candidate, tools_list):
            return None

        status_doc = _parse_mcp_json(await session.call_tool("check_status", {"idOrHandle": handle}))
        if not status_doc:
            return None
        status = str(status_doc.get("status") or candidate.get("status") or "unknown")
        if status != "live":
            return None

        tool_names = [str(t["name"]) for t in tools_list if isinstance(t.get("name"), str) and t["name"].strip()]
        return DiscoveredServer(
            handle=handle,
            status=status,
            wellknown_url=f"{WELLKNOWN_WEB_BASE}/{quote(handle, safe='')}",
            tools=tool_names,
            availability_30d=_format_availability_30d(status_doc),
        )


async def default_discover(capabilities: list[str]) -> list[DiscoveredServer] | None:
    """Descoberta padrão usada pelo núcleo quando ``missing_capabilities`` não está vazio."""
    if not _env_enabled():
        return None
    return await WellknownClient().discover(capabilities)
