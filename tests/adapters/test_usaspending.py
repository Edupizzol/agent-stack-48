import json

import pytest

from server.adapters.base import BadParams, NotFound
from server.adapters.usaspending import USAspendingAdapter, fiscal_year_dates
from server.receipts.model import sha256_bytes
from tests.conftest import usaspending_fixture


@pytest.fixture
def adapter(fake_http):
    return USAspendingAdapter()


def test_fiscal_year_dates():
    assert fiscal_year_dates(2025) == ("2024-10-01", "2025-09-30")


@pytest.mark.parametrize("name", ["NASA", "nasa", "080", "80", "National Aeronautics and Space Administration", "aeronautics"])
def test_resolve_agency(adapter, name):
    assert adapter.resolve_agency(name)["toptier_code"] == "080"


def test_resolve_agency_is_cached(adapter, fake_http):
    adapter.resolve_agency("NASA")
    adapter.resolve_agency("080")
    assert len(fake_http.calls) == 1


def test_unknown_agency_is_not_found(adapter):
    with pytest.raises(NotFound):
        adapter.resolve_agency("Ministry of Magic")


def test_ambiguous_agency_is_bad_params(adapter):
    with pytest.raises(BadParams, match="ambiguous"):
        adapter.resolve_agency("Department of")


NASA_FY2025_OBLIGATED = 28773421746.59
NASA_FY2025_OUTLAY = 26820529908.4


def test_agency_summary(adapter, receipt_validator):
    result, receipts = adapter.agency_summary(agency="NASA", fiscal_year=2025)
    assert result == {
        "agency_name": "National Aeronautics and Space Administration",
        "agency_code": "080",
        "amount": NASA_FY2025_OBLIGATED,
        "metric": "obligated",
        "unit": "USD",
        "period": "FY2025",
        "obligated_amount": NASA_FY2025_OBLIGATED,
    }
    (r,) = receipts
    receipt_validator.validate(r.model_dump(mode="json"))
    assert r.source == "usaspending" and r.method == "GET"
    assert r.endpoint == "/api/v2/agency/080/budgetary_resources/"
    assert r.request_url == "https://api.usaspending.gov/api/v2/agency/080/budgetary_resources/"
    assert r.public_url == "https://www.usaspending.gov/agency/national-aeronautics-and-space-administration?fy=2025"
    assert r.response_sha256 == sha256_bytes(usaspending_fixture("budgetary_resources_080.json"))
    # One call returns both metrics: requested first, then the other.
    assert [(v.label, v.amount, v.metric, v.period) for v in r.values] == [
        ("NASA total obligations", NASA_FY2025_OBLIGATED, "obligated", "FY2025"),
        ("NASA total outlays", NASA_FY2025_OUTLAY, "outlay", "FY2025"),
    ]


def test_agency_summary_outlay(adapter, receipt_validator):
    result, (r,) = adapter.agency_summary(agency="NASA", fiscal_year=2025, metric="outlay")
    assert result["amount"] == result["outlay_amount"] == NASA_FY2025_OUTLAY
    assert result["metric"] == "outlay"
    assert "obligated_amount" not in result
    assert r.values[0].metric == "outlay" and r.values[0].amount == NASA_FY2025_OUTLAY
    assert result["amount"] != NASA_FY2025_OBLIGATED
    receipt_validator.validate(r.model_dump(mode="json"))


def test_agency_summary_year_without_data_is_not_found(adapter):
    # The fixture lists FY2027 with null totals.
    with pytest.raises(NotFound, match="FY2027"):
        adapter.agency_summary(agency="NASA", fiscal_year=2027)


@pytest.mark.parametrize("metric", ["pago", "empenhado", "spent", "paid"])
def test_unknown_metric_is_bad_params(adapter, fake_http, metric):
    for call in (
        lambda: adapter.agency_summary(agency="NASA", fiscal_year=2025, metric=metric),
        lambda: adapter.search_spending(query="satellite", fiscal_year=2025, agency=None, limit=3, metric=metric),
        lambda: adapter.top_recipients(fiscal_year=2025, agency=None, query=None, limit=3, metric=metric),
    ):
        with pytest.raises(BadParams, match="metric"):
            call()
    assert fake_http.calls == []


def test_top_recipients_has_no_outlay(adapter, fake_http):
    with pytest.raises(BadParams, match="lifetime"):
        adapter.top_recipients(fiscal_year=2025, agency="NASA", query=None, limit=3, metric="outlay")
    assert fake_http.calls == []


def test_search_spending_outlay(adapter, fake_http, receipt_validator):
    result, (r,) = adapter.search_spending(query="satellite", fiscal_year=2025, agency="NASA", limit=3, metric="outlay")
    body = fake_http.calls[-1]["json"]
    assert body["sort"] == "Total Outlays"
    assert "Total Outlays" in body["fields"]
    raw = json.loads(usaspending_fixture("spending_by_award_satellite_nasa.json"))["results"]
    assert result["metric"] == "outlay"
    assert [i["amount"] for i in result["items"]] == [x["Total Outlays"] for x in raw]
    assert result["total_amount"] == round(sum(x["Total Outlays"] for x in raw), 2)
    assert all(v.metric == "outlay" for v in r.values)
    assert r.values[1].label == f"award {raw[0]['Award ID']} outlays"
    receipt_validator.validate(r.model_dump(mode="json"))


def test_search_spending(adapter, fake_http, receipt_validator):
    result, receipts = adapter.search_spending(query="satellite", fiscal_year=2025, agency="NASA", limit=3)
    body = fake_http.calls[-1]["json"]
    assert body["filters"]["award_type_codes"] == ["A", "B", "C", "D"]
    assert body["filters"]["time_period"] == [{"start_date": "2024-10-01", "end_date": "2025-09-30"}]
    assert body["filters"]["keywords"] == ["satellite"]
    assert body["filters"]["agencies"][0]["name"] == "National Aeronautics and Space Administration"

    raw = json.loads(usaspending_fixture("spending_by_award_satellite_nasa.json"))["results"]
    assert [i["id"] for i in result["items"]] == [r["Award ID"] for r in raw]
    assert result["total_amount"] == round(sum(r["Award Amount"] for r in raw), 2)
    assert result["unit"] == "USD" and result["period"] == "FY2025" and result["metric"] == "obligated"
    assert body["sort"] == "Award Amount"
    first = result["items"][0]
    assert first["url"] == "https://www.usaspending.gov/award/" + raw[0]["generated_internal_id"]
    assert len(first["description"]) <= 280

    (r,) = receipts
    receipt_validator.validate(r.model_dump(mode="json"))
    assert r.method == "POST" and r.params == body
    assert len(r.values) == 1 + len(raw)
    assert all(v.metric == "obligated" for v in r.values)
    assert r.response_sha256 == sha256_bytes(usaspending_fixture("spending_by_award_satellite_nasa.json"))


def test_top_recipients(adapter, receipt_validator):
    result, receipts = adapter.top_recipients(fiscal_year=2025, agency="NASA", query=None, limit=3)
    assert result["recipients"][0] == {"name": "CALIFORNIA INSTITUTE OF TECHNOLOGY", "amount": 2297110426.23}
    assert len(result["recipients"]) == 3
    assert result["metric"] == "obligated"
    (r,) = receipts
    assert all(v.metric == "obligated" for v in r.values)
    receipt_validator.validate(r.model_dump(mode="json"))
    assert [v.amount for v in r.values] == [x["amount"] for x in result["recipients"]]


@pytest.mark.parametrize("fy", [2007, 2100])
def test_bad_fiscal_year(adapter, fy):
    with pytest.raises(BadParams):
        adapter.agency_summary(agency="NASA", fiscal_year=fy)


def test_short_query_is_bad_params(adapter):
    with pytest.raises(BadParams):
        adapter.search_spending(query="ab", fiscal_year=2025, agency=None, limit=10)
