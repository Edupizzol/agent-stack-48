import json
import logging
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from starlette.testclient import TestClient

from server import main as server_main
from server.receipts import store as store_module
from server.receipts.model import Receipt
from server.receipts.store import get_store
from server.tools import receipt_tools
from tests.schema_check import format_checker

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "contracts" / "receipt.schema.json").read_text())
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=format_checker())
EXAMPLES = ROOT / "contracts" / "examples"

OPTIONAL_MODULES = [
    "server.tools.spending",
    "server.tools.currency",
    "server.tools.compute",
    "server.tools.verify",
    "server.tools.compare",
]


def _example(name: str) -> Receipt:
    return Receipt.model_validate_json((EXAMPLES / name).read_text())


@pytest.fixture(autouse=True)
def tmp_store(tmp_path, monkeypatch):
    monkeypatch.setenv("SPENDPROOF_DB_PATH", str(tmp_path / "receipts.db"))
    monkeypatch.setenv("SPENDPROOF_PUBLIC_BASE_URL", "https://spendproof.test/")
    monkeypatch.setattr(store_module, "_store", None)
    yield get_store()
    monkeypatch.setattr(store_module, "_store", None)


@pytest.fixture
def without_optional_modules(monkeypatch):
    # A None entry in sys.modules makes the import raise ModuleNotFoundError,
    # so these tests hold even after A3/A5/A7 land.
    for name in OPTIONAL_MODULES:
        monkeypatch.setitem(sys.modules, name, None)


@pytest.fixture
def client(without_optional_modules):
    app = server_main.build_server().streamable_http_app()
    with TestClient(app) as c:
        yield c


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert {"get_receipt", "verify_answer"} <= set(body["tools"])


def test_server_starts_without_spending_and_currency(without_optional_modules, caplog):
    with caplog.at_level(logging.WARNING, logger="spendproof.server"):
        mcp = server_main.build_server()
    assert "server.tools.spending" in caplog.text
    assert "server.tools.currency" in caplog.text
    with TestClient(mcp.streamable_http_app()) as c:
        assert c.get("/health").json()["tools"] == ["get_receipt", "verify_answer"]


def test_missing_dependency_inside_tool_module_is_not_swallowed(monkeypatch):
    class Mod:
        @staticmethod
        def register(mcp):
            raise AssertionError("not reached")

    def fake_import(name):
        raise ModuleNotFoundError("No module named 'some_dep'", name="some_dep")

    monkeypatch.setattr(server_main.importlib, "import_module", fake_import)
    with pytest.raises(ModuleNotFoundError):
        server_main.register_tool_modules(object(), ["server.tools.spending"])


def test_tool_module_without_register_is_skipped(monkeypatch, caplog):
    import types

    monkeypatch.setitem(sys.modules, "fake_tools_no_register", types.ModuleType("fake_tools_no_register"))
    with caplog.at_level(logging.WARNING, logger="spendproof.server"):
        registered = server_main.register_tool_modules(object(), ["fake_tools_no_register"])
    assert registered == []
    assert "has no register(mcp)" in caplog.text


def test_receipt_page_shows_source_receipt(client, tmp_store):
    receipt = _example("source_usaspending.json")
    tmp_store.save(receipt)
    resp = client.get(f"/r/{receipt.id}")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    html = resp.text
    assert receipt.id in html
    assert receipt.response_sha256 in html
    assert f'href="{receipt.public_url}"' in html
    assert 'href="https://api.usaspending.gov/' in html
    assert "<pre>" in html and "&quot;kind&quot;: &quot;source&quot;" in html


def test_receipt_page_links_derived_inputs(client, tmp_store):
    receipt = _example("derived_percent_change.json")
    tmp_store.save(receipt)
    html = client.get(f"/r/{receipt.id}").text
    for rid in receipt.derived.inputs:
        assert f'href="/r/{rid}"' in html


def test_receipt_page_404(client):
    resp = client.get("/r/rcpt_00000000")
    assert resp.status_code == 404
    assert resp.headers["content-type"].startswith("text/html")
    assert "not found" in resp.text.lower()


def test_get_receipt_matches_schema(tmp_store):
    for name in ["source_usaspending.json", "derived_percent_change.json"]:
        receipt = _example(name)
        tmp_store.save(receipt)
        out = receipt_tools.get_receipt(receipt.id)
        assert out["receipt_ids"] == [receipt.id]
        VALIDATOR.validate(out["result"]["receipt"])
        assert out["result"]["page_url"] == f"https://spendproof.test/r/{receipt.id}"


def test_get_receipt_errors():
    assert receipt_tools.get_receipt("rcpt_00000000")["error"]["code"] == "not_found"
    assert receipt_tools.get_receipt("nope")["error"]["code"] == "bad_params"


def test_verify_answer_without_module(without_optional_modules):
    out = receipt_tools.verify_answer("NASA spent $24.9B [rcpt_7f3a9c21].")
    assert out == {"error": {"code": "unverifiable", "message": "verify module not installed"}}


def test_verify_answer_with_module(monkeypatch, tmp_store):
    receipt = _example("source_usaspending.json")
    tmp_store.save(receipt)
    calls = {}

    class FakeVerify:
        @staticmethod
        def extract_receipt_tags(text):
            return ["rcpt_7f3a9c21", "rcpt_00000000"]

        @staticmethod
        def verify_answer(text, receipts):
            calls["receipts"] = receipts
            return {"claims": [], "all_verified": True}

    monkeypatch.setitem(sys.modules, "server.tools.verify", FakeVerify)
    out = receipt_tools.verify_answer("NASA spent $24.9B [rcpt_7f3a9c21] [rcpt_00000000].")
    assert out == {"result": {"claims": [], "all_verified": True}, "receipt_ids": []}
    # The unknown id is ignored; the known one is passed as a dict.
    assert [r["id"] for r in calls["receipts"]] == ["rcpt_7f3a9c21"]
    assert isinstance(calls["receipts"][0], dict)


def test_wellknown_verify_serves_token(client, monkeypatch):
    monkeypatch.setenv("WELLKNOWN_VERIFY_TOKEN", "abc123")
    resp = client.get("/.well-known/wellknown-verify.txt")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert resp.text == "wellknown-verify=abc123\n"


def test_wellknown_verify_404_without_token(client, monkeypatch):
    monkeypatch.delenv("WELLKNOWN_VERIFY_TOKEN", raising=False)
    assert client.get("/.well-known/wellknown-verify.txt").status_code == 404
