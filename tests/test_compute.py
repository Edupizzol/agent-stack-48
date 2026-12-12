"""Unit and optional integration tests for ``server.tools.compute`` and ``SandcoveryClient``."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.tools.compute import (
    DEFAULT_MAX_CODE_BYTES,
    DEFAULT_MAX_STDOUT_BYTES,
    CodeTooLargeError,
    ComputeExecutionError,
    ComputeOutputError,
    ComputeTimeoutError,
    StdoutTooLargeError,
    UnknownReceiptError,
    compute,
)
from server.tools.sandcovery_client import (
    ExecResult,
    SandboxConfigError,
    SandboxTimeoutError,
    SandcoveryClient,
)

RCPT_ID_RE = re.compile(r"^rcpt_[0-9a-f]{8}$")


class FakeReceiptStore:
    """In-memory ``ReceiptStore`` fake for unit tests."""

    def __init__(self, initial: dict[str, dict[str, Any]] | None = None) -> None:
        self._items: dict[str, dict[str, Any]] = dict(initial or {})
        self.saved_ids: list[str] = []

    def get(self, receipt_id: str, /) -> dict[str, Any] | None:
        return self._items.get(receipt_id)

    def save(self, receipt: dict[str, Any], /) -> None:
        self._items[receipt["id"]] = receipt
        self.saved_ids.append(receipt["id"])


ExecHandler = Callable[[dict[str, bytes], str, str | None, int], ExecResult]


class FakeSandboxClient:
    """In-memory ``SandboxClient`` fake — never runs user code locally via exec/subprocess."""

    def __init__(self, handler: ExecHandler) -> None:
        self._handler = handler
        self._counter = 0
        self.created: list[dict[str, Any]] = []
        self.destroyed: list[str] = []
        self.files: dict[str, dict[str, bytes]] = {}
        self.commands: list[dict[str, Any]] = []

    async def create(
        self,
        *,
        ttl_seconds: int = 120,
        deny_network: bool = True,
    ) -> str:
        self._counter += 1
        sandbox_id = f"sbx_fake_{self._counter}"
        self.created.append(
            {
                "id": sandbox_id,
                "ttl_seconds": ttl_seconds,
                "deny_network": deny_network,
            }
        )
        self.files[sandbox_id] = {}
        return sandbox_id

    async def write_file(self, sandbox_id: str, path: str, content: bytes) -> None:
        self.files[sandbox_id][path] = content

    async def exec(
        self,
        sandbox_id: str,
        command: str,
        *,
        cwd: str | None = None,
        timeout_seconds: int = 20,
    ) -> ExecResult:
        self.commands.append(
            {
                "sandbox_id": sandbox_id,
                "command": command,
                "cwd": cwd,
                "timeout_seconds": timeout_seconds,
            }
        )
        return self._handler(self.files[sandbox_id], command, cwd, timeout_seconds)

    async def destroy(self, sandbox_id: str) -> None:
        self.destroyed.append(sandbox_id)


def _sample_receipt(
    receipt_id: str,
    amount: float,
    *,
    label: str = "NASA obligations",
    currency: str = "USD",
    metric: str = "obligated",
    period: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": receipt_id,
        "kind": "source",
        "source": "usaspending",
        "retrieved_at": "2026-12-12T15:00:00Z",
        "values": [
            {
                "label": label,
                "amount": amount,
                "currency": currency,
                "metric": metric,
                "period": period or {"type": "fiscal_year", "value": 2025},
            }
        ],
        "derived": None,
    }


def test_compute_simple_sum_creates_derived_receipt() -> None:
    r1 = _sample_receipt("rcpt_11111111", 100.5, label="Agency A")
    r2 = _sample_receipt("rcpt_22222222", 49.5, label="Agency B")
    store = FakeReceiptStore({"rcpt_11111111": r1, "rcpt_22222222": r2})

    code = (
        "import json\n"
        "with open('inputs.json') as f:\n"
        "    data = json.load(f)\n"
        "total = sum(v['amount'] for vals in data.values() for v in vals)\n"
        "print(json.dumps({'total': total}))\n"
    )

    def handler(files: dict[str, bytes], command: str, cwd: str | None, timeout: int) -> ExecResult:
        assert cwd == "/tmp/spendproof"
        assert command == "python3 script.py"
        assert timeout == 20
        assert files["/tmp/spendproof/script.py"] == code.encode("utf-8")
        inputs = json.loads(files["/tmp/spendproof/inputs.json"].decode("utf-8"))
        assert set(inputs.keys()) == {"rcpt_11111111", "rcpt_22222222"}
        total = sum(item["amount"] for vals in inputs.values() for item in vals)
        return ExecResult(exit_code=0, stdout=json.dumps({"total": total}) + "\n", stderr="")

    sandbox = FakeSandboxClient(handler)

    output = asyncio.run(
        compute(["rcpt_11111111", "rcpt_22222222"], code, receipts=store, sandbox=sandbox)
    )

    # Exact return shape from contract
    assert set(output.keys()) == {"result", "stdout", "receipt_ids"}
    assert output["result"] == {"total": 150.0}
    assert output["stdout"] == '{"total": 150.0}\n'
    assert len(output["receipt_ids"]) == 1

    new_id = output["receipt_ids"][0]
    assert RCPT_ID_RE.match(new_id)

    # Derived receipt saved in store with matching sha256 and unanimous metadata
    saved = store.get(new_id)
    assert saved is not None
    assert saved["id"] == new_id
    assert saved["kind"] == "derived"
    assert saved["source"] == "sandcovery"
    assert saved["retrieved_at"].endswith("Z")
    assert saved["derived"] == {
        "inputs": ["rcpt_11111111", "rcpt_22222222"],
        "code": code,
        "stdout_sha256": hashlib.sha256(output["stdout"].encode("utf-8")).hexdigest(),
    }
    assert saved["values"] == [
        {
            "label": "total",
            "amount": 150.0,
            "currency": "USD",
            "metric": "obligated",
            "period": {"type": "fiscal_year", "value": 2025},
        }
    ]

    # Sandbox created with network disabled and destroyed after execution
    assert len(sandbox.created) == 1
    assert sandbox.created[0]["deny_network"] is True
    assert sandbox.destroyed == [sandbox.created[0]["id"]]


def test_compute_timeout_raises_and_destroys_sandbox() -> None:
    store = FakeReceiptStore({"rcpt_aaaaaaaa": _sample_receipt("rcpt_aaaaaaaa", 10.0)})

    def handler(_files: dict[str, bytes], _cmd: str, _cwd: str | None, timeout: int) -> ExecResult:
        raise SandboxTimeoutError(f"killed after {timeout}s")

    sandbox = FakeSandboxClient(handler)

    with pytest.raises(ComputeTimeoutError, match="timeout"):
        asyncio.run(
            compute(
                ["rcpt_aaaaaaaa"],
                "import time; time.sleep(999)",
                receipts=store,
                sandbox=sandbox,
                timeout_seconds=2,
            )
        )

    assert len(sandbox.created) == 1
    assert sandbox.destroyed == [sandbox.created[0]["id"]]
    assert store.saved_ids == []


def test_compute_timeout_exit_code_137_destroys_sandbox() -> None:
    store = FakeReceiptStore({"rcpt_aaaaaaaa": _sample_receipt("rcpt_aaaaaaaa", 10.0)})

    def handler(_files: dict[str, bytes], _cmd: str, _cwd: str | None, _timeout: int) -> ExecResult:
        return ExecResult(exit_code=137, stdout="", stderr="Killed")

    sandbox = FakeSandboxClient(handler)

    with pytest.raises(ComputeTimeoutError, match="137"):
        asyncio.run(
            compute(["rcpt_aaaaaaaa"], "while True: pass", receipts=store, sandbox=sandbox)
        )

    assert sandbox.destroyed == [sandbox.created[0]["id"]]
    assert store.saved_ids == []


def test_compute_host_env_vars_never_enter_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_sandcovery = "ak_super_secret_sandcovery_key"
    secret_gemini = "gemini_super_secret_key"
    monkeypatch.setenv("SANDCOVERY_API_KEY", secret_sandcovery)
    monkeypatch.setenv("GEMINI_API_KEY", secret_gemini)

    store = FakeReceiptStore({"rcpt_aaaaaaaa": _sample_receipt("rcpt_aaaaaaaa", 42.0)})
    code = (
        "import json, os\n"
        "print(json.dumps({\n"
        "    'sandcovery': os.environ.get('SANDCOVERY_API_KEY'),\n"
        "    'gemini': os.environ.get('GEMINI_API_KEY'),\n"
        "}))\n"
    )

    # Simulated remote sandbox environment (does NOT inherit host os.environ)
    isolated_sandbox_env = {"PATH": "/usr/local/bin:/usr/bin:/bin"}

    def handler(files: dict[str, bytes], command: str, _cwd: str | None, _timeout: int) -> ExecResult:
        # Verify nothing uploaded or passed in command leaked host secrets
        for blob in files.values():
            assert secret_sandcovery.encode() not in blob
            assert secret_gemini.encode() not in blob
        assert secret_sandcovery not in command
        assert secret_gemini not in command

        observed = {
            "sandcovery": isolated_sandbox_env.get("SANDCOVERY_API_KEY"),
            "gemini": isolated_sandbox_env.get("GEMINI_API_KEY"),
        }
        return ExecResult(exit_code=0, stdout=json.dumps(observed) + "\n", stderr="")

    sandbox = FakeSandboxClient(handler)
    output = asyncio.run(compute(["rcpt_aaaaaaaa"], code, receipts=store, sandbox=sandbox))

    assert output["result"] == {"sandcovery": None, "gemini": None}
    assert secret_sandcovery not in output["stdout"]
    assert secret_gemini not in output["stdout"]
    assert sandbox.destroyed == [sandbox.created[0]["id"]]


def test_compute_stdout_too_large_raises_and_destroys_sandbox() -> None:
    store = FakeReceiptStore({"rcpt_aaaaaaaa": _sample_receipt("rcpt_aaaaaaaa", 1.0)})
    oversized_stdout = json.dumps({"pad": "x" * (DEFAULT_MAX_STDOUT_BYTES + 100)})

    def handler(_files: dict[str, bytes], _cmd: str, _cwd: str | None, _timeout: int) -> ExecResult:
        return ExecResult(exit_code=0, stdout=oversized_stdout, stderr="")

    sandbox = FakeSandboxClient(handler)

    with pytest.raises(StdoutTooLargeError, match="exceeds limit"):
        asyncio.run(
            compute(["rcpt_aaaaaaaa"], "print('x' * 100000)", receipts=store, sandbox=sandbox)
        )

    assert len(sandbox.created) == 1
    assert sandbox.destroyed == [sandbox.created[0]["id"]]
    assert store.saved_ids == []


def test_compute_unknown_receipt_fails_without_creating_sandbox() -> None:
    store = FakeReceiptStore({"rcpt_11111111": _sample_receipt("rcpt_11111111", 10.0)})

    def handler(_files: dict[str, bytes], _cmd: str, _cwd: str | None, _timeout: int) -> ExecResult:
        raise AssertionError("Sandbox exec must not be called for unknown receipt")

    sandbox = FakeSandboxClient(handler)

    with pytest.raises(UnknownReceiptError, match="rcpt_deadbeef"):
        asyncio.run(
            compute(
                ["rcpt_11111111", "rcpt_deadbeef"],
                "print(1)",
                receipts=store,
                sandbox=sandbox,
            )
        )

    assert sandbox.created == []
    assert sandbox.destroyed == []
    assert store.saved_ids == []


def test_compute_code_too_large_fails_without_creating_sandbox() -> None:
    store = FakeReceiptStore({"rcpt_11111111": _sample_receipt("rcpt_11111111", 10.0)})
    sandbox = FakeSandboxClient(
        lambda *_args: ExecResult(exit_code=0, stdout="1\n", stderr="")
    )

    oversized_code = "# " + ("a" * DEFAULT_MAX_CODE_BYTES)
    with pytest.raises(CodeTooLargeError, match="exceeds limit"):
        asyncio.run(compute(["rcpt_11111111"], oversized_code, receipts=store, sandbox=sandbox))

    assert sandbox.created == []
    assert store.saved_ids == []


def test_compute_nonzero_exit_and_invalid_json_do_not_save_receipt() -> None:
    store = FakeReceiptStore({"rcpt_11111111": _sample_receipt("rcpt_11111111", 10.0)})

    failing_sandbox = FakeSandboxClient(
        lambda *_args: ExecResult(exit_code=1, stdout="", stderr="ZeroDivisionError")
    )
    with pytest.raises(ComputeExecutionError, match="ZeroDivisionError"):
        asyncio.run(compute(["rcpt_11111111"], "1 / 0", receipts=store, sandbox=failing_sandbox))
    assert failing_sandbox.destroyed == [failing_sandbox.created[0]["id"]]
    assert store.saved_ids == []

    bad_json_sandbox = FakeSandboxClient(
        lambda *_args: ExecResult(exit_code=0, stdout="not json\n", stderr="")
    )
    with pytest.raises(ComputeOutputError, match="valid JSON"):
        asyncio.run(
            compute(["rcpt_11111111"], "print('not json')", receipts=store, sandbox=bad_json_sandbox)
        )
    assert bad_json_sandbox.destroyed == [bad_json_sandbox.created[0]["id"]]
    assert store.saved_ids == []


def test_compute_does_not_mix_different_input_metrics() -> None:
    r1 = _sample_receipt("rcpt_11111111", 100.0, metric="obligated")
    r2 = _sample_receipt("rcpt_22222222", 80.0, metric="outlay")
    store = FakeReceiptStore({"rcpt_11111111": r1, "rcpt_22222222": r2})
    sandbox = FakeSandboxClient(
        lambda *_args: ExecResult(exit_code=0, stdout="20.0\n", stderr="")
    )

    output = asyncio.run(
        compute(["rcpt_11111111", "rcpt_22222222"], "print(20.0)", receipts=store, sandbox=sandbox)
    )
    saved = store.get(output["receipt_ids"][0])
    assert saved is not None
    assert saved["values"][0]["amount"] == 20.0
    assert saved["values"][0]["metric"] is None


def test_sandcovery_http_client_protocol_and_security_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify SandcoveryClient sends deny_all egress, no env vars, timeout, and destroys."""
    monkeypatch.setenv("SANDCOVERY_API_KEY", "ak_test_key")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini_secret_should_never_be_sent")

    seen: list[tuple[str, str, dict[str, Any] | None]] = []

    def transport_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer ak_test_key"

        if request.method == "POST" and request.url.path == "/api/v1/sandboxes":
            assert "idempotency-key" in request.headers
            body = json.loads(request.content.decode("utf-8"))
            seen.append(("POST", request.url.path, body))
            assert body["egress"] == {"mode": "deny_all"}
            assert "env" not in body
            assert "gemini_secret_should_never_be_sent" not in request.content.decode("utf-8")
            return httpx.Response(201, json={"id": "sbx_test_123", "status": "running"})

        if request.method == "PUT" and request.url.path == "/api/v1/sandboxes/sbx_test_123/files/content":
            path_param = request.url.params["path"]
            seen.append(("PUT", path_param, None))
            assert "gemini_secret_should_never_be_sent" not in request.content.decode("utf-8")
            assert "ak_test_key" not in request.content.decode("utf-8")
            return httpx.Response(
                200,
                json={
                    "name": path_param.split("/")[-1],
                    "path": path_param,
                    "size_bytes": len(request.content),
                    "type": "file",
                    "modified_at": "2026-12-12T16:00:00.000Z",
                },
            )

        if request.method == "POST" and request.url.path == "/api/v1/sandboxes/sbx_test_123/exec":
            body = json.loads(request.content.decode("utf-8"))
            seen.append(("POST", request.url.path, body))
            assert "env" not in body
            assert body["timeout_seconds"] == 15
            assert body["cwd"] == "/tmp/spendproof"
            return httpx.Response(
                200,
                json={
                    "exit_code": 0,
                    "stdout": '{"sum": 30}\n',
                    "stderr": "",
                    "duration_ms": 42,
                },
            )

        if request.method == "DELETE" and request.url.path == "/api/v1/sandboxes/sbx_test_123":
            seen.append(("DELETE", request.url.path, None))
            return httpx.Response(200, json={"id": "sbx_test_123", "status": "destroyed"})

        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    store = FakeReceiptStore({"rcpt_11111111": _sample_receipt("rcpt_11111111", 30.0)})

    async def run_flow() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport_handler)) as http_client:
            client = SandcoveryClient(http_client=http_client)
            return await compute(
                ["rcpt_11111111"],
                "import json; print(json.dumps({'sum': 30}))",
                receipts=store,
                sandbox=client,
                timeout_seconds=15,
            )

    out = asyncio.run(run_flow())
    assert out["result"] == {"sum": 30}
    assert [step[0] for step in seen] == ["POST", "PUT", "PUT", "POST", "DELETE"]


def test_sandcovery_http_client_timeout_137_still_destroys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SANDCOVERY_API_KEY", "ak_test_key")
    deleted: list[str] = []

    def transport_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/v1/sandboxes":
            return httpx.Response(201, json={"id": "sbx_timeout_1", "status": "running"})
        if request.method == "PUT" and request.url.path == "/api/v1/sandboxes/sbx_timeout_1/files/content":
            return httpx.Response(
                200,
                json={"name": "f", "path": request.url.params["path"], "size_bytes": 1, "type": "file", "modified_at": None},
            )
        if request.method == "POST" and request.url.path == "/api/v1/sandboxes/sbx_timeout_1/exec":
            return httpx.Response(
                200,
                json={"exit_code": 137, "stdout": "", "stderr": "Killed", "duration_ms": 20000},
            )
        if request.method == "DELETE" and request.url.path == "/api/v1/sandboxes/sbx_timeout_1":
            deleted.append("sbx_timeout_1")
            return httpx.Response(200, json={"id": "sbx_timeout_1", "status": "destroyed"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    store = FakeReceiptStore({"rcpt_11111111": _sample_receipt("rcpt_11111111", 10.0)})

    async def run_flow() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport_handler)) as http_client:
            client = SandcoveryClient(http_client=http_client)
            await compute(["rcpt_11111111"], "while True: pass", receipts=store, sandbox=client)

    with pytest.raises(ComputeTimeoutError, match="timeout"):
        asyncio.run(run_flow())

    assert deleted == ["sbx_timeout_1"]
    assert store.saved_ids == []


def test_sandcovery_client_without_api_key_raises_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDCOVERY_API_KEY", raising=False)
    client = SandcoveryClient()
    with pytest.raises(SandboxConfigError, match="SANDCOVERY_API_KEY"):
        asyncio.run(client.create())


@pytest.mark.integration
@pytest.mark.skipif(
    not os.getenv("SANDCOVERY_API_KEY"),
    reason="SANDCOVERY_API_KEY not set in environment",
)
def test_compute_sandcovery_integration_simple_sum() -> None:
    r1 = _sample_receipt("rcpt_11111111", 12.5)
    r2 = _sample_receipt("rcpt_22222222", 7.5)
    store = FakeReceiptStore({"rcpt_11111111": r1, "rcpt_22222222": r2})

    code = (
        "import json\n"
        "with open('inputs.json') as f:\n"
        "    data = json.load(f)\n"
        "total = sum(item['amount'] for vals in data.values() for item in vals)\n"
        "print(json.dumps({'total': total}))\n"
    )

    client = SandcoveryClient()
    output = asyncio.run(
        compute(["rcpt_11111111", "rcpt_22222222"], code, receipts=store, sandbox=client)
    )

    assert output["result"] == {"total": 20.0}
    saved = store.get(output["receipt_ids"][0])
    assert saved is not None
    assert saved["kind"] == "derived"
    assert saved["source"] == "sandcovery"
    assert saved["derived"]["stdout_sha256"] == hashlib.sha256(
        output["stdout"].encode("utf-8")
    ).hexdigest()
