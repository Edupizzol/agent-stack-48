import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from server.adapters import ptax
from server.adapters.base import HttpResult
from server.receipts import store as store_module
from server.receipts.model import Value, canonical_sha256, make_source_receipt
from server.receipts.store import ReceiptStore
from server.tools import currency
from tests.schema_check import format_checker

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "ptax"
VALIDATOR = Draft202012Validator(
    json.loads((ROOT / "contracts" / "receipt.schema.json").read_text()),
    format_checker=format_checker(),
)

DAY_RATE = 5.7419
PERIOD_RATE = round((6.20860 + 6.15630 + 6.11190 + 6.07410 + 6.13210) / 5, 5)


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = ReceiptStore(str(tmp_path / "receipts.db"))
    monkeypatch.setattr(store_module, "_store", s)
    return s


@pytest.fixture
def fake_http(monkeypatch):
    calls = []

    def fake(method, url, *, params=None, **kwargs):
        calls.append(url)
        name = (
            "dolar_dia_2025-03-14.json"
            if "CotacaoDolarDia" in url
            else "dolar_periodo_2025-01-02_2025-01-08.json"
        )
        raw = (FIXTURES / name).read_bytes()
        return HttpResult(method, url, params or {}, None, 200, raw)

    monkeypatch.setattr(ptax, "http_request", fake)
    return calls


def _original(store, amount, unit, period="2025", label="total"):
    receipt = make_source_receipt(
        source="portal_transparencia" if unit == "BRL" else "usaspending",
        method="GET",
        endpoint="/api-de-dados/despesas",
        params={"ano": 2025},
        request_url="https://example.invalid/api",
        public_url=None,
        raw=b"{}",
        excerpt={},
        values=[Value(label=label, amount=amount, unit=unit, period=period)],
    )
    store.save(receipt)
    return receipt


def _assert_valid(receipt):
    VALIDATOR.validate(json.loads(receipt.model_dump_json()))


def test_brl_to_usd_period_average(store, fake_http):
    orig = _original(store, 1_000_000.0, "BRL", period="2025")
    out = currency.convert_currency(orig.id, "total", "USD")

    assert "error" not in out
    result = out["result"]
    assert result == {
        "amount": round(1_000_000.0 / PERIOD_RATE, 2),
        "unit": "USD",
        "rate": PERIOD_RATE,
        "rate_period": "2025",
    }
    derived_id, ptax_id = out["receipt_ids"]
    derived = store.get(derived_id)
    fx = store.get(ptax_id)

    assert fx.kind == "source" and fx.source == "bcb_ptax"
    assert fx.values[0].label == "PTAX venda média 2025"
    assert fx.excerpt["days_used"] == 5

    assert derived.kind == "derived" and derived.source == "spendproof"
    assert derived.endpoint == "convert_currency"
    assert derived.derived.inputs == [orig.id, fx.id]
    assert derived.derived.code == "amount_usd = round(amount_brl / rate, 2)"
    assert derived.response_sha256 == canonical_sha256(result)
    [value] = derived.values
    assert value.label == "total (in USD)"
    assert value.amount == result["amount"]
    assert value.unit == "USD"
    assert value.period == "2025"

    _assert_valid(derived)
    _assert_valid(fx)


def test_usd_to_brl_on_date(store, fake_http):
    orig = _original(store, 250.0, "USD", period="FY2025", label="obligated")
    out = currency.convert_currency(orig.id, "obligated", "BRL", rate="ptax_on_date", date="2025-03-14")

    assert out["result"] == {
        "amount": round(250.0 * DAY_RATE, 2),
        "unit": "BRL",
        "rate": DAY_RATE,
        "rate_period": "2025-03-14",
    }
    derived = store.get(out["receipt_ids"][0])
    assert derived.derived.code == "amount_brl = round(amount_usd * rate, 2)"
    assert derived.values[0].label == "obligated (in BRL)"
    assert derived.values[0].period == "FY2025"
    assert len(fake_http) == 1 and "CotacaoDolarDia" in fake_http[0]
    _assert_valid(derived)
    _assert_valid(store.get(out["receipt_ids"][1]))


def test_fiscal_year_period_uses_period_average(store, fake_http):
    orig = _original(store, 100.0, "USD", period="FY2025")
    out = currency.convert_currency(orig.id, "total", "BRL")
    assert store.get(out["receipt_ids"][1]).values[0].label == "PTAX venda média FY2025"
    assert "CotacaoDolarPeriodo" in fake_http[0]


def test_missing_label_is_bad_params(store, fake_http):
    orig = _original(store, 10.0, "BRL")
    out = currency.convert_currency(orig.id, "nope", "USD")
    assert out["error"]["code"] == "bad_params"
    assert fake_http == []


def test_same_unit_is_bad_params(store, fake_http):
    orig = _original(store, 10.0, "BRL")
    out = currency.convert_currency(orig.id, "total", "BRL")
    assert out["error"]["code"] == "bad_params"
    assert fake_http == []


def test_on_date_without_date_is_bad_params(store, fake_http):
    orig = _original(store, 10.0, "BRL")
    out = currency.convert_currency(orig.id, "total", "USD", rate="ptax_on_date")
    assert out["error"]["code"] == "bad_params"


def test_unknown_receipt_is_not_found(store, fake_http):
    out = currency.convert_currency("rcpt_deadbeef", "total", "USD")
    assert out["error"]["code"] == "not_found"


def test_register_adds_tool():
    registered = []

    class FakeMCP:
        def tool(self):
            def deco(fn):
                registered.append(fn)
                return fn

            return deco

    currency.register(FakeMCP())
    assert registered == [currency.convert_currency]


def test_converted_value_keeps_metric(store, fake_http):
    orig = make_source_receipt(
        source="portal_transparencia",
        method="GET",
        endpoint="/api-de-dados/despesas/por-orgao",
        params={"ano": 2025},
        request_url="https://example.invalid/api",
        public_url=None,
        raw=b"[]",
        excerpt=[],
        values=[Value(label="pago_amount", amount=1_000_000.0, unit="BRL", period="2025", metric="pago")],
    )
    store.save(orig)
    out = currency.convert_currency(orig.id, "pago_amount", "USD")
    derived = store.get(out["receipt_ids"][0])
    assert derived.values[0].metric == "pago"
    assert derived.values[0].period == "2025"
    _assert_valid(derived)

    # The converted number is verified as "pago" and refused as "empenhado".
    from server.tools.verify import verify_answer

    dumped = derived.model_dump(mode="json")
    usd = f"US$ {out['result']['amount']:,.2f}"
    assert verify_answer(f"Em 2025 foram pagos {usd} [{derived.id}].", [dumped])["all_verified"] is True
    [claim] = verify_answer(f"Em 2025 foram empenhados {usd} [{derived.id}].", [dumped])["claims"]
    assert claim["reason"] == "metric_mismatch"


def test_ptax_value_has_no_metric(store, fake_http):
    orig = _original(store, 1_000_000.0, "BRL", period="2025")
    out = currency.convert_currency(orig.id, "total", "USD")
    fx = store.get(out["receipt_ids"][1])
    assert fx.values[0].metric is None
    assert "metric" not in fx.model_dump(mode="json")["values"][0]
