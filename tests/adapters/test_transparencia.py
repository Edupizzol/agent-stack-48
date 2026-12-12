"""Portal da Transparência adapter, no network: httpx.request is monkeypatched.

Fixtures in tests/fixtures/transparencia/ follow the DTOs of the API's OpenAPI
spec (api.portaldatransparencia.gov.br/v3/api-docs); the amounts are made up.
"""
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator, FormatChecker

from server.adapters import transparencia
from server.adapters.base import AdapterError, BadParams, NotFound, SpendingAdapter, UpstreamError
from server.adapters.transparencia import TransparenciaAdapter, parse_brl

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "transparencia"
VALIDATOR = Draft202012Validator(
    json.loads((ROOT / "contracts" / "receipt.schema.json").read_text()),
    format_checker=FormatChecker(),
)

MCTI_TOTAL = 5_432_109_876.54 + 2_345_678_901.23 + 187_654_321.00 + 0.05


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class FakeAPI:
    """Stands in for httpx.request; routes by path + params, records calls."""

    def __init__(self, routes):
        self.routes = routes  # list of (predicate(path, params), bytes | status int)
        self.calls = []

    def __call__(self, method, url, *, params=None, json=None, headers=None, timeout=None):
        params = params or {}
        self.calls.append({"method": method, "url": url, "params": dict(params), "headers": headers})
        path = url.removeprefix(transparencia.BASE_URL)
        request = httpx.Request(method, url, params=params)
        for match, body in self.routes:
            if match(path, params):
                if isinstance(body, int):
                    return httpx.Response(body, content=b"{}", request=request)
                return httpx.Response(200, content=body, request=request)
        return httpx.Response(200, content=b"[]", request=request)


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("PORTAL_TRANSPARENCIA_API_KEY", "test-key")
    monkeypatch.setenv("SPENDPROOF_HTTP_CACHE", "0")


@pytest.fixture
def fake(monkeypatch, api_key):
    def install(routes):
        api = FakeAPI(routes)
        monkeypatch.setattr(httpx, "request", api)
        return api

    return install


def adapter():
    return TransparenciaAdapter(min_interval=0)


def page1(path, params):
    return params.get("pagina") == 1


# ------------------------------------------------------------- parse_brl


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1.234.567,89", 1234567.89),
        ("0,00", 0.0),
        ("0,05", 0.05),
        ("12,5", 12.5),
        ("999,99", 999.99),
        ("1.000", 1000.0),
        ("1.234.567", 1234567.0),
        ("-1.234,56", -1234.56),
        ("R$ 1.234,56", 1234.56),
        (" 7.890.123.456,78 ", 7890123456.78),
        ("1234.5", 1234.5),
        ("42", 42.0),
        (1234.5, 1234.5),
        (10, 10.0),
    ],
)
def test_parse_brl(raw, expected):
    assert parse_brl(raw) == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize("raw", ["", "abc", "1,2,3", None, True, {"v": 1}])
def test_parse_brl_rejects_garbage(raw):
    with pytest.raises(AdapterError):
        parse_brl(raw)


def test_parse_brl_is_exact_for_cents():
    # Decimal parsing: no 0.1+0.2 style drift on the cents.
    assert parse_brl("5.432.109.876,54") == 5432109876.54


# ------------------------------------------------------------- contract


def test_implements_protocol():
    a = adapter()
    assert a.country == "BR"
    for name in ("search_spending", "agency_summary", "top_recipients"):
        assert callable(getattr(a, name))
    _: SpendingAdapter = a  # static check only


def test_constructing_without_key_is_fine(monkeypatch):
    monkeypatch.delenv("PORTAL_TRANSPARENCIA_API_KEY", raising=False)
    TransparenciaAdapter()


def test_missing_key_raises_bad_params(monkeypatch):
    monkeypatch.delenv("PORTAL_TRANSPARENCIA_API_KEY", raising=False)
    called = []
    monkeypatch.setattr(httpx, "request", lambda *a, **k: called.append(1))
    with pytest.raises(BadParams, match="PORTAL_TRANSPARENCIA_API_KEY"):
        adapter().agency_summary(agency="24000", fiscal_year=2025)
    assert called == []


# ------------------------------------------------------------- agency_summary


def test_agency_summary_by_sigla(fake):
    api = fake([(page1, fixture("despesas_por_orgao_24000_2025.json"))])
    result, receipts = adapter().agency_summary(agency="MCTI", fiscal_year=2025)

    assert result == {
        "agency_name": "Ministério da Ciência, Tecnologia e Inovação",
        "agency_code": "24000",
        "obligated_amount": pytest.approx(MCTI_TOTAL),
        "unit": "BRL",
        "period": "2025",
    }
    assert result["obligated_amount"] == round(MCTI_TOTAL, 2)

    # One call: no lookup for a known sigla; key in the header, not the URL.
    assert len(api.calls) == 1
    call = api.calls[0]
    assert call["url"] == transparencia.BASE_URL + "/despesas/por-orgao"
    assert call["params"] == {"ano": 2025, "orgaoSuperior": "24000", "pagina": 1}
    assert call["headers"]["chave-api-dados"] == "test-key"

    assert len(receipts) == 1
    r = receipts[0]
    assert r.source == "portal_transparencia"
    assert r.kind == "source" and r.method == "GET"
    assert r.endpoint == "/api-de-dados/despesas/por-orgao"
    assert r.public_url == "https://portaldatransparencia.gov.br/orgaos/24000"
    assert "test-key" not in (r.request_url or "")
    assert r.response_sha256 == hashlib.sha256(fixture("despesas_por_orgao_24000_2025.json")).hexdigest()
    assert r.values[0].label == "obligated_amount"
    assert r.values[0].amount == result["obligated_amount"]
    assert all(v.unit == "BRL" and v.period == "2025" for v in r.values)


def test_receipt_validates_against_schema(fake):
    fake([(page1, fixture("despesas_por_orgao_24000_2025.json"))])
    _, receipts = adapter().agency_summary(agency="24000", fiscal_year=2025)
    for r in receipts:
        VALIDATOR.validate(json.loads(r.model_dump_json()))


def test_agency_summary_by_name_uses_lookup(fake):
    api = fake(
        [
            (lambda p, q: p == "/orgaos-siafi", fixture("orgaos_siafi_mcti.json")),
            (lambda p, q: p == "/despesas/por-orgao" and q.get("pagina") == 1,
             fixture("despesas_por_orgao_24000_2025.json")),
        ]
    )
    result, receipts = adapter().agency_summary(
        agency="Ministério da Ciência, Tecnologia e Inovação", fiscal_year=2025
    )
    assert result["agency_code"] == "24000"
    assert result["agency_name"] == "MINISTERIO DA CIENCIA, TECNOLOGIA E INOVACAO"
    assert [c["url"].rsplit("/api-de-dados", 1)[1] for c in api.calls] == [
        "/orgaos-siafi",
        "/despesas/por-orgao",
    ]
    # The lookup has no amounts, so only the spending call yields a receipt.
    assert len(receipts) == 1


def test_vinculada_code_uses_orgao_filter(fake):
    api = fake([(page1, fixture("despesas_por_orgao_24000_2025.json"))])
    adapter().agency_summary(agency="24201", fiscal_year=2025)
    assert api.calls[0]["params"] == {"ano": 2025, "orgao": "24201", "pagina": 1}


def test_unknown_agency_name_is_not_found(fake):
    fake([(lambda p, q: p == "/orgaos-siafi", fixture("orgaos_siafi_vazio.json"))])
    with pytest.raises(NotFound, match="Ministério da Magia"):
        adapter().agency_summary(agency="Ministério da Magia", fiscal_year=2025)


def test_unknown_agency_code_is_not_found(fake):
    fake([(page1, fixture("despesas_por_orgao_vazio.json"))])
    with pytest.raises(NotFound):
        adapter().agency_summary(agency="99999", fiscal_year=2025)


def test_pagination_adds_derived_total(fake):
    row = json.loads(fixture("despesas_por_orgao_24000_2025.json"))[1]
    full = json.dumps([{**row, "empenhado": "1.000,10"}] * transparencia.PAGE_SIZE).encode()
    last = json.dumps([{**row, "empenhado": "2,00"}]).encode()
    api = fake(
        [
            (lambda p, q: q.get("pagina") == 1, full),
            (lambda p, q: q.get("pagina") == 2, last),
        ]
    )
    result, receipts = adapter().agency_summary(agency="24000", fiscal_year=2025)

    assert len(api.calls) == 2
    assert result["obligated_amount"] == round(1000.10 * transparencia.PAGE_SIZE + 2.00, 2)
    derived, *sources = receipts
    assert derived.kind == "derived" and derived.source == "spendproof"
    assert derived.derived.inputs == [r.id for r in sources]
    assert derived.values[0].amount == result["obligated_amount"]
    assert [s.response_sha256 for s in sources] == [
        hashlib.sha256(full).hexdigest(),
        hashlib.sha256(last).hexdigest(),
    ]
    for r in receipts:
        VALIDATOR.validate(json.loads(r.model_dump_json()))


def test_http_errors_are_adapter_errors(fake):
    fake([(page1, 401)])
    with pytest.raises(BadParams):
        adapter().agency_summary(agency="24000", fiscal_year=2025)


def test_non_list_response_is_upstream_error(fake):
    fake([(page1, b'{"erro": "x"}')])
    with pytest.raises(UpstreamError):
        adapter().agency_summary(agency="24000", fiscal_year=2025)


@pytest.mark.parametrize("year", ["2025", 1999, True])
def test_bad_year(fake, year):
    fake([])
    with pytest.raises(BadParams):
        adapter().agency_summary(agency="24000", fiscal_year=year)


# ------------------------------------------------------------- search / top


def test_search_by_funcao(fake):
    api = fake([(page1, fixture("despesas_por_funcional_19_2025.json"))])
    result, receipts = adapter().search_spending(
        query="ciencia e tecnologia", fiscal_year=2025, agency=None, limit=1
    )
    assert api.calls[0]["url"].endswith("/despesas/por-funcional-programatica")
    assert api.calls[0]["params"] == {"ano": 2025, "funcao": "19", "pagina": 1}
    assert result["unit"] == "BRL" and result["period"] == "2025"
    assert result["total_amount"] == round(1234567.89 + 98765432.10, 2)
    assert len(result["items"]) == 1
    assert result["items"][0]["amount"] == 98765432.10
    assert receipts[0].public_url == "https://portaldatransparencia.gov.br/funcoes/19"
    VALIDATOR.validate(json.loads(receipts[0].model_dump_json()))


def test_search_with_agency_filters_rows(fake):
    fake([(page1, fixture("despesas_por_orgao_24000_2025.json"))])
    result, _ = adapter().search_spending(query="espacial", fiscal_year=2025, agency="MCTI", limit=10)
    assert [i["recipient"] for i in result["items"]] == ["Agência Espacial Brasileira"]
    assert result["total_amount"] == 187654321.00


def test_search_unknown_query_is_not_found(fake):
    fake([(lambda p, q: p == "/orgaos-siafi", fixture("orgaos_siafi_vazio.json"))])
    with pytest.raises(NotFound):
        adapter().search_spending(query="xyzzy", fiscal_year=2025, agency=None, limit=10)


def test_top_recipients_sorted(fake):
    fake([(page1, fixture("despesas_por_orgao_24000_2025.json"))])
    result, receipts = adapter().top_recipients(fiscal_year=2025, agency="24000", query=None, limit=2)
    assert [r["amount"] for r in result["recipients"]] == [5432109876.54, 2345678901.23]
    assert result["unit"] == "BRL"
    assert len(receipts) == 1


def test_top_recipients_requires_agency(fake):
    fake([])
    with pytest.raises(BadParams):
        adapter().top_recipients(fiscal_year=2025, agency=None, query=None, limit=10)


# ------------------------------------------------------------- rate limit


def test_throttle_spaces_calls(fake, monkeypatch):
    fake([(lambda p, q: True, fixture("despesas_por_orgao_24000_2025.json"))])
    clock = {"t": 100.0}
    sleeps = []
    monkeypatch.setattr(transparencia.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(transparencia.time, "sleep", lambda s: sleeps.append(s))
    a = TransparenciaAdapter(min_interval=0.7)
    a.agency_summary(agency="24000", fiscal_year=2025)
    a.agency_summary(agency="24000", fiscal_year=2025)
    assert sleeps == [pytest.approx(0.7)]
