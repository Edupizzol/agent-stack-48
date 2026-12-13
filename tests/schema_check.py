"""JSON Schema validation of receipts with a `date-time` check that really runs.

jsonschema's FormatChecker only checks `date-time` when the optional
`rfc3339-validator` package is installed; without it any string passes. This
module registers an RFC 3339 check of its own, so the schema tests validate
`retrieved_at` with no extra dependency.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "contracts" / "receipt.schema.json"

_RFC3339 = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$"
)


def is_rfc3339_date_time(value: object) -> bool:
    if not isinstance(value, str):
        return True  # formats only apply to strings
    if not _RFC3339.match(value):
        return False
    try:
        datetime.fromisoformat(value.replace("z", "Z").replace("t", "T"))
    except ValueError:
        return False
    return True


def format_checker() -> FormatChecker:
    checker = FormatChecker()
    checker.checks("date-time")(is_rfc3339_date_time)
    return checker


def receipt_validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text())
    return Draft202012Validator(schema, format_checker=format_checker())
