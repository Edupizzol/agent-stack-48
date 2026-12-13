import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from tests.schema_check import format_checker

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "contracts" / "receipt.schema.json").read_text())
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=format_checker())
EXAMPLES = sorted((ROOT / "contracts" / "examples").glob("*.json"))


def test_schema_is_valid():
    Draft202012Validator.check_schema(SCHEMA)


def test_has_examples():
    assert len(EXAMPLES) >= 2


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_example_matches_schema(path):
    VALIDATOR.validate(json.loads(path.read_text()))


def test_source_receipt_cannot_have_derived():
    receipt = json.loads((ROOT / "contracts" / "examples" / "source_usaspending.json").read_text())
    receipt["derived"] = {"inputs": ["rcpt_00000000"], "code": "x", "stdout_sha256": "0" * 64}
    assert not VALIDATOR.is_valid(receipt)


def test_derived_receipt_requires_derived_block():
    receipt = json.loads((ROOT / "contracts" / "examples" / "derived_percent_change.json").read_text())
    del receipt["derived"]
    assert not VALIDATOR.is_valid(receipt)


# retrieved_at is checked for real (issue #40): the stock FormatChecker skips
# `date-time` unless rfc3339-validator is installed.
@pytest.mark.parametrize(
    "value",
    ["2026-12-12T20:15:03Z", "2026-12-12T20:15:03.123+00:00", "2026-12-12t20:15:03-03:00"],
)
def test_retrieved_at_accepts_rfc3339(value):
    receipt = json.loads((ROOT / "contracts" / "examples" / "source_usaspending.json").read_text())
    receipt["retrieved_at"] = value
    VALIDATOR.validate(receipt)


@pytest.mark.parametrize(
    "value",
    [
        "yesterday",
        "2026-12-12",  # a date, not a date-time
        "2026-12-12T20:15:03",  # no timezone
        "2026-12-12 20:15:03Z",  # space instead of T
        "2026-13-12T20:15:03Z",  # month 13
        "2026-02-30T20:15:03Z",  # no such day
    ],
)
def test_retrieved_at_rejects_non_rfc3339(value):
    receipt = json.loads((ROOT / "contracts" / "examples" / "source_usaspending.json").read_text())
    receipt["retrieved_at"] = value
    assert not VALIDATOR.is_valid(receipt)


def test_stock_format_checker_would_miss_it():
    # Documents why tests.schema_check exists; if this starts failing, rfc3339-validator
    # got installed and the custom check is no longer needed.
    from jsonschema import FormatChecker

    assert FormatChecker().conforms("yesterday", "date-time")


@pytest.mark.parametrize("metric", ["obligated", "outlay", "empenhado", "liquidado", "pago"])
def test_value_metric_is_optional_enum(metric):
    receipt = json.loads((ROOT / "contracts" / "examples" / "source_usaspending.json").read_text())
    receipt["values"][0]["metric"] = metric
    VALIDATOR.validate(receipt)
    del receipt["values"][0]["metric"]
    VALIDATOR.validate(receipt)


@pytest.mark.parametrize("metric", ["spent", "", None, "OBLIGATED"])
def test_value_metric_rejects_unknown(metric):
    receipt = json.loads((ROOT / "contracts" / "examples" / "source_usaspending.json").read_text())
    receipt["values"][0]["metric"] = metric
    assert not VALIDATOR.is_valid(receipt)
