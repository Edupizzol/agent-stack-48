import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from server.receipts.model import (
    Receipt,
    Value,
    canonical_sha256,
    make_derived_receipt,
    make_source_receipt,
    new_receipt_id,
    sha256_bytes,
)
from tests.schema_check import format_checker

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "contracts" / "receipt.schema.json").read_text())
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=format_checker())
EXAMPLES = sorted((ROOT / "contracts" / "examples").glob("*.json"))


def _source(**overrides):
    kwargs = dict(
        source="usaspending",
        method="POST",
        endpoint="/api/v2/search/spending_by_award/",
        params={"query": "nasa", "fiscal_year": 2025},
        request_url="https://api.usaspending.gov/api/v2/search/spending_by_award/",
        public_url="https://www.usaspending.gov/search",
        raw=b'{"results": [{"Award Amount": 1000.5}]}',
        excerpt={"results": [{"Award Amount": 1000.5}]},
        values=[Value(label="total", amount=1000.5, unit="USD", period="FY2025")],
    )
    kwargs.update(overrides)
    return make_source_receipt(**kwargs)


def _derived(**overrides):
    result = [{"label": "pct_change", "amount": 12.5, "unit": "percent", "period": "FY2025"}]
    kwargs = dict(
        source="sandcovery",
        endpoint="compute",
        params={"receipt_ids": ["rcpt_00000001", "rcpt_00000002"]},
        inputs=["rcpt_00000001", "rcpt_00000002"],
        code="result = {'label': 'pct_change', 'amount': 12.5, 'unit': 'percent', 'period': 'FY2025'}",
        result=result,
        stdout="ok\n",
        values=[Value(**result[0])],
    )
    kwargs.update(overrides)
    return make_derived_receipt(**kwargs)


def _assert_valid(receipt: Receipt):
    data = json.loads(receipt.model_dump_json())
    VALIDATOR.validate(data)
    # jsonschema only checks "date-time" if rfc3339-validator is installed; check it here too.
    assert data["retrieved_at"].endswith("Z")
    assert datetime.fromisoformat(data["retrieved_at"]).utcoffset().total_seconds() == 0


# --- IDs and hashes -------------------------------------------------------


def test_new_receipt_id_format_and_uniqueness():
    ids = {new_receipt_id() for _ in range(1000)}
    assert len(ids) == 1000
    assert all(re.fullmatch(r"rcpt_[0-9a-f]{8}", i) for i in ids)


def test_sha256_bytes_matches_hashlib():
    data = b"\x00\xffraw bytes \xc3\xa9"
    assert sha256_bytes(data) == hashlib.sha256(data).hexdigest()
    assert sha256_bytes(b"") == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def test_canonical_sha256_is_stable_across_key_order():
    a = {"b": 1, "a": [1, 2, {"y": 2, "x": 1}]}
    b = {"a": [1, 2, {"x": 1, "y": 2}], "b": 1}
    assert canonical_sha256(a) == canonical_sha256(b)
    expected = hashlib.sha256(b'{"a":[1,2,{"x":1,"y":2}],"b":1}').hexdigest()
    assert canonical_sha256(a) == expected


def test_canonical_sha256_changes_with_content():
    assert canonical_sha256({"a": 1}) != canonical_sha256({"a": 2})


def test_source_hash_is_of_raw_bytes_not_excerpt():
    raw = b'{"x":   1}'
    r = _source(raw=raw, excerpt={"x": 1})
    assert r.response_sha256 == hashlib.sha256(raw).hexdigest()


# --- factories ------------------------------------------------------------


def test_make_source_receipt_fields():
    r = _source()
    assert r.kind == "source"
    assert r.derived is None
    assert re.fullmatch(r"rcpt_[0-9a-f]{8}", r.id)
    _assert_valid(r)


def test_make_derived_receipt_fields():
    r = _derived()
    assert r.kind == "derived"
    assert r.method == "COMPUTE"
    assert r.request_url is None and r.public_url is None
    assert r.excerpt == [{"label": "pct_change", "amount": 12.5, "unit": "percent", "period": "FY2025"}]
    assert r.response_sha256 == canonical_sha256(r.excerpt)
    assert r.derived.stdout_sha256 == hashlib.sha256(b"ok\n").hexdigest()
    assert r.derived.inputs == ["rcpt_00000001", "rcpt_00000002"]
    _assert_valid(r)


@pytest.mark.parametrize("source", ["usaspending", "portal_transparencia", "bcb_ptax"])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_every_source_receipt_matches_schema(source, method):
    _assert_valid(_source(source=source, method=method))


@pytest.mark.parametrize("source", ["sandcovery", "spendproof"])
@pytest.mark.parametrize("result", [{"a": 1}, [1, 2.5], 3.0, "text", None])
def test_every_derived_receipt_matches_schema(source, result):
    _assert_valid(_derived(source=source, result=result))


def test_source_receipt_dump_has_no_derived_key():
    data = _source().model_dump()
    assert "derived" not in data
    assert data["request_url"] is not None


def test_derived_receipt_keeps_null_urls_in_dump():
    data = _derived().model_dump()
    assert data["request_url"] is None and "request_url" in data
    assert data["public_url"] is None and "public_url" in data


# --- model mirrors the schema --------------------------------------------


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_contract_examples_round_trip(path):
    data = json.loads(path.read_text())
    r = Receipt.model_validate(data)
    assert json.loads(r.model_dump_json()) == data


def test_extra_fields_forbidden():
    data = json.loads(_source().model_dump_json())
    data["unexpected"] = 1
    with pytest.raises(ValidationError):
        Receipt.model_validate(data)
    with pytest.raises(ValidationError):
        Value(label="x", amount=1, unit="USD", period="2025", extra=1)


def test_wrong_source_for_kind_rejected():
    with pytest.raises(ValidationError):
        _source(source="sandcovery")
    with pytest.raises(ValidationError):
        _derived(source="usaspending")


def test_source_receipt_cannot_compute():
    with pytest.raises(ValidationError):
        _source(method="COMPUTE")


def test_values_must_not_be_empty():
    with pytest.raises(ValidationError):
        _source(values=[])


def test_derived_inputs_must_be_receipt_ids():
    with pytest.raises(ValidationError):
        _derived(inputs=["not-an-id"])
    with pytest.raises(ValidationError):
        _derived(inputs=[])


# ---- metric (issue #36) ----------------------------------------------------


def test_value_metric_is_kept_in_json():
    r = _source(values=[Value(label="t", amount=1.0, unit="USD", period="FY2025", metric="outlay")])
    data = json.loads(r.model_dump_json())
    assert data["values"][0]["metric"] == "outlay"
    VALIDATOR.validate(data)
    assert Receipt.model_validate(data).values[0].metric == "outlay"


def test_value_without_metric_omits_the_key():
    # The schema has no null for metric, so an unknown metric is left out.
    r = _source()
    data = json.loads(r.model_dump_json())
    assert "metric" not in data["values"][0]
    assert "metric" not in r.model_dump(mode="json")["values"][0]
    VALIDATOR.validate(data)


def test_value_rejects_unknown_metric():
    with pytest.raises(ValidationError):
        Value(label="t", amount=1.0, unit="USD", period="FY2025", metric="spent")
