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


def test_agency_summary(adapter, receipt_validator):
    result, receipts = adapter.agency_summary(agency="NASA", fiscal_year=2025)
    assert result == {
        "agency_name": "National Aeronautics and Space Administration",
        "agency_code": "080",
        "obligated_amount": 22647329829.62,
        "unit": "USD",
        "period": "FY2025",
    }
    (r,) = receipts
    receipt_validator.validate(r.model_dump(mode="json"))
    assert r.source == "usaspending" and r.method == "GET"
    assert r.endpoint == "/api/v2/agency/080/obligations_by_award_category/"
    assert r.request_url == "https://api.usaspending.gov/api/v2/agency/080/obligations_by_award_category/?fiscal_year=2025"
    assert r.public_url == "https://www.usaspending.gov/agency/national-aeronautics-and-space-administration?fy=2025"
    assert r.response_sha256 == sha256_bytes(usaspending_fixture("obligations_by_award_category_080_fy2025.json"))
    assert r.values[0].amount == 22647329829.62 and r.values[0].period == "FY2025"
    assert {v.label for v in r.values} >= {"NASA total obligations", "NASA contracts obligations"}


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
    assert result["unit"] == "USD" and result["period"] == "FY2025"
    first = result["items"][0]
    assert first["url"] == "https://www.usaspending.gov/award/" + raw[0]["generated_internal_id"]
    assert len(first["description"]) <= 280

    (r,) = receipts
    receipt_validator.validate(r.model_dump(mode="json"))
    assert r.method == "POST" and r.params == body
    assert len(r.values) == 1 + len(raw)
    assert r.response_sha256 == sha256_bytes(usaspending_fixture("spending_by_award_satellite_nasa.json"))


def test_top_recipients(adapter, receipt_validator):
    result, receipts = adapter.top_recipients(fiscal_year=2025, agency="NASA", query=None, limit=3)
    assert result["recipients"][0] == {"name": "CALIFORNIA INSTITUTE OF TECHNOLOGY", "amount": 2297110426.23}
    assert len(result["recipients"]) == 3
    (r,) = receipts
    receipt_validator.validate(r.model_dump(mode="json"))
    assert [v.amount for v in r.values] == [x["amount"] for x in result["recipients"]]


@pytest.mark.parametrize("fy", [2007, 2100])
def test_bad_fiscal_year(adapter, fy):
    with pytest.raises(BadParams):
        adapter.agency_summary(agency="NASA", fiscal_year=fy)


def test_short_query_is_bad_params(adapter):
    with pytest.raises(BadParams):
        adapter.search_spending(query="ab", fiscal_year=2025, agency=None, limit=10)
