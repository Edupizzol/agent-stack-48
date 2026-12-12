"""Thin async HTTP client for the Sandcovery Ephemeral Boxes REST API.

Uses ``httpx`` directly against ``https://www.sandcovery.com/api/v1`` (OpenAPI 3.1.0)
so that no extra dependency is needed and the client can be cleanly swapped for a fake
in unit tests.

Security properties enforced by this client:
- Host environment variables are never forwarded to the sandbox (neither at creation
  nor at command execution).
- Network policy is explicit, set by ``SANDCOVERY_DENY_NETWORK`` (default ``0``).
  With ``1`` the client sends ``egress: {"mode": "deny_all"}`` and, if no provider can
  enforce it, creation fails closed with HTTP 422 ``unsupported``. The default is ``0``
  because the free Amazon EC2 pool Sandcovery pays for only supports ``allow_all``
  (tested 2026-12-12: ``deny_all`` -> 422 with ``options: []``). The compute tool
  compensates: no secrets or host env reach the sandbox, inputs are public data, the
  runner blocks Python sockets, and TTL/timeout are short.
- Every sandbox is created with a bounded ``ttl_seconds`` as server-side teardown
  backstop in addition to explicit ``destroy()`` calls.
- Missing ``SANDCOVERY_API_KEY`` always fails with ``SandboxConfigError``; there is
  never a local execution fallback.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

DEFAULT_BASE_URL = "https://www.sandcovery.com/api/v1"
DEFAULT_SLUG = "sandcovery/2x4:cheapest"
MIN_TTL_SECONDS = 60


class SandboxError(RuntimeError):
    """Base exception for sandbox client errors."""


class SandboxConfigError(SandboxError):
    """Raised when the sandbox client is misconfigured (e.g. missing API key)."""


class SandboxAPIError(SandboxError):
    """Raised when the Sandcovery HTTP API returns a non-2xx error response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class SandboxTimeoutError(SandboxError, TimeoutError):
    """Raised when a command running in the sandbox exceeds its timeout."""


@dataclass(frozen=True)
class ExecResult:
    """Result of executing a command inside a sandbox."""

    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int | None = None


class SandboxClient(Protocol):
    """Protocol for an isolated remote sandbox capable of running untrusted code."""

    async def create(
        self,
        *,
        ttl_seconds: int = 120,
        deny_network: bool = True,
    ) -> str:
        """Create an ephemeral sandbox and return its identifier."""
        ...

    async def write_file(
        self,
        sandbox_id: str,
        path: str,
        content: bytes,
    ) -> None:
        """Upload raw bytes to ``path`` inside the sandbox."""
        ...

    async def exec(
        self,
        sandbox_id: str,
        command: str,
        *,
        cwd: str | None = None,
        timeout_seconds: int = 10,
    ) -> ExecResult:
        """Execute ``command`` inside the sandbox without passing host env vars."""
        ...

    async def destroy(self, sandbox_id: str) -> None:
        """Destroy the sandbox."""
        ...


class SandcoveryClient:
    """Async REST client for Sandcovery Ephemeral Boxes."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        slug: str = DEFAULT_SLUG,
        deny_network: bool | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.slug = slug
        if deny_network is None:
            deny_network = os.environ.get("SANDCOVERY_DENY_NETWORK", "0").strip() == "1"
        self.deny_network = deny_network
        self._external_client = http_client

    def _resolve_api_key(self) -> str:
        key = self._api_key if self._api_key is not None else os.environ.get("SANDCOVERY_API_KEY", "")
        key = key.strip()
        if not key:
            raise SandboxConfigError(
                "SANDCOVERY_API_KEY is not set; refusing to execute code without an isolated Sandcovery sandbox."
            )
        return key

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._resolve_api_key()}"}
        if extra:
            headers.update(extra)
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        content: bytes | None = None,
        timeout: httpx.Timeout | float = 30.0,
    ) -> httpx.Response:
        url = f"{self.base_url}{path}"
        if self._external_client is not None:
            return await self._external_client.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                content=content,
                timeout=timeout,
            )
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                content=content,
            )

    @staticmethod
    def _raise_for_status(response: httpx.Response, *, action: str) -> None:
        if 200 <= response.status_code < 300:
            return
        error_code: str | None = None
        detail = response.text.strip()
        body: Any = None
        try:
            body = response.json()
            if isinstance(body, dict):
                raw_code = body.get("error")
                raw_msg = body.get("message")
                if isinstance(raw_code, str):
                    error_code = raw_code
                if isinstance(raw_msg, str) and raw_msg.strip():
                    detail = raw_msg.strip()
        except ValueError:
            pass
        code_part = f" ({error_code})" if error_code else ""
        # Resposta completa (inclui "options" com os slugs que funcionam num 422 unsupported).
        full = json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else detail
        raise SandboxAPIError(
            f"Sandcovery {action} failed with HTTP {response.status_code}{code_part}: {detail[:300]} | response: {full[:4000]}",
            status_code=response.status_code,
            error_code=error_code,
        )

    async def create(
        self,
        *,
        ttl_seconds: int = 120,
        deny_network: bool | None = None,
    ) -> str:
        """Create an ephemeral sandbox and return its ``sbx_...`` ID.

        Never forwards host environment variables. Sets ``egress: {"mode": "deny_all"}``
        only when network blocking is enabled (``SANDCOVERY_DENY_NETWORK=1``).
        """
        ttl = max(MIN_TTL_SECONDS, int(ttl_seconds))
        effective_deny = self.deny_network if deny_network is None else deny_network

        payload: dict[str, Any] = {
            "slug": self.slug,
            "ttl_seconds": ttl,
        }
        if effective_deny:
            payload["egress"] = {"mode": "deny_all"}

        headers = self._auth_headers({"Idempotency-Key": str(uuid.uuid4())})
        try:
            response = await self._request(
                "POST",
                "/sandboxes",
                headers=headers,
                json_body=payload,
                timeout=httpx.Timeout(60.0, connect=15.0),
            )
        except httpx.TimeoutException as exc:
            raise SandboxTimeoutError("Timed out while creating Sandcovery sandbox.") from exc
        except httpx.HTTPError as exc:
            raise SandboxError(f"Network error while creating Sandcovery sandbox: {exc}") from exc

        self._raise_for_status(response, action="create sandbox")
        data = response.json()
        sandbox_id = data.get("id") if isinstance(data, dict) else None
        if not isinstance(sandbox_id, str) or not sandbox_id:
            raise SandboxError("Sandcovery create response did not include a valid sandbox id.")
        return sandbox_id

    async def write_file(
        self,
        sandbox_id: str,
        path: str,
        content: bytes,
    ) -> None:
        """Upload raw bytes to ``path`` via ``PUT /sandboxes/{id}/files/content``."""
        headers = self._auth_headers({"Content-Type": "application/octet-stream"})
        try:
            response = await self._request(
                "PUT",
                f"/sandboxes/{sandbox_id}/files/content",
                headers=headers,
                params={"path": path},
                content=content,
                timeout=httpx.Timeout(30.0, connect=15.0),
            )
        except httpx.TimeoutException as exc:
            raise SandboxTimeoutError(f"Timed out uploading file {path!r} to sandbox.") from exc
        except httpx.HTTPError as exc:
            raise SandboxError(f"Network error uploading file {path!r} to sandbox: {exc}") from exc

        self._raise_for_status(response, action=f"upload file {path!r}")

    async def exec(
        self,
        sandbox_id: str,
        command: str,
        *,
        cwd: str | None = None,
        timeout_seconds: int = 10,
    ) -> ExecResult:
        """Run a command inside the sandbox with a strict timeout and no host env."""
        timeout_int = max(1, int(timeout_seconds))
        payload: dict[str, Any] = {
            "command": command,
            "timeout_seconds": timeout_int,
        }
        if cwd is not None:
            payload["cwd"] = cwd

        headers = self._auth_headers()
        # Give Sandcovery room to kill the process at timeout_seconds and return exit 137.
        http_timeout = httpx.Timeout(float(timeout_int) + 15.0, connect=15.0)
        try:
            response = await self._request(
                "POST",
                f"/sandboxes/{sandbox_id}/exec",
                headers=headers,
                json_body=payload,
                timeout=http_timeout,
            )
        except httpx.TimeoutException as exc:
            raise SandboxTimeoutError(
                f"Sandbox command timed out after {timeout_int}s."
            ) from exc
        except httpx.HTTPError as exc:
            raise SandboxError(f"Network error executing command in sandbox: {exc}") from exc

        self._raise_for_status(response, action="exec command")
        data = response.json()
        if not isinstance(data, dict) or "exit_code" not in data:
            raise SandboxError("Sandcovery exec response was missing required fields.")

        exit_code = int(data["exit_code"])
        stdout = str(data.get("stdout", ""))
        stderr = str(data.get("stderr", ""))
        duration_ms = data.get("duration_ms")

        # Per Sandcovery docs, commands killed at timeout_seconds return HTTP 200 with exit_code 137.
        if exit_code == 137:
            raise SandboxTimeoutError(
                f"Sandbox command exceeded timeout of {timeout_int}s (killed with exit code 137)."
            )

        return ExecResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=int(duration_ms) if isinstance(duration_ms, int) else None,
        )

    async def destroy(self, sandbox_id: str) -> None:
        """Destroy the sandbox via ``DELETE /sandboxes/{id}``."""
        headers = self._auth_headers()
        try:
            response = await self._request(
                "DELETE",
                f"/sandboxes/{sandbox_id}",
                headers=headers,
                timeout=httpx.Timeout(30.0, connect=15.0),
            )
        except httpx.TimeoutException as exc:
            raise SandboxTimeoutError(f"Timed out destroying sandbox {sandbox_id}.") from exc
        except httpx.HTTPError as exc:
            raise SandboxError(f"Network error destroying sandbox {sandbox_id}: {exc}") from exc

        # Destroying a sandbox that no longer exists is idempotent for cleanup purposes.
        if response.status_code == 404:
            return
        self._raise_for_status(response, action=f"destroy sandbox {sandbox_id}")
