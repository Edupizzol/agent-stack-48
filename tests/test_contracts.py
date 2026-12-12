import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "contracts" / "receipt.schema.json").read_text())
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=FormatChecker())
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
