"""Offline tests for compare_claims using local fixtures (no network)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from starlette.testclient import TestClient

from server import main as server_main
from server.adapters import transparencia, usaspending
from server.adapters.base import HttpResult
from server.receipts import store as store_module
from server.receipts.model import canonical_sha256
from server.receipts.store import ReceiptStore
from server.tools import compare, spending
from server.tools.verify import verify_answer
from tests.schema_check import format_checker

ROOT = Path(__file__).resolve().parents[2]
US_FIXTURES = ROOT / "tests" / "fixtures" / "usaspending"
BR_FIXTURES = ROOT / "tests" / "fixtures" / "transparencia"
VALIDATOR = Draft202012Validator(
    json.loads((ROOT / "contracts" / "receipt.schema.json").read_text()),
    format_checker=format_checker(),
)


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = ReceiptStore(str(tmp_path / "receipts.db"))
    monkeypatch.setattr(store_module, "_store", s)
    monkeypatch.setattr(spending, "_adapters", {})
    yield s
    monkeypatch.setattr(store_module, "_store", None)
    monkeypatch.setattr(spending, "_adapters", {})


@pytest.fixture
def mock_us(monkeypatch):
    def fake(method, url, *, params=None, json_body=None, **kwargs):
        if "toptier_agencies" in url:
            raw = (US_FIXTURES / "toptier_agencies.json").read_bytes()
        elif "budgetary_resources" in url:
            raw = (US_FIXTURES / "budgetary_resources_080.json").read_bytes()
        else:
            raise AssertionError(f"unexpected US URL: {url}")
        return HttpResult(method, url, params or {}, json_body, 200, raw)

    monkeypatch.setattr(usaspending, "http_request", fake)


@pytest.fixture
def mock_br(monkeypatch):
    monkeypatch.setenv("PORTAL_TRANSPARENCIA_API_KEY", "test-key")

    def fake(method, url, *, params=None, json_body=None, **kwargs):
        if "orgaos-siafi" in url:
            raw = (BR_FIXTURES / "orgaos_siafi_mcti.json").read_bytes()
        elif "despesas/por-orgao" in url:
            page = (params or {}).get("pagina", 1)
            raw = (BR_FIXTURES / "despesas_por_orgao_24000_2025.json").read_bytes() if page == 1 else b"[]"
        else:
            raise AssertionError(f"unexpected BR URL: {url}")
        return HttpResult(method, url, params or {}, json_body, 200, raw)

    monkeypatch.setattr(transparencia, "http_request", fake)


def _assert_valid_receipt(receipt):
    VALIDATOR.validate(json.loads(receipt.model_dump_json()))


def test_us_obligated_vs_outlay_diagnoses_metric_mismatch(store, mock_us):
    summary = spending.agency_summary("US", "NASA", 2025, metric="obligated")
    [src_id] = summary["receipt_ids"]

    out = compare.compare_claims(
        claim_a="NASA obligated $28.8B in FY2025.",
        claim_b="NASA spent $26.8B in FY2025.",
        receipt_ids=[src_id],
        speaker_a="Statement A",
        speaker_b="Statement B",
    )

    assert "error" not in out
    result = out["result"]
    assert result["closer_to_official"] == "claim_a"
    assert result["reference"]["metric"] == "obligated"
    assert result["reference"]["period"] == "FY2025"
    assert result["reference"]["amount"] == pytest.approx(28_773_421_746.59)

    assert result["claim_a"]["status"] == "comparable"
    assert result["claim_a"]["matches_official"] is True
    assert result["claim_a"]["reason"] is None
    assert result["claim_a"]["error_pct"] == pytest.approx(0.09, abs=0.01)

    assert result["claim_b"]["status"] == "comparable"
    assert result["claim_b"]["matches_official"] is False
    assert result["claim_b"]["reason"] == "metric_mismatch"
    assert result["claim_b"]["matched_other"]["metric"] == "outlay"
    assert result["claim_b"]["matched_other"]["period"] == "FY2025"
    assert result["claim_b"]["matched_other"]["receipt_id"] == src_id
    assert "outlay" in result["explanation"]

    [derived_id] = out["receipt_ids"]
    derived = store.get(derived_id)
    assert derived.kind == "derived"
    assert derived.source == "spendproof"
    assert derived.endpoint == "compare_claims"
    assert derived.derived.inputs == [src_id]
    assert derived.response_sha256 == canonical_sha256(result)
    _assert_valid_receipt(derived)

    # Derived receipt backs every number returned (reference + error %s) in verify_answer.
    dumped = derived.model_dump(mode="json")
    a_pct = result["claim_a"]["error_pct"]
    b_pct = result["claim_b"]["error_pct"]
    text = (
        f"Official NASA FY2025 obligations were $28.8B [{derived_id}], "
        f"with Statement A off by {a_pct}% [{derived_id}] and Statement B off by {b_pct}% [{derived_id}]."
    )
    assert verify_answer(text, [dumped])["all_verified"] is True


def test_us_target_metric_outlay_flips_closer_claim(store, mock_us):
    summary = spending.agency_summary("US", "NASA", 2025, metric="obligated")
    [src_id] = summary["receipt_ids"]

    out = compare.compare_claims(
        claim_a="NASA obligated $28.8B in FY2025.",
        claim_b="NASA paid $26.8B in FY2025.",
        receipt_ids=[src_id],
        target_metric="outlay",
    )

    result = out["result"]
    assert result["closer_to_official"] == "claim_b"
    assert result["reference"]["metric"] == "outlay"
    assert result["claim_b"]["matches_official"] is True
    assert result["claim_b"]["reason"] is None
    assert result["claim_a"]["matches_official"] is False
    assert result["claim_a"]["reason"] == "metric_mismatch"
    assert result["claim_a"]["matched_other"]["metric"] == "obligated"


def test_br_pago_vs_empenhado_diagnoses_metric_mismatch(store, mock_br):
    r_pago = spending.agency_summary("BR", "MCTI", 2025, metric="pago")["receipt_ids"][0]
    r_emp = spending.agency_summary("BR", "MCTI", 2025, metric="empenhado")["receipt_ids"][0]

    out = compare.compare_claims(
        claim_a="O MCTI pagou R$ 6,41 bilhões em 2025.",
        claim_b="O MCTI gastou R$ 7,97 bilhões em 2025.",
        receipt_ids=[r_pago, r_emp],
        speaker_a="Nota oficial",
        speaker_b="Discurso B",
        target_metric="pago",
    )

    result = out["result"]
    assert result["closer_to_official"] == "claim_a"
    assert result["reference"]["unit"] == "BRL"
    assert result["reference"]["metric"] == "pago"
    assert result["claim_a"]["matches_official"] is True
    assert result["claim_a"]["reason"] is None
    assert result["claim_b"]["matches_official"] is False
    assert result["claim_b"]["reason"] == "metric_mismatch"
    assert result["claim_b"]["matched_other"]["metric"] == "empenhado"

    derived = store.get(out["receipt_ids"][0])
    assert derived.derived.inputs == [r_pago, r_emp]
    _assert_valid_receipt(derived)


def test_period_mismatch_across_fiscal_years(store, mock_us):
    r_2025 = spending.agency_summary("US", "NASA", 2025, metric="obligated")["receipt_ids"][0]
    r_2024 = spending.agency_summary("US", "NASA", 2024, metric="obligated")["receipt_ids"][0]

    out = compare.compare_claims(
        claim_a="NASA obligated $28.8B in FY2025.",
        claim_b="NASA obligated $27.2B in FY2024.",
        receipt_ids=[r_2025, r_2024],
        target_metric="obligated",
        target_period="FY2025",
    )

    result = out["result"]
    assert result["closer_to_official"] == "claim_a"
    assert result["claim_a"]["matches_official"] is True
    assert result["claim_b"]["matches_official"] is False
    assert result["claim_b"]["reason"] == "period_mismatch"
    assert result["claim_b"]["matched_other"]["period"] == "FY2024"
    _assert_valid_receipt(store.get(out["receipt_ids"][0]))


def test_same_number_different_metric_is_tie_with_metric_mismatch(store, mock_us):
    [src_id] = spending.agency_summary("US", "NASA", 2025, metric="obligated")["receipt_ids"]

    out = compare.compare_claims(
        claim_a="NASA obligated $28.8B in FY2025.",
        claim_b="NASA paid $28.8B in FY2025.",
        receipt_ids=[src_id],
    )

    result = out["result"]
    assert result["closer_to_official"] == "tie"
    assert result["claim_a"]["matches_official"] is True
    assert result["claim_a"]["reason"] is None
    assert result["claim_b"]["matches_official"] is False
    assert result["claim_b"]["reason"] == "metric_mismatch"


def test_value_mismatch_when_neither_matches_any_receipt_value(store, mock_us):
    [src_id] = spending.agency_summary("US", "NASA", 2025, metric="obligated")["receipt_ids"]

    out = compare.compare_claims(
        claim_a="NASA obligated $30B in FY2025.",
        claim_b="NASA obligated $40B in FY2025.",
        receipt_ids=[src_id],
    )

    result = out["result"]
    assert result["closer_to_official"] == "claim_a"
    assert result["claim_a"]["reason"] == "value_mismatch"
    assert result["claim_b"]["reason"] == "value_mismatch"
    assert result["claim_a"]["error_pct"] < result["claim_b"]["error_pct"]


def test_claim_without_number_reports_no_comparable_value_without_tool_error(store, mock_us):
    [src_id] = spending.agency_summary("US", "NASA", 2025, metric="obligated")["receipt_ids"]

    out = compare.compare_claims(
        claim_a="NASA obligated $28.8B in FY2025.",
        claim_b="NASA spent way too much money this year.",
        receipt_ids=[src_id],
    )

    assert "error" not in out
    result = out["result"]
    assert result["closer_to_official"] == "claim_a"
    assert result["claim_a"]["status"] == "comparable"
    assert result["claim_b"]["status"] == "no_comparable_value"
    assert result["claim_b"]["reason"] == "no_comparable_value"
    assert result["claim_b"]["amount"] is None
    assert result["claim_b"]["error_pct"] is None
    _assert_valid_receipt(store.get(out["receipt_ids"][0]))


def test_claim_with_mismatched_currency_unit_reports_no_comparable_value(store, mock_us):
    [src_id] = spending.agency_summary("US", "NASA", 2025, metric="obligated")["receipt_ids"]

    out = compare.compare_claims(
        claim_a="NASA gastou R$ 28,8 bilhões em 2025.",
        claim_b="NASA obligated $28.8B in FY2025.",
        receipt_ids=[src_id],
    )

    assert "error" not in out
    result = out["result"]
    assert result["closer_to_official"] == "claim_b"
    assert result["claim_a"]["status"] == "no_comparable_value"
    assert result["claim_a"]["reason"] == "no_comparable_value"
    assert result["claim_a"]["unit"] == "BRL"
    assert result["claim_b"]["status"] == "comparable"
    _assert_valid_receipt(store.get(out["receipt_ids"][0]))


def test_neither_claim_comparable_still_returns_valid_derived_receipt(store, mock_us):
    [src_id] = spending.agency_summary("US", "NASA", 2025, metric="obligated")["receipt_ids"]

    out = compare.compare_claims(
        claim_a="NASA spent a lot.",
        claim_b="NASA gastou R$ 10 bilhões.",
        receipt_ids=[src_id],
    )

    assert "error" not in out
    result = out["result"]
    assert result["closer_to_official"] is None
    assert result["claim_a"]["status"] == "no_comparable_value"
    assert result["claim_b"]["status"] == "no_comparable_value"
    derived = store.get(out["receipt_ids"][0])
    assert len(derived.values) == 1
    _assert_valid_receipt(derived)


def test_validation_and_not_found_errors(store, mock_us):
    [src_id] = spending.agency_summary("US", "NASA", 2025, metric="obligated")["receipt_ids"]

    assert compare.compare_claims("", "B", [src_id])["error"]["code"] == "bad_params"
    assert compare.compare_claims("A", "  ", [src_id])["error"]["code"] == "bad_params"
    assert compare.compare_claims("A", "B", [])["error"]["code"] == "bad_params"
    assert compare.compare_claims("A", "B", ["bad_id"])["error"]["code"] == "bad_params"
    assert compare.compare_claims("A", "B", ["rcpt_00000000"])["error"]["code"] == "not_found"
    assert compare.compare_claims("A", "B", [src_id], target_metric="bogus")["error"]["code"] == "bad_params"
    assert compare.compare_claims("A", "B", [src_id], target_metric="pago")["error"]["code"] == "not_found"
    assert compare.compare_claims("A", "B", [src_id], target_period="FY2010")["error"]["code"] == "not_found"


def test_derived_receipt_renders_at_receipt_page_and_tool_is_registered(store, mock_us):
    [src_id] = spending.agency_summary("US", "NASA", 2025, metric="obligated")["receipt_ids"]
    out = compare.compare_claims(
        claim_a="NASA obligated $28.8B in FY2025.",
        claim_b="NASA paid $26.8B in FY2025.",
        receipt_ids=[src_id],
    )
    [derived_id] = out["receipt_ids"]

    app = server_main.build_server().streamable_http_app()
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert "compare_claims" in health["tools"]

        page = client.get(f"/r/{derived_id}")
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        assert derived_id in page.text
        assert f'href="/r/{src_id}"' in page.text
        assert "compare_claims" in page.text


def test_matched_other_points_to_a_receipt_that_holds_that_value(store, mock_us):
    # US agency_summary receipts carry both totals (obligated and outlay), so the
    # obligated receipt is a valid source for the outlay figure too.
    obligated_id = spending.agency_summary("US", "NASA", 2025, metric="obligated")["receipt_ids"][0]
    outlay_id = spending.agency_summary("US", "NASA", 2025, metric="outlay")["receipt_ids"][0]

    out = compare.compare_claims(
        claim_a="NASA obligated $28.77B in FY2025",
        claim_b="NASA obligated $26.82B in FY2025",
        receipt_ids=[obligated_id, outlay_id],
        target_metric="obligated",
    )

    other = out["result"]["claim_b"]["matched_other"]
    assert other["metric"] == "outlay"
    assert other["receipt_id"] in (obligated_id, outlay_id)
    backing = [
        (v.label, v.amount, v.metric, v.period)
        for v in store.get(other["receipt_id"]).values
    ]
    assert (other["label"], other["amount"], other["metric"], other["period"]) in backing
