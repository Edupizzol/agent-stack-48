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
            "metric": "obligated",
            "period": "FY2025",
            "status": "verified",
            "receipt_id": "rcpt_7f3a9c21",
            "reason": None,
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
        "text_span": "$31.7B", "amount": 31.7e9, "unit": "USD", "metric": "obligated", "period": None,
        "status": "unverified", "receipt_id": None, "reason": "value_mismatch",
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


# ---------------------------------------------------------------------------
# Metric (issue #36) and period (issue #40)
# ---------------------------------------------------------------------------


def rcpt(rid: str, *values: tuple) -> dict:
    """A receipt with values given as (amount, unit, period, metric)."""
    r = copy.deepcopy(NASA)
    r["id"] = rid
    r["values"] = []
    for i, (amount, unit, period, metric) in enumerate(values):
        v = {"label": f"v{i}", "amount": amount, "unit": unit, "period": period}
        if metric is not None:
            v["metric"] = metric
        r["values"].append(v)
    return r


def reasons(result: dict) -> list[tuple[str, str, str | None]]:
    return [(c["text_span"], c["status"], c["reason"]) for c in result["claims"]]


# NASA FY2025: obligated 28.77B, outlay 26.82B, in the same receipt (like agency_summary).
NASA_BOTH = rcpt("rcpt_0000000a", (28773421746.59, "USD", "FY2025", "obligated"), (26820529908.4, "USD", "FY2025", "outlay"))
# Ministério da Saúde 2025 (calendar year), one receipt per metric.
MS_EMPENHADO = rcpt("rcpt_0000000e", (241456789012.33, "BRL", "2025", "empenhado"))
MS_PAGO = rcpt("rcpt_0000000f", (215025308642.59, "BRL", "2025", "pago"))


def test_each_metric_verified_by_its_own_value():
    text = "In FY2025 NASA obligated $28.8B and outlaid $26.8B [rcpt_0000000a]."
    result = verify_answer(text, [NASA_BOTH])
    assert reasons(result) == [("$28.8B", "verified", None), ("$26.8B", "verified", None)]
    assert [c["metric"] for c in result["claims"]] == ["obligated", "outlay"]
    assert [c["period"] for c in result["claims"]] == ["FY2025", "FY2025"]


def test_wrong_metric_is_metric_mismatch():
    # The number is the obligated total, but the text calls it outlays.
    result = verify_answer("NASA outlays were $28.8B in FY2025 [rcpt_0000000a].", [NASA_BOTH])
    [claim] = result["claims"]
    assert claim["status"] == "unverified"
    assert claim["reason"] == "metric_mismatch"
    assert claim["receipt_id"] == "rcpt_0000000a"  # the receipt the number came from
    assert claim["metric"] == "outlay"  # what the text said
    assert result["all_verified"] is False


def test_metric_mismatch_only_when_no_value_of_the_right_metric_matches():
    # Same number in two receipts: the one with the right metric verifies it.
    wrong = rcpt("rcpt_00000011", (5e9, "USD", "FY2025", "obligated"))
    right = rcpt("rcpt_00000012", (5e9, "USD", "FY2025", "outlay"))
    result = verify_answer("Outlays: $5B [rcpt_00000011] [rcpt_00000012].", [wrong, right])
    assert reasons(result) == [("$5B", "verified", None)]
    assert result["claims"][0]["receipt_id"] == "rcpt_00000012"


@pytest.mark.parametrize(
    ("text", "status", "reason"),
    [
        # "paid" is outlay (US) or pago (BR): fine for outlay, not for obligated.
        ("NASA paid out $26.8B in FY2025 [rcpt_0000000a].", "verified", None),
        ("NASA paid $28.8B in FY2025 [rcpt_0000000a].", "unverified", "metric_mismatch"),
        # "committed" is obligated (US) or empenhado (BR).
        ("NASA committed $28.8B in FY2025 [rcpt_0000000a].", "verified", None),
        ("NASA committed $26.8B in FY2025 [rcpt_0000000a].", "unverified", "metric_mismatch"),
        # No metric word: the metric is not checked.
        ("NASA: $26.8B in FY2025 [rcpt_0000000a].", "verified", None),
        # "spent" does not name a metric.
        ("NASA spent $28.8B in FY2025 [rcpt_0000000a].", "verified", None),
    ],
)
def test_metric_words(text, status, reason):
    [claim] = verify_answer(text, [NASA_BOTH])["claims"]
    assert (claim["status"], claim["reason"]) == (status, reason)


def test_ambiguous_word_reports_no_single_metric():
    [claim] = verify_answer("NASA paid $28.8B in FY2025 [rcpt_0000000a].", [NASA_BOTH])["claims"]
    assert claim["metric"] is None


def test_value_without_metric_is_not_checked():
    # Percent changes and exchange rates usually have no metric.
    result = verify_answer("Outlays grew 3.2% [rcpt_2c8e5f10].", [PCT])
    assert reasons(result) == [("3.2%", "verified", None)]
    assert result["claims"][0]["metric"] == "outlay"


@pytest.mark.parametrize(
    "text",
    [
        # The metric word next to each number decides, before or after it.
        "Em 2025 o Ministério da Saúde empenhou R$ 241,5 bilhões [rcpt_0000000e] e pagou R$ 215 bilhões [rcpt_0000000f].",
        "Em 2025 foram R$ 241,5 bilhões empenhados [rcpt_0000000e] e R$ 215 bilhões pagos [rcpt_0000000f].",
        # A word reaches past another number only when the number has none of its own.
        "Em 2025 o MS empenhou R$ 241,5 bilhões [rcpt_0000000e], e R$ 215 bilhões foram pagos [rcpt_0000000f].",
        "Empenho do MS em 2025: R$ 241,5 bilhões [rcpt_0000000e]. Pagamentos: R$ 215 bilhões [rcpt_0000000f].",
    ],
)
def test_portuguese_metrics_two_numbers(text):
    result = verify_answer(text, [MS_EMPENHADO, MS_PAGO])
    assert [(c["status"], c["metric"]) for c in result["claims"]] == [
        ("verified", "empenhado"), ("verified", "pago"),
    ]


def test_empenhado_called_pago_is_metric_mismatch():
    # Issue #36 done criterion: calling the empenhado amount "pago".
    text = "Em 2025 o Ministério da Saúde pagou R$ 241,5 bilhões [rcpt_0000000e]."
    [claim] = verify_answer(text, [MS_EMPENHADO, MS_PAGO])["claims"]
    assert (claim["status"], claim["reason"], claim["metric"]) == ("unverified", "metric_mismatch", "pago")
    assert claim["receipt_id"] == "rcpt_0000000e"


def test_restos_a_pagar_is_not_pago():
    text = "Restos a pagar do MS em 2025: R$ 241,5 bilhões [rcpt_0000000e]."
    [claim] = verify_answer(text, [MS_EMPENHADO])["claims"]
    assert claim["status"] == "verified"


def test_liquidado():
    liq = rcpt("rcpt_00000013", (230e9, "BRL", "2025", "liquidado"))
    assert reasons(verify_answer("O MS liquidou R$ 230 bilhões em 2025 [rcpt_00000013].", [liq])) == [
        ("R$ 230 bilhões", "verified", None)
    ]
    assert reasons(verify_answer("O MS pagou R$ 230 bilhões em 2025 [rcpt_00000013].", [liq])) == [
        ("R$ 230 bilhões", "unverified", "metric_mismatch")
    ]


# ---- period --------------------------------------------------------------


def test_wrong_year_is_period_mismatch():
    # Issue #40: "US$ 25 bi em 2024" citing a FY2025 receipt with that value.
    r = rcpt("rcpt_00000020", (24.9e9, "USD", "FY2025", "obligated"))
    [claim] = verify_answer("A NASA teve US$ 25 bi em 2024 [rcpt_00000020].", [r])["claims"]
    assert claim["status"] == "unverified"
    assert claim["reason"] == "period_mismatch"
    assert claim["receipt_id"] == "rcpt_00000020"
    assert claim["period"] == "2024"
    # Same number and year as the receipt: verified.
    assert verify_answer("A NASA teve US$ 25 bi em 2025 [rcpt_00000020].", [r])["all_verified"] is True
    # Calling a US obligation "empenhado" is the wrong metric.
    [claim] = verify_answer("A NASA empenhou US$ 25 bi em 2025 [rcpt_00000020].", [r])["claims"]
    assert claim["reason"] == "metric_mismatch"


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("NASA obligated $28.8B in FY2025 [rcpt_0000000a].", "verified"),
        ("NASA obligated $28.8B in FY25 [rcpt_0000000a].", "verified"),
        ("NASA obligated $28.8B in fiscal year 2025 [rcpt_0000000a].", "verified"),
        ("NASA obligated $28.8B in 2025 [rcpt_0000000a].", "verified"),  # bare year: either kind
        ("No ano fiscal de 2025 a NASA obligated $28.8B [rcpt_0000000a].", "verified"),
        ("NASA obligated $28.8B in FY2024 [rcpt_0000000a].", "unverified"),
        ("NASA obligated $28.8B in 2024 [rcpt_0000000a].", "unverified"),
        ("NASA obligated $28.8B in calendar year 2025 [rcpt_0000000a].", "unverified"),  # FY is not CY
        ("NASA obligated $28.8B [rcpt_0000000a].", "verified"),  # no period stated: not checked
    ],
)
def test_period_against_fiscal_year_value(text, status):
    [claim] = verify_answer(text, [NASA_BOTH])["claims"]
    assert claim["status"] == status
    assert claim["reason"] == (None if status == "verified" else "period_mismatch")


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("Em 2025 o MS pagou R$ 215 bilhões [rcpt_0000000f].", "verified"),
        ("No ano civil de 2025 o MS pagou R$ 215 bilhões [rcpt_0000000f].", "verified"),
        ("In FY2025 the MS paid R$ 215 bilhões [rcpt_0000000f].", "unverified"),  # calendar value, not FY
        ("Em 2024 o MS pagou R$ 215 bilhões [rcpt_0000000f].", "unverified"),
    ],
)
def test_period_against_calendar_year_value(text, status):
    [claim] = verify_answer(text, [MS_PAGO])["claims"]
    assert claim["status"] == status


def test_period_nearest_to_each_number():
    fy24 = rcpt("rcpt_00000021", (27170027696.15, "USD", "FY2024", "obligated"))
    ok = "NASA obligated $28.8B in FY2025 [rcpt_0000000a] and $27.2B in FY2024 [rcpt_00000021]."
    assert [c["status"] for c in verify_answer(ok, [NASA_BOTH, fy24])["claims"]] == ["verified", "verified"]
    swapped = "NASA obligated $28.8B in FY2024 [rcpt_0000000a] and $27.2B in FY2025 [rcpt_00000021]."
    assert reasons(verify_answer(swapped, [NASA_BOTH, fy24])) == [
        ("$28.8B", "unverified", "period_mismatch"),
        ("$27.2B", "unverified", "period_mismatch"),
    ]


def test_period_does_not_leak_across_sentences():
    text = "In 2024 nothing was reported. NASA obligated $28.8B [rcpt_0000000a]."
    assert verify_answer(text, [NASA_BOTH])["claims"][0]["status"] == "verified"


def test_percent_change_accepts_either_period_of_the_range():
    # PCT has period "FY2024-FY2025".
    ok = verify_answer("Obligations rose 3.2% from FY2024 to FY2025 [rcpt_2c8e5f10].", [PCT])
    assert reasons(ok) == [("3.2%", "verified", None)]
    bad = verify_answer("Obligations rose 3.2% from FY2022 to FY2023 [rcpt_2c8e5f10].", [PCT])
    assert reasons(bad) == [("3.2%", "unverified", "period_mismatch")]


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("Em 14/03/2025 o dólar valia R$ 5,74 [rcpt_00000022].", "verified"),
        ("On 2025-03-14 the dollar was R$ 5.74 [rcpt_00000022].", "verified"),
        ("Em 15/03/2025 o dólar valia R$ 5,74 [rcpt_00000022].", "unverified"),
        ("Em 2025 o dólar chegou a R$ 5,74 [rcpt_00000022].", "verified"),  # the day is in 2025
        ("In FY2025 the dollar hit R$ 5.74 [rcpt_00000022].", "verified"),  # 2025-03-14 is in FY2025
        ("In FY2024 the dollar hit R$ 5.74 [rcpt_00000022].", "unverified"),
    ],
)
def test_period_against_a_day(text, status):
    r = rcpt("rcpt_00000022", (5.7419, "BRL", "2025-03-14", None))
    assert verify_answer(text, [r])["claims"][0]["status"] == status


def test_unknown_value_period_format_is_not_checked():
    r = rcpt("rcpt_00000023", (5e9, "USD", "Q1 2025", "obligated"))
    assert verify_answer("NASA obligated $5B in 2019 [rcpt_00000023].", [r])["claims"][0]["status"] == "verified"


# ---- reason priority -------------------------------------------------------


def test_metric_mismatch_wins_over_period_mismatch():
    [claim] = verify_answer("NASA outlaid $28.8B in FY2024 [rcpt_0000000a].", [NASA_BOTH])["claims"]
    assert claim["reason"] == "metric_mismatch"


def test_no_receipt_and_value_mismatch():
    # Nothing cited at all.
    [claim] = verify_answer("NASA obligated $28.8B in FY2025.", [NASA_BOTH])["claims"]
    assert (claim["reason"], claim["receipt_id"]) == ("no_receipt", None)
    # A cited receipt, but no value in that unit.
    [claim] = verify_answer("NASA: R$ 28,8 bilhões [rcpt_0000000a].", [NASA_BOTH])["claims"]
    assert (claim["reason"], claim["receipt_id"]) == ("no_receipt", None)
    # Values in that unit, but none with this number.
    [claim] = verify_answer("NASA obligated $31B [rcpt_0000000a].", [NASA_BOTH])["claims"]
    assert (claim["reason"], claim["receipt_id"]) == ("value_mismatch", None)


def test_reasons_are_the_documented_ones():
    text = (
        "NASA obligated $28.8B [rcpt_0000000a]. NASA outlaid $28.8B [rcpt_0000000a]. "
        "NASA obligated $28.8B in FY2020 [rcpt_0000000a]. NASA obligated $1B [rcpt_0000000a]. "
        "NASA obligated R$ 3 bilhões [rcpt_0000000a]."
    )
    got = {c["reason"] for c in verify_answer(text, [NASA_BOTH])["claims"]}
    assert got == {None, "metric_mismatch", "period_mismatch", "value_mismatch", "no_receipt"}
