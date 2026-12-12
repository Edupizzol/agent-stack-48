"""Shared adapter contract and HTTP helper for SpendProof data sources.

Used by USAspending (A3), Portal da Transparência (A6) and BCB PTAX (A7).
Change only via a PR reviewed by both team members.

Tool modules convention: every module in server/tools/ that exposes MCP tools
defines `register(mcp) -> None`, which calls `mcp.tool()` on its public functions.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from server.receipts.model import Receipt

USER_AGENT = "SpendProof/0.1 (+https://github.com/Edupizzol/agent-stack-48)"


class AdapterError(Exception):
    """Base error. `code` maps to the error codes in contracts/tools.md."""

    code = "upstream_error"


class NotFound(AdapterError):
    code = "not_found"


class BadParams(AdapterError):
    code = "bad_params"


class UpstreamError(AdapterError):
    code = "upstream_error"


class RateLimited(AdapterError):
    code = "rate_limited"


@dataclass
class HttpResult:
    method: str
    url: str
    params: dict[str, Any] = field(default_factory=dict)
    body: Any = None
    status: int = 200
    raw: bytes = b""
    from_cache: bool = False

    def json(self) -> Any:
        return json.loads(self.raw)


def _cache_dir() -> Path:
    return Path(os.environ.get("SPENDPROOF_CACHE_DIR", "./data/http-cache"))


def _cache_enabled(use_cache: bool | None) -> bool:
    if use_cache is not None:
        return use_cache
    return os.environ.get("SPENDPROOF_HTTP_CACHE", "0") == "1"


def _cache_key(method: str, url: str, params: dict | None, body: Any) -> str:
    payload = json.dumps(
        {"m": method, "u": url, "p": params or {}, "b": body}, sort_keys=True, default=str
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def http_request(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    retries: int = 3,
    use_cache: bool | None = None,
) -> HttpResult:
    """HTTP call with retry/backoff and an optional on-disk cache of raw bytes.

    The cache is off unless SPENDPROOF_HTTP_CACHE=1 (or use_cache=True). It exists
    so the demo does not depend on the network. Raw bytes are cached, so the
    receipt hash stays identical.
    """
    path = _cache_dir() / f"{_cache_key(method, url, params, json_body)}.bin"
    cache = _cache_enabled(use_cache)
    if cache and path.exists():
        return HttpResult(method, url, params or {}, json_body, 200, path.read_bytes(), True)

    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            resp = httpx.request(
                method, url, params=params, json=json_body, headers=hdrs, timeout=timeout
            )
        except httpx.HTTPError as exc:
            last_exc = exc
        else:
            if resp.status_code == 429:
                last_exc = RateLimited(f"{url} returned 429")
            elif resp.status_code == 404:
                raise NotFound(f"{url} returned 404")
            elif 400 <= resp.status_code < 500:
                raise BadParams(f"{url} returned {resp.status_code}: {resp.text[:200]}")
            elif resp.status_code >= 500:
                last_exc = UpstreamError(f"{url} returned {resp.status_code}")
            else:
                if cache:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(resp.content)
                return HttpResult(
                    method, str(resp.request.url), params or {}, json_body, resp.status_code, resp.content
                )
        if attempt < retries - 1:
            time.sleep(2**attempt)
    if isinstance(last_exc, AdapterError):
        raise last_exc
    raise UpstreamError(f"{url} failed after {retries} attempts: {last_exc}")


class SpendingAdapter(Protocol):
    """Implemented by USAspending (A3) and Portal da Transparência (A6).

    Each method returns (result, receipts): `result` follows the `result` shape of
    the matching tool in contracts/tools.md, and `receipts` are NOT saved yet
    (the tool layer saves them). Errors are raised as AdapterError subclasses.
    """

    country: str  # "US" or "BR"

    def search_spending(
        self, *, query: str, fiscal_year: int, agency: str | None, limit: int
    ) -> tuple[dict, list[Receipt]]: ...

    def agency_summary(self, *, agency: str, fiscal_year: int) -> tuple[dict, list[Receipt]]: ...

    def top_recipients(
        self, *, fiscal_year: int, agency: str | None, query: str | None, limit: int
    ) -> tuple[dict, list[Receipt]]: ...
