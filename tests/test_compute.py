"""Unit and optional integration tests for ``server.tools.compute`` and ``SandcoveryClient``.

``compute`` follows ``contracts/tools.md``: the code gets ``inputs`` and assigns ``result``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator

from server.tools.compute import (
    DEFAULT_MAX_CODE_BYTES,
    DEFAULT_MAX_STDOUT_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    RUNNER_SOURCE,
    CodeTooLargeError,
    ComputeError,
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
from tests.schema_check import format_checker

RCPT_ID_RE = re.compile(r"^rcpt_[0-9a-f]{8}$")
ROOT = Path(__file__).resolve().parents[1]
RECEIPT_VALIDATOR = Draft202012Validator(
    json.loads((ROOT / "contracts" / "receipt.schema.json").read_text()),
    format_checker=format_checker(),
)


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
        deny_network: bool | None = None,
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
        timeout_seconds: int = 10,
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


class RunnerSandboxForTests(FakeSandboxClient):
    """Test double that plays the Sandcovery role by running the trusted runner in a temp dir.

    It exists only to check the real ``RUNNER_SOURCE`` end to end with trusted test code. The
    product code (``compute``) never executes anything locally. The environment is empty.
    """

    def __init__(self) -> None:
        super().__init__(self._run)

    def _run(self, files: dict[str, bytes], command: str, cwd: str | None, timeout: int) -> ExecResult:
        assert command == "python3 runner.py" and cwd == "/tmp/spendproof"
        with tempfile.TemporaryDirectory() as tmp:
            for path, content in files.items():
                (Path(tmp) / Path(path).name).write_bytes(content)
            proc = subprocess.run(  # noqa: S603 - trusted test code
                [sys.executable, "-I", "runner.py"],
                cwd=tmp,
                env={},
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        return ExecResult(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def _envelope(result: Any, stdout: str = "") -> str:
    return json.dumps({"result": result, "stdout": stdout})


def _value(label: str, amount: float, unit: str = "USD", period: str = "FY2025", **extra: Any) -> dict[str, Any]:
    return {"label": label, "amount": amount, "unit": unit, "period": period, **extra}


def _sample_receipt(
    receipt_id: str,
    amount: float,
    *,
    label: str = "NASA obligations",
    unit: str = "USD",
    period: str = "FY2025",
) -> dict[str, Any]:
    return {
        "id": receipt_id,
        "kind": "source",
        "source": "usaspending",
        "method": "GET",
        "endpoint": "/api/v2/agency/080/",
        "params": {"fiscal_year": 2025},
        "request_url": None,
        "public_url": None,
        "retrieved_at": "2026-12-12T15:00:00Z",
        "response_sha256": "0" * 64,
        "excerpt": {},
        "values": [_value(label, amount, unit, period)],
    }


SUM_CODE = (
    "total = sum(v['amount'] for vals in inputs.values() for v in vals)\n"
    "print('summing', len(inputs), 'receipts')\n"
    "result = {'label': 'Sum', 'amount': total, 'unit': 'USD', 'period': 'FY2025'}\n"
)


def test_compute_simple_sum_creates_derived_receipt_valid_against_schema() -> None:
    r1 = _sample_receipt("rcpt_11111111", 100.5, label="Agency A")
    r2 = _sample_receipt("rcpt_22222222", 49.5, label="Agency B")
    store = FakeReceiptStore({"rcpt_11111111": r1, "rcpt_22222222": r2})

    def handler(files: dict[str, bytes], command: str, cwd: str | None, timeout: int) -> ExecResult:
        assert cwd == "/tmp/spendproof"
        assert command == "python3 runner.py"
        assert timeout == DEFAULT_TIMEOUT_SECONDS == 10
        assert files["/tmp/spendproof/script.py"] == SUM_CODE.encode("utf-8")
        assert files["/tmp/spendproof/runner.py"] == RUNNER_SOURCE.encode("utf-8")
        inputs = json.loads(files["/tmp/spendproof/inputs.json"].decode("utf-8"))
        assert set(inputs) == {"rcpt_11111111", "rcpt_22222222"}
        assert inputs["rcpt_11111111"] == r1["values"]  # receipt id -> its values
        return ExecResult(exit_code=0, stdout=_envelope(_value("Sum", 150.0), "summing 2 receipts\n"), stderr="")

    sandbox = FakeSandboxClient(handler)
    output = asyncio.run(compute(["rcpt_11111111", "rcpt_22222222"], SUM_CODE, receipts=store, sandbox=sandbox))

    # Contract shape: {"result": {"values", "stdout"}, "receipt_ids": [derived]}
    assert set(output) == {"result", "receipt_ids"}
    assert output["result"] == {"values": [_value("Sum", 150.0)], "stdout": "summing 2 receipts\n"}
    assert len(output["receipt_ids"]) == 1
    new_id = output["receipt_ids"][0]
    assert RCPT_ID_RE.match(new_id)

    saved = store.get(new_id)
    assert saved is not None
    RECEIPT_VALIDATOR.validate(saved)  # the derived receipt validates against the official schema
    assert (saved["kind"], saved["source"], saved["method"]) == ("derived", "sandcovery", "COMPUTE")
    assert saved["values"] == output["result"]["values"]
    assert saved["derived"] == {
        "inputs": ["rcpt_11111111", "rcpt_22222222"],
        "code": SUM_CODE,
        "stdout_sha256": hashlib.sha256(b"summing 2 receipts\n").hexdigest(),
    }
    canonical = json.dumps(output["result"], sort_keys=True, separators=(",", ":"))
    assert saved["response_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()

    # A política de rede é do cliente (SANDCOVERY_DENY_NETWORK); o compute não força.
    assert len(sandbox.created) == 1
    assert sandbox.created[0]["deny_network"] is None
    assert sandbox.destroyed == [sandbox.created[0]["id"]]


def test_runner_end_to_end_with_inputs_and_result_assignment() -> None:
    """The real runner: ``inputs`` in, ``result`` out, prints captured as ``stdout``."""
    r1 = _sample_receipt("rcpt_11111111", 100.0, label="FY2024")
    r2 = _sample_receipt("rcpt_22222222", 110.0, label="FY2025")
    store = FakeReceiptStore({"rcpt_11111111": r1, "rcpt_22222222": r2})
    code = (
        "a = inputs['rcpt_11111111'][0]['amount']\n"
        "b = inputs['rcpt_22222222'][0]['amount']\n"
        "print('a', a)\n"
        "result = [\n"
        "    {'label': 'change', 'amount': round((b - a) / a * 100, 1), 'unit': 'percent', 'period': 'FY2024-FY2025'},\n"
        "    {'label': 'delta', 'amount': b - a, 'unit': 'USD', 'period': 'FY2025'},\n"
        "]\n"
    )
    out = asyncio.run(
        compute(["rcpt_11111111", "rcpt_22222222"], code, receipts=store, sandbox=RunnerSandboxForTests())
    )
    assert out["result"]["stdout"] == "a 100.0\n"
    assert [v["amount"] for v in out["result"]["values"]] == [10.0, 10.0]
    assert out["result"]["values"][0]["unit"] == "percent"
    RECEIPT_VALIDATOR.validate(store.get(out["receipt_ids"][0]))


def test_runner_missing_result_and_python_errors_are_reported() -> None:
    store = FakeReceiptStore({"rcpt_11111111": _sample_receipt("rcpt_11111111", 1.0)})
    with pytest.raises(ComputeExecutionError, match="did not assign `result`"):
        asyncio.run(compute(["rcpt_11111111"], "x = 1\n", receipts=store, sandbox=RunnerSandboxForTests()))
    with pytest.raises(ComputeExecutionError, match="ZeroDivisionError"):
        asyncio.run(compute(["rcpt_11111111"], "result = 1 / 0\n", receipts=store, sandbox=RunnerSandboxForTests()))
    with pytest.raises(ComputeOutputError, match="amount"):  # a bare number is not a value object
        asyncio.run(compute(["rcpt_11111111"], "result = 42\n", receipts=store, sandbox=RunnerSandboxForTests()))
    assert store.saved_ids == []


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
        "import os\n"
        "print(os.environ.get('SANDCOVERY_API_KEY'), os.environ.get('GEMINI_API_KEY'))\n"
        "result = {'label': 'x', 'amount': 1, 'unit': 'USD', 'period': 'FY2025'}\n"
    )

    # Simulated remote sandbox environment (does NOT inherit host os.environ)
    isolated_sandbox_env = {"PATH": "/usr/local/bin:/usr/bin:/bin"}

    def handler(files: dict[str, bytes], command: str, _cwd: str | None, _timeout: int) -> ExecResult:
        # Verify nothing uploaded (inputs, script, runner) or passed in command leaked host secrets
        for blob in files.values():
            assert secret_sandcovery.encode() not in blob
            assert secret_gemini.encode() not in blob
        assert secret_sandcovery not in command
        assert secret_gemini not in command

        seen = f"{isolated_sandbox_env.get('SANDCOVERY_API_KEY')} {isolated_sandbox_env.get('GEMINI_API_KEY')}\n"
        return ExecResult(exit_code=0, stdout=_envelope(_value("x", 1.0), seen), stderr="")

    sandbox = FakeSandboxClient(handler)
    output = asyncio.run(compute(["rcpt_aaaaaaaa"], code, receipts=store, sandbox=sandbox))

    assert output["result"]["stdout"] == "None None\n"
    assert secret_sandcovery not in json.dumps(output)
    assert secret_gemini not in json.dumps(output)
    assert sandbox.destroyed == [sandbox.created[0]["id"]]


def test_compute_stdout_too_large_raises_and_destroys_sandbox() -> None:
    store = FakeReceiptStore({"rcpt_aaaaaaaa": _sample_receipt("rcpt_aaaaaaaa", 1.0)})
    oversized = _envelope(_value("x", 1.0), "x" * (DEFAULT_MAX_STDOUT_BYTES + 100))

    def handler(_files: dict[str, bytes], _cmd: str, _cwd: str | None, _timeout: int) -> ExecResult:
        return ExecResult(exit_code=0, stdout=oversized, stderr="")

    sandbox = FakeSandboxClient(handler)

    with pytest.raises(StdoutTooLargeError, match="exceeds limit"):
        asyncio.run(
            compute(["rcpt_aaaaaaaa"], "print('x' * 100000)", receipts=store, sandbox=sandbox)
        )

    assert len(sandbox.created) == 1
    assert sandbox.destroyed == [sandbox.created[0]["id"]]
    assert store.saved_ids == []


def test_compute_stdout_limit_also_applies_to_the_code_stdout() -> None:
    """A small envelope can still carry a code stdout above a (custom) lower limit."""
    store = FakeReceiptStore({"rcpt_aaaaaaaa": _sample_receipt("rcpt_aaaaaaaa", 1.0)})
    sandbox = FakeSandboxClient(
        lambda *_a: ExecResult(exit_code=0, stdout=_envelope(_value("x", 1.0), "y" * 50), stderr="")
    )
    with pytest.raises(StdoutTooLargeError):
        asyncio.run(
            compute(["rcpt_aaaaaaaa"], "print(1)", receipts=store, sandbox=sandbox, max_stdout_bytes=40)
        )
    assert store.saved_ids == [] and sandbox.destroyed == [sandbox.created[0]["id"]]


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


def test_compute_requires_at_least_one_receipt_id_without_creating_sandbox() -> None:
    sandbox = FakeSandboxClient(lambda *_a: ExecResult(exit_code=0, stdout="", stderr=""))
    with pytest.raises(ComputeError, match="at least one"):
        asyncio.run(compute([], "result = 1", receipts=FakeReceiptStore(), sandbox=sandbox))
    assert sandbox.created == []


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


def test_compute_nonzero_exit_and_bad_envelope_do_not_save_receipt() -> None:
    store = FakeReceiptStore({"rcpt_11111111": _sample_receipt("rcpt_11111111", 10.0)})

    failing_sandbox = FakeSandboxClient(
        lambda *_args: ExecResult(exit_code=1, stdout="", stderr="ZeroDivisionError")
    )
    with pytest.raises(ComputeExecutionError, match="ZeroDivisionError"):
        asyncio.run(compute(["rcpt_11111111"], "result = 1 / 0", receipts=store, sandbox=failing_sandbox))
    assert failing_sandbox.destroyed == [failing_sandbox.created[0]["id"]]
    assert store.saved_ids == []

    for bad_stdout in ("not json\n", "", '{"result": 1}', '[1, 2]'):
        bad_sandbox = FakeSandboxClient(lambda *_a, out=bad_stdout: ExecResult(exit_code=0, stdout=out, stderr=""))
        with pytest.raises(ComputeOutputError):
            asyncio.run(compute(["rcpt_11111111"], "print('x')", receipts=store, sandbox=bad_sandbox))
        assert bad_sandbox.destroyed == [bad_sandbox.created[0]["id"]]
    assert store.saved_ids == []


@pytest.mark.parametrize(
    "bad_result",
    [
        42,  # not a value object
        [],  # empty
        "text",
        {"label": "x", "amount": 1, "unit": "USD"},  # no period
        {"label": "x", "amount": 1, "unit": "USD", "period": 2025},  # period must be a string
        {"label": "x", "amount": 1, "unit": "EUR", "period": "FY2025"},  # unit outside the enum
        {"label": "", "amount": 1, "unit": "USD", "period": "FY2025"},
        {"label": "x", "amount": "1", "unit": "USD", "period": "FY2025"},
        {"label": "x", "amount": True, "unit": "USD", "period": "FY2025"},
        {"label": "x", "amount": float("nan"), "unit": "USD", "period": "FY2025"},
        {"label": "x", "amount": 1, "unit": "USD", "period": "FY2025", "metric": "spent"},
        [_value("ok", 1.0), {"label": "bad"}],
    ],
)
def test_compute_rejects_result_that_breaks_the_contract(bad_result: Any) -> None:
    store = FakeReceiptStore({"rcpt_11111111": _sample_receipt("rcpt_11111111", 10.0)})
    stdout = json.dumps({"result": bad_result, "stdout": ""})  # allow_nan default: emits NaN
    sandbox = FakeSandboxClient(lambda *_a: ExecResult(exit_code=0, stdout=stdout, stderr=""))
    with pytest.raises(ComputeOutputError):
        asyncio.run(compute(["rcpt_11111111"], "result = ...", receipts=store, sandbox=sandbox))
    assert store.saved_ids == [] and sandbox.destroyed == [sandbox.created[0]["id"]]


def test_compute_does_not_infer_or_mix_metadata() -> None:
    """Only what the code states goes into the receipt: no metric/unit/period is invented."""
    r1 = _sample_receipt("rcpt_11111111", 100.0)
    r2 = _sample_receipt("rcpt_22222222", 80.0)
    store = FakeReceiptStore({"rcpt_11111111": r1, "rcpt_22222222": r2})
    sandbox = FakeSandboxClient(
        lambda *_a: ExecResult(exit_code=0, stdout=_envelope(_value("diff", 20.0, "USD", "FY2025")), stderr="")
    )
    output = asyncio.run(
        compute(["rcpt_11111111", "rcpt_22222222"], "result = {}", receipts=store, sandbox=sandbox)
    )
    saved = store.get(output["receipt_ids"][0])
    assert saved is not None and saved["values"] == [_value("diff", 20.0)]
    assert "metric" not in saved["values"][0]


def test_compute_keeps_an_optional_valid_metric_when_the_code_states_it() -> None:
    store = FakeReceiptStore({"rcpt_11111111": _sample_receipt("rcpt_11111111", 100.0)})
    sandbox = FakeSandboxClient(
        lambda *_a: ExecResult(
            exit_code=0, stdout=_envelope(_value("diff", 20.0, metric="outlay")), stderr=""
        )
    )
    output = asyncio.run(compute(["rcpt_11111111"], "result = {}", receipts=store, sandbox=sandbox))
    assert output["result"]["values"][0]["metric"] == "outlay"


def test_compute_runner_source_never_touches_host_secrets_or_network() -> None:
    """The wrapper that goes into the sandbox only reads its own files."""
    # "socket" aparece no runner só para BLOQUEAR a rede (ver test_runner_bloqueia_socket).
    for needle in ("environ", "urllib", "requests", "subprocess", "connect("):
        assert needle not in RUNNER_SOURCE



def test_sandcovery_http_client_protocol_and_security_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify SandcoveryClient sends deny_all egress, no env vars, timeout, and destroys."""
    monkeypatch.setenv("SANDCOVERY_API_KEY", "ak_test_key")
    monkeypatch.setenv("SANDCOVERY_DENY_NETWORK", "1")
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
                    "stdout": json.dumps(
                        {"result": {"label": "Sum", "amount": 30, "unit": "USD", "period": "FY2025"}, "stdout": ""}
                    ),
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
                "result = {'label': 'Sum', 'amount': 30, 'unit': 'USD', 'period': 'FY2025'}",
                receipts=store,
                sandbox=client,
                timeout_seconds=15,
            )

    out = asyncio.run(run_flow())
    assert out["result"]["values"] == [{"label": "Sum", "amount": 30.0, "unit": "USD", "period": "FY2025"}]
    assert [step[0] for step in seen] == ["POST", "PUT", "PUT", "PUT", "POST", "DELETE"]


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
        "total = sum(item['amount'] for vals in inputs.values() for item in vals)\n"
        "print('total', total)\n"
        "result = {'label': 'Total', 'amount': total, 'unit': 'USD', 'period': 'FY2025'}\n"
    )

    client = SandcoveryClient()
    output = asyncio.run(
        compute(["rcpt_11111111", "rcpt_22222222"], code, receipts=store, sandbox=client)
    )

    assert output["result"]["values"][0]["amount"] == 20.0
    assert output["result"]["stdout"] == "total 20.0\n"
    saved = store.get(output["receipt_ids"][0])
    assert saved is not None
    RECEIPT_VALIDATOR.validate(saved)
    assert saved["derived"]["stdout_sha256"] == hashlib.sha256(
        output["result"]["stdout"].encode("utf-8")
    ).hexdigest()


def test_runner_bloqueia_socket() -> None:
    """O runner tira o acesso a sockets do Python antes de rodar o código do usuário."""
    import os, subprocess, sys, tempfile
    from server.tools.compute import RUNNER_SOURCE

    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, "runner.py"), "w").write(RUNNER_SOURCE)
        open(os.path.join(d, "inputs.json"), "w").write("{}")
        open(os.path.join(d, "script.py"), "w").write(
            "import socket\n"
            "try:\n    socket.create_connection(('example.com', 80))\n    result = 'aberto'\n"
            "except OSError:\n    result = 'bloqueado'\n"
        )
        out = subprocess.run([sys.executable, "runner.py"], cwd=d, capture_output=True, text=True, env={}, timeout=20)
    assert '"bloqueado"' in out.stdout, out.stderr


def test_cliente_rede_aberta_por_padrao(monkeypatch) -> None:
    from server.tools.sandcovery_client import SandcoveryClient

    monkeypatch.delenv("SANDCOVERY_DENY_NETWORK", raising=False)
    assert SandcoveryClient(api_key="x").deny_network is False
    monkeypatch.setenv("SANDCOVERY_DENY_NETWORK", "1")
    assert SandcoveryClient(api_key="x").deny_network is True
