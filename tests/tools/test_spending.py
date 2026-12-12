import builtins

import pytest

from server.tools import spending
from server.tools.spending import agency_summary, register, search_spending, top_recipients


@pytest.fixture(autouse=True)
def _offline(fake_http, tmp_store):
    pass


def test_agency_summary_envelope(tmp_store, receipt_validator):
    out = agency_summary("US", "NASA", 2025)
    assert set(out) == {"result", "receipt_ids"}
    assert out["result"]["obligated_amount"] == 22647329829.62
    (rid,) = out["receipt_ids"]
    saved = tmp_store.get(rid)
    receipt_validator.validate(saved.model_dump(mode="json"))
    assert saved.values[0].amount == out["result"]["obligated_amount"]


def test_country_is_case_insensitive():
    assert "result" in agency_summary("us", "NASA", 2025)


def test_search_spending_envelope(tmp_store):
    out = search_spending("US", "satellite", 2025, agency="NASA", limit=3)
    assert out["result"]["unit"] == "USD"
    assert len(out["result"]["items"]) == 3
    assert len(out["receipt_ids"]) == 1
    tmp_store.get(out["receipt_ids"][0])


def test_top_recipients_envelope(tmp_store):
    out = top_recipients("US", 2025, agency="NASA", limit=3)
    assert out["result"]["recipients"][1]["name"] == "SPACE EXPLORATION TECHNOLOGIES CORP."
    tmp_store.get(out["receipt_ids"][0])


def test_unknown_agency_error(tmp_store):
    out = agency_summary("US", "Ministry of Magic", 2025)
    assert out["error"]["code"] == "not_found"
    assert "Ministry of Magic" in out["error"]["message"]
    assert "receipt_ids" not in out


@pytest.mark.parametrize("limit", [0, 51, "10"])
def test_limit_out_of_range(limit):
    assert search_spending("US", "satellite", 2025, limit=limit)["error"]["code"] == "bad_params"
    assert top_recipients("US", 2025, limit=limit)["error"]["code"] == "bad_params"


def test_unknown_country():
    assert agency_summary("FR", "Ministère", 2025)["error"]["code"] == "bad_params"


def test_br_without_adapter(monkeypatch):
    real_import = builtins.__import__

    def no_transparencia(name, *args, **kwargs):
        if name == "server.adapters.transparencia":
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_transparencia)
    out = agency_summary("BR", "Ministério da Saúde", 2025)
    assert out["error"]["code"] == "bad_params"
    assert "BR" in out["error"]["message"]
    assert spending.available_countries() == ["US"]


def test_register():
    registered = []

    class FakeMCP:
        def tool(self):
            def deco(fn):
                registered.append(fn.__name__)
                return fn

            return deco

    register(FakeMCP())
    assert registered == ["search_spending", "agency_summary", "top_recipients"]
