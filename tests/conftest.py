"""Shared fixtures: offline USAspending responses and a temporary receipt store."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from server.receipts import store as store_module
from server.receipts.store import ReceiptStore
from server.tools import spending as spending_tools

USASPENDING_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "usaspending"

USASPENDING_ROUTES = {
    ("GET", "/api/v2/references/toptier_agencies/"): "toptier_agencies.json",
    ("GET", "/api/v2/agency/080/obligations_by_award_category/"): "obligations_by_award_category_080_fy2025.json",
    ("POST", "/api/v2/search/spending_by_award/"): "spending_by_award_satellite_nasa.json",
    ("POST", "/api/v2/search/spending_by_category/recipient/"): "spending_by_category_recipient_nasa.json",
}


def usaspending_fixture(name: str) -> bytes:
    return (USASPENDING_FIXTURES / name).read_bytes()


class FakeHttpx:
    """Stands in for httpx.request: serves recorded responses, 404 for anything else."""

    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, method, url, *, params=None, json=None, headers=None, timeout=None):
        request = httpx.Request(method, url, params=params, json=json)
        self.calls.append({"method": method, "url": str(request.url), "json": json})
        name = USASPENDING_ROUTES.get((method, request.url.path))
        if name is None:
            return httpx.Response(404, content=b'{"detail":"not recorded"}', request=request)
        return httpx.Response(200, content=usaspending_fixture(name), request=request)


@pytest.fixture
def fake_http(monkeypatch):
    fake = FakeHttpx()
    monkeypatch.setattr("server.adapters.base.httpx.request", fake)
    monkeypatch.setattr("server.adapters.base.time.sleep", lambda s: None)
    monkeypatch.setenv("SPENDPROOF_HTTP_CACHE", "0")
    monkeypatch.setattr(spending_tools, "_adapters", {})
    return fake


@pytest.fixture
def tmp_store(monkeypatch, tmp_path):
    s = ReceiptStore(str(tmp_path / "receipts.db"))
    monkeypatch.setattr(store_module, "_store", s)
    return s


@pytest.fixture
def receipt_validator():
    from jsonschema import Draft202012Validator, FormatChecker

    schema = json.loads((Path(__file__).resolve().parents[1] / "contracts" / "receipt.schema.json").read_text())
    return Draft202012Validator(schema, format_checker=FormatChecker())
