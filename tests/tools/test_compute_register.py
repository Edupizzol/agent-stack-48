"""register(mcp) of the compute tool: real ReceiptStore, fake Sandcovery client."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from starlette.testclient import TestClient

from server import main as server_main
from server.receipts.model import Receipt, Value, make_source_receipt
from server.receipts.store import ReceiptStore
from server.tools import sandcovery_client
from server.tools.sandcovery_client import ExecResult, SandboxConfigError

PCT_CODE = (
    "a = inputs[A][0]['amount']\n"
    "b = inputs[B][0]['amount']\n"
    "result = {'label': 'NASA change', 'amount': round((b - a) / a * 100, 2),"
    " 'unit': 'percent', 'period': 'FY2024-FY2025'}\n"
)


class FakeSandcovery:
    """Stands in for SandcoveryClient. Never runs code: returns a canned runner envelope."""

    instances: list[FakeSandcovery] = []

    def __init__(self, envelope: dict[str, Any] | None = None, exc: Exception | None = None):
        self.envelope = envelope
        self.exc = exc
        self.files: dict[str, bytes] = {}
        self.destroyed: list[str] = []
        FakeSandcovery.instances.append(self)

    async def create(self, *, ttl_seconds: int = 120, deny_network: bool | None = None) -> str:
        if self.exc is not None:
            raise self.exc
        return "sbx_fake"

    async def write_file(self, sandbox_id: str, path: str, content: bytes) -> None:
        self.files[path] = content

    async def exec(self, sandbox_id: str, command: str, *, cwd=None, timeout_seconds: int = 10) -> ExecResult:
        return ExecResult(exit_code=0, stdout=json.dumps(self.envelope), stderr="")

    async def destroy(self, sandbox_id: str) -> None:
        self.destroyed.append(sandbox_id)


def _source(amount: float, year: int) -> Receipt:
    return make_source_receipt(
        source="usaspending",
        method="GET",
        endpoint="/api/v2/agency/080/",
        params={"fiscal_year": year},
        request_url=None,
        public_url=None,
        raw=f"{amount}".encode(),
        excerpt={},
        values=[Value(label="NASA obligations", amount=amount, unit="USD", period=f"FY{year}")],
    )


def _use_sandbox(monkeypatch, **kwargs) -> None:
    FakeSandcovery.instances = []
    monkeypatch.setattr(sandcovery_client, "SandcoveryClient", lambda: FakeSandcovery(**kwargs))


def _call(mcp, args: dict[str, Any]) -> dict[str, Any]:
    _, structured = asyncio.run(mcp.call_tool("compute", args))
    return structured


def _server():
    return server_main.build_server(["server.tools.receipt_tools", "server.tools.compute"])


def test_compute_tool_has_exactly_the_contract_params(monkeypatch, tmp_store):
    _use_sandbox(monkeypatch)
    tools = {t.name: t for t in asyncio.run(_server().list_tools())}
    assert "compute" in tools
    schema = tools["compute"].inputSchema
    assert set(schema["properties"]) == {"receipt_ids", "code"}
    assert set(schema["required"]) == {"receipt_ids", "code"}
    assert schema["properties"]["receipt_ids"]["type"] == "array"


def test_health_lists_compute(monkeypatch, tmp_store):
    _use_sandbox(monkeypatch)
    with TestClient(_server().streamable_http_app()) as c:
        assert "compute" in c.get("/health").json()["tools"]


def test_compute_saves_derived_receipt_in_real_store(monkeypatch, tmp_store, receipt_validator):
    r24, r25 = _source(25_000_000_000.0, 2024), _source(25_800_000_000.0, 2025)
    tmp_store.save(r24)
    tmp_store.save(r25)
    value = {"label": "NASA change", "amount": 3.2, "unit": "percent", "period": "FY2024-FY2025"}
    _use_sandbox(monkeypatch, envelope={"result": value, "stdout": ""})
    mcp = _server()

    out = _call(mcp, {"receipt_ids": [r24.id, r25.id], "code": PCT_CODE})

    assert out["result"]["values"] == [value]
    (derived_id,) = out["receipt_ids"]
    saved = ReceiptStore(tmp_store.path).get(derived_id)
    assert saved.kind == "derived" and saved.source == "sandcovery"
    assert saved.derived.inputs == [r24.id, r25.id]
    receipt_validator.validate(saved.model_dump(mode="json"))

    # The inputs sent to the sandbox are the stored values, read through the adapter.
    sent = json.loads(FakeSandcovery.instances[0].files["/tmp/spendproof/inputs.json"])
    assert sent[r25.id][0]["amount"] == 25_800_000_000.0
    assert FakeSandcovery.instances[0].destroyed == ["sbx_fake"]

    with TestClient(mcp.streamable_http_app()) as c:
        page = c.get(f"/r/{derived_id}")
    assert page.status_code == 200
    assert derived_id in page.text

    _, verified = asyncio.run(
        mcp.call_tool("verify_answer", {"text": f"NASA grew 3.2% [{derived_id}].", "receipt_ids": None})
    )
    assert verified["result"]["all_verified"] is True


def test_compute_unknown_receipt_is_not_found(monkeypatch, tmp_store):
    _use_sandbox(monkeypatch, envelope={})
    out = _call(_server(), {"receipt_ids": ["rcpt_deadbeef"], "code": PCT_CODE})
    assert out["error"]["code"] == "not_found"
    assert "rcpt_deadbeef" in out["error"]["message"]


def test_compute_bad_result_is_bad_params_and_saves_nothing(monkeypatch, tmp_store):
    r = _source(1.0, 2025)
    tmp_store.save(r)
    _use_sandbox(monkeypatch, envelope={"result": {"label": "x"}, "stdout": ""})
    out = _call(_server(), {"receipt_ids": [r.id], "code": "result = {'label': 'x'}"})
    assert out["error"]["code"] == "bad_params"


def test_compute_value_with_metric_is_saved(monkeypatch, tmp_store, receipt_validator):
    # `metric` is optional in a receipt value (issue #36): compute keeps it and the store saves it.
    r = _source(1.0, 2025)
    tmp_store.save(r)
    value = {"label": "x", "amount": 1.0, "unit": "USD", "period": "FY2025", "metric": "obligated"}
    _use_sandbox(monkeypatch, envelope={"result": value, "stdout": ""})
    out = _call(_server(), {"receipt_ids": [r.id], "code": "result = 1"})
    assert out["result"]["values"] == [value]
    (derived_id,) = out["receipt_ids"]
    saved = ReceiptStore(tmp_store.path).get(derived_id)
    assert saved.values[0].metric == "obligated"
    receipt_validator.validate(saved.model_dump(mode="json"))


def test_compute_unknown_metric_is_bad_params(monkeypatch, tmp_store):
    r = _source(1.0, 2025)
    tmp_store.save(r)
    value = {"label": "x", "amount": 1.0, "unit": "USD", "period": "FY2025", "metric": "spent"}
    _use_sandbox(monkeypatch, envelope={"result": value, "stdout": ""})
    out = _call(_server(), {"receipt_ids": [r.id], "code": "result = 1"})
    assert out["error"]["code"] == "bad_params"


def test_compute_without_api_key_is_upstream_error(monkeypatch, tmp_store):
    r = _source(1.0, 2025)
    tmp_store.save(r)
    _use_sandbox(monkeypatch, exc=SandboxConfigError("SANDCOVERY_API_KEY is not set"))
    out = _call(_server(), {"receipt_ids": [r.id], "code": "result = 1"})
    assert out["error"]["code"] == "upstream_error"


def test_register_uses_real_sandcovery_client_by_default(monkeypatch, tmp_store):
    monkeypatch.delenv("SANDCOVERY_API_KEY", raising=False)
    r = _source(1.0, 2025)
    tmp_store.save(r)
    out = _call(_server(), {"receipt_ids": [r.id], "code": "result = 1"})
    assert out["error"]["code"] == "upstream_error"
    assert "SANDCOVERY_API_KEY" in out["error"]["message"]


def test_compute_requires_a_receipt_id(monkeypatch, tmp_store):
    _use_sandbox(monkeypatch, envelope={})
    out = _call(_server(), {"receipt_ids": [], "code": "result = 1"})
    assert out["error"]["code"] == "bad_params"
