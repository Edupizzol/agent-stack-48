import copy
import json
from pathlib import Path

import pytest

from server.tools.verify import extract_claims, extract_receipt_tags, verify_answer

EXAMPLES = Path(__file__).resolve().parents[2] / "contracts" / "examples"
NASA = json.loads((EXAMPLES / "source_usaspending.json").read_text())  # 24875000000.0 USD
PCT = json.loads((EXAMPLES / "derived_percent_change.json").read_text())  # 3.2 percent


def receipt(base: dict, rid: str, amount: float, unit: str) -> dict:
    r = copy.deepcopy(base)
    r["id"] = rid
    r["values"] = [{"label": "value", "amount": amount, "unit": unit, "period": "FY2025"}]
    return r


def statuses(result: dict) -> list[tuple[str, str]]:
    return [(c["text_span"], c["status"]) for c in result["claims"]]


# 1
def test_extract_receipt_tags_unique_in_order():
    text = "A [rcpt_7f3a9c21], B [rcpt_2c8e5f10], again [rcpt_7f3a9c21], bad [rcpt_XYZ]."
    assert extract_receipt_tags(text) == ["rcpt_7f3a9c21", "rcpt_2c8e5f10"]


# 2
@pytest.mark.parametrize(
    ("text", "amount", "unit"),
    [
        ("$24.9B", 24.9e9, "USD"),
        ("US$ 1,234.5", 1234.5, "USD"),
        ("USD 5 million", 5e6, "USD"),
        ("7.5 thousand dollars", 7500, "USD"),
        ("$12K", 12000, "USD"),
        ("R$ 1.234,5", 1234.5, "BRL"),
        ("R$ 2,5 mil", 2500, "BRL"),
        ("BRL 3 milhões", 3e6, "BRL"),
        ("10 bilhões de reais", 10e9, "BRL"),
        ("3.2%", 3.2, "percent"),
        ("4,5 por cento", 4.5, "percent"),
    ],
)
def test_extract_claims_formats(text, amount, unit):
    [claim] = extract_claims(f"Total: {text} in FY2025 [rcpt_7f3a9c21].")
    assert claim["text_span"] == text
    assert claim["amount"] == pytest.approx(amount)
    assert claim["unit"] == unit


# 3
def test_exact_value_with_tag_is_verified():
    result = verify_answer("NASA obligated $24.9B in FY2025 [rcpt_7f3a9c21].", [NASA])
    assert result == {
        "claims": [{
            "text_span": "$24.9B",
            "amount": 24.9e9,
            "unit": "USD",
            "status": "verified",
            "receipt_id": "rcpt_7f3a9c21",
        }],
        "all_verified": True,
    }


# 4
def test_invented_number_is_flagged():
    text = "NASA obligated $24.9B [rcpt_7f3a9c21], up 3.2% [rcpt_2c8e5f10], and spent $31.7B on rockets [rcpt_7f3a9c21]."
    result = verify_answer(text, [NASA, PCT])
    assert result["all_verified"] is False
    unverified = [c for c in result["claims"] if c["status"] == "unverified"]
    assert unverified == [{
        "text_span": "$31.7B", "amount": 31.7e9, "unit": "USD", "status": "unverified", "receipt_id": None,
    }]


# 5
def test_rounding_to_shown_significant_figures():
    r = receipt(NASA, "rcpt_00000001", 1234567890, "USD")
    result = verify_answer("The program cost $1.2 billion [rcpt_00000001].", [r])
    assert statuses(result) == [("$1.2 billion", "verified")]
    assert result["claims"][0]["receipt_id"] == "rcpt_00000001"


@pytest.mark.parametrize(
    ("text", "amount", "status"),
    [
        ("$30 billion", 25400000000, "unverified"),
        ("$1,000", 1499, "unverified"),
        ("$25 billion", 24875000000, "verified"),
        ("$24.9 billion", 24875000000, "verified"),
    ],
)
def test_trailing_zeros_are_significant(text, amount, status):
    r = receipt(NASA, "rcpt_00000004", amount, "USD")
    result = verify_answer(f"Spent {text} [rcpt_00000004].", [r])
    assert statuses(result) == [(text, status)]


# 6
def test_brazilian_format():
    r = receipt(NASA, "rcpt_00000002", 3412345678.9, "BRL")
    text = "O órgão gastou R$ 3,4 bilhões [rcpt_00000002], sendo R$ 3.412.345.678,90 no total [rcpt_00000002]."
    result = verify_answer(text, [r])
    assert statuses(result) == [("R$ 3,4 bilhões", "verified"), ("R$ 3.412.345.678,90", "verified")]
    assert result["claims"][0]["amount"] == pytest.approx(3.4e9)


# 7
def test_percent():
    result = verify_answer("Spending grew 3.2% [rcpt_2c8e5f10], not 3.5% [rcpt_2c8e5f10].", [PCT])
    assert statuses(result) == [("3.2%", "verified"), ("3.5%", "unverified")]
    assert result["claims"][0]["unit"] == "percent"


# 8
def test_relative_tolerance_half_percent():
    # 24,870,000,000 shows 11 significant figures, so rounding does not match, but it is 0.02% off.
    text = "Close: $24,870,000,000 [rcpt_7f3a9c21]. Too far: $25.1 billion [rcpt_7f3a9c21]."
    result = verify_answer(text, [NASA])
    assert statuses(result) == [("$24,870,000,000", "verified"), ("$25.1 billion", "unverified")]


# 9
def test_unit_must_match_unless_derived_conversion():
    # Same digits, wrong currency: the USD receipt does not back a BRL claim.
    result = verify_answer("NASA: R$ 24,9 bilhões [rcpt_7f3a9c21].", [NASA])
    assert statuses(result) == [("R$ 24,9 bilhões", "unverified")]

    conversion = receipt(PCT, "rcpt_00000003", 124375000000.0, "BRL")
    conversion["source"] = "spendproof"
    text = "NASA: $24.9B [rcpt_7f3a9c21], about R$ 124,4 bilhões [rcpt_00000003]."
    result = verify_answer(text, [NASA, conversion])
    assert statuses(result) == [("$24.9B", "verified"), ("R$ 124,4 bilhões", "verified")]
    assert result["claims"][1]["receipt_id"] == "rcpt_00000003"


# 10
def test_only_cited_receipts_count():
    # No tag in the text: the receipt is not cited, so the number is unverified.
    result = verify_answer("NASA obligated $24.9B in FY2025.", [NASA])
    assert statuses(result) == [("$24.9B", "unverified")]
    assert result["all_verified"] is False

    # Explicit receipt_ids replace the tags.
    result = verify_answer("NASA obligated $24.9B in FY2025.", [NASA], receipt_ids=["rcpt_7f3a9c21"])
    assert statuses(result) == [("$24.9B", "verified")]

    # Years, fiscal years and receipt tags are not claims.
    assert extract_claims("In FY2025 and 2024 [rcpt_12345678] nothing changed.") == []
