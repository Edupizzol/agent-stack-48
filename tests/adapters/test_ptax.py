import json
from datetime import date
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from server.adapters import ptax
from server.adapters.base import BadParams, HttpResult, NotFound
from tests.schema_check import format_checker

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "ptax"
VALIDATOR = Draft202012Validator(
    json.loads((ROOT / "contracts" / "receipt.schema.json").read_text()),
    format_checker=format_checker(),
)

DAY = "dolar_dia_2025-03-14.json"
EMPTY = "dolar_dia_2025-03-15_vazio.json"
PERIOD = "dolar_periodo_2025-01-02_2025-01-08.json"


@pytest.fixture
def fake_http(monkeypatch):
    calls = []

    def install(fixture):
        raw = (FIXTURES / fixture).read_bytes()

        def fake(method, url, *, params=None, **kwargs):
            calls.append({"method": method, "url": url, "params": params})
            return HttpResult(method, url + "?fake", params or {}, None, 200, raw)

        monkeypatch.setattr(ptax, "http_request", fake)
        return calls

    return install


def _assert_valid(receipt):
    VALIDATOR.validate(json.loads(receipt.model_dump_json()))


def test_period_to_dates():
    assert ptax.period_to_dates("FY2025") == (date(2024, 10, 1), date(2025, 9, 30))
    assert ptax.period_to_dates("2025") == (date(2025, 1, 1), date(2025, 12, 31))
    assert ptax.period_to_dates("2025-03-14") == (date(2025, 3, 14), date(2025, 3, 14))
    with pytest.raises(BadParams):
        ptax.period_to_dates("Q1-2025")


def test_rate_on_date(fake_http):
    calls = fake_http(DAY)
    rate, receipt = ptax.rate_on_date("2025-03-14")

    assert rate == 5.7419
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"].endswith("CotacaoDolarDia(dataCotacao=@dataCotacao)")
    assert calls[0]["params"] == {"@dataCotacao": "'03-14-2025'", "$format": "json"}

    assert receipt.kind == "source" and receipt.source == "bcb_ptax"
    [value] = receipt.values
    assert value.amount == 5.7419
    assert value.unit == "BRL_per_USD"
    assert value.period == "2025-03-14"
    _assert_valid(receipt)


def test_rate_on_date_hash_is_of_raw_bytes(fake_http):
    import hashlib

    fake_http(DAY)
    _, receipt = ptax.rate_on_date(date(2025, 3, 14))
    assert receipt.response_sha256 == hashlib.sha256((FIXTURES / DAY).read_bytes()).hexdigest()


def test_rate_on_date_without_quote_is_not_found(fake_http):
    fake_http(EMPTY)
    with pytest.raises(NotFound):
        ptax.rate_on_date("2025-03-15")


def test_rate_on_date_bad_date():
    with pytest.raises(BadParams):
        ptax.rate_on_date("14/03/2025")


def test_rate_period_average(fake_http):
    calls = fake_http(PERIOD)
    rate, receipt = ptax.rate_period_average("2025-01-02", "2025-01-08", "2025")

    sells = [6.20860, 6.15630, 6.11190, 6.07410, 6.13210]
    assert rate == pytest.approx(sum(sells) / len(sells), abs=1e-5)
    assert calls[0]["url"].endswith(
        "CotacaoDolarPeriodo(dataInicial=@dataInicial,dataFinalCotacao=@dataFinalCotacao)"
    )
    assert calls[0]["params"] == {
        "@dataInicial": "'01-02-2025'",
        "@dataFinalCotacao": "'01-08-2025'",
        "$format": "json",
    }

    [value] = receipt.values
    assert value.label == "PTAX venda média 2025"
    assert value.amount == rate
    assert value.unit == "BRL_per_USD"
    assert value.period == "2025"
    assert receipt.excerpt["days_used"] == 5
    assert receipt.excerpt["first_date"] == "2025-01-02"
    assert receipt.excerpt["last_date"] == "2025-01-08"
    assert receipt.params == {"dataInicial": "2025-01-02", "dataFinalCotacao": "2025-01-08"}
    _assert_valid(receipt)


def test_rate_period_average_fiscal_year_dates(fake_http):
    calls = fake_http(PERIOD)
    start, end = ptax.period_to_dates("FY2025")
    _, receipt = ptax.rate_period_average(start, end, "FY2025")
    assert calls[0]["params"]["@dataInicial"] == "'10-01-2024'"
    assert calls[0]["params"]["@dataFinalCotacao"] == "'09-30-2025'"
    assert receipt.values[0].label == "PTAX venda média FY2025"


def test_rate_period_average_start_after_end():
    with pytest.raises(BadParams):
        ptax.rate_period_average("2025-12-31", "2025-01-01", "2025")
