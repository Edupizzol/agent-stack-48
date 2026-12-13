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

from server.receipts.model import METRICS, Receipt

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


def check_metric(country: str, metric: str | None, *, available: tuple[str, ...] | None = None, tool: str = "") -> str:
    """Return the metric to use: `metric`, or the country's default when None.

    `available` narrows the country's metrics for one tool. A metric the source does
    not have raises BadParams: it is never swapped for another one.
    """
    known = METRICS[country]
    allowed = available or known
    if metric is None:
        return allowed[0]
    if not isinstance(metric, str) or metric.strip().lower() not in known:
        raise BadParams(f"metric {metric!r} does not exist for {country}; use one of: {', '.join(known)}")
    metric = metric.strip().lower()
    if metric not in allowed:
        where = f" in {tool}" if tool else ""
        raise BadParams(f"metric {metric!r} is not available for {country}{where}; use one of: {', '.join(allowed)}")
    return metric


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


DEFAULT_CACHE_TTL_SECONDS = 6 * 3600


def _cache_ttl() -> float:
    """Validade do cache em segundos (SPENDPROOF_HTTP_CACHE_TTL, padrão 6 h; 0 = não expira)."""
    raw = os.environ.get("SPENDPROOF_HTTP_CACHE_TTL", "").strip()
    try:
        return float(raw) if raw else DEFAULT_CACHE_TTL_SECONDS
    except ValueError:
        return DEFAULT_CACHE_TTL_SECONDS


def _cache_fresh(path: Path) -> bool:
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return False
    ttl = _cache_ttl()
    return ttl <= 0 or age <= ttl


def _cache_write(path: Path, data: bytes) -> None:
    """Grava atomicamente: pedidos simultâneos nunca leem um arquivo pela metade."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _request_url(method: str, url: str, params: dict | None) -> str:
    try:
        return str(httpx.Request(method, url, params=params).url)
    except Exception:  # noqa: BLE001 - só serve para o recibo
        return url


def _timeout_message(url: str, timeout: float) -> str:
    host = httpx.URL(url).host or url
    return (
        f"A fonte de dados {host} não respondeu em {timeout:g} s. "
        "Ela pode estar lenta ou fora do ar; tente de novo em instantes."
    )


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
    so the demo does not depend on the network and repeated questions do not hit
    the public APIs again. Raw bytes are cached, so the receipt hash stays
    identical. Entries expire after SPENDPROOF_HTTP_CACHE_TTL seconds (default
    6 h; 0 = never). A timeout is retried once, then raised as UpstreamError with
    a message fit for the end user.
    """
    path = _cache_dir() / f"{_cache_key(method, url, params, json_body)}.bin"
    cache = _cache_enabled(use_cache)
    if cache and path.exists() and _cache_fresh(path):
        try:
            raw = path.read_bytes()
        except OSError:
            raw = None
        if raw is not None:
            return HttpResult(
                method, _request_url(method, url, params), params or {}, json_body, 200, raw, True
            )

    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    last_exc: Exception | None = None
    timeouts = 0
    for attempt in range(retries):
        try:
            resp = httpx.request(
                method, url, params=params, json=json_body, headers=hdrs, timeout=timeout
            )
        except httpx.TimeoutException as exc:
            # Esperar o timeout 3 vezes deixaria o usuário minutos parado.
            timeouts += 1
            last_exc = exc
            if timeouts >= 2:
                raise UpstreamError(_timeout_message(url, timeout)) from exc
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
                    try:
                        _cache_write(path, resp.content)
                    except OSError:
                        pass  # cache é só otimização; nunca derruba a resposta
                return HttpResult(
                    method, str(resp.request.url), params or {}, json_body, resp.status_code, resp.content
                )
        if attempt < retries - 1:
            time.sleep(2**attempt)
    if isinstance(last_exc, AdapterError):
        raise last_exc
    if isinstance(last_exc, httpx.TimeoutException):
        raise UpstreamError(_timeout_message(url, timeout)) from last_exc
    raise UpstreamError(f"{url} failed after {retries} attempts: {last_exc}")


class SpendingAdapter(Protocol):
    """Implemented by USAspending (A3) and Portal da Transparência (A6).

    Each method returns (result, receipts): `result` follows the `result` shape of
    the matching tool in contracts/tools.md, and `receipts` are NOT saved yet
    (the tool layer saves them). Errors are raised as AdapterError subclasses.
    """

    country: str  # "US" or "BR"

    # `metric` is None for the country's default; an unavailable metric raises BadParams.
    def search_spending(
        self, *, query: str, fiscal_year: int, agency: str | None, limit: int, metric: str | None = None
    ) -> tuple[dict, list[Receipt]]: ...

    def agency_summary(self, *, agency: str, fiscal_year: int, metric: str | None = None) -> tuple[dict, list[Receipt]]: ...

    def top_recipients(
        self, *, fiscal_year: int, agency: str | None, query: str | None, limit: int, metric: str | None = None
    ) -> tuple[dict, list[Receipt]]: ...
