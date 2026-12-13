"""compare_claims: compare two statements about the same spending against official receipts.

Reuses number, metric and period extraction from server/tools/verify.py so both
tools judge claims by the same rules (contracts/tools.md). Produces one derived
receipt (source="spendproof") recording the reference value and the measured
distance of each comparable claim.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from server.adapters.base import AdapterError, BadParams, NotFound
from server.receipts.model import METRICS, RECEIPT_ID_PATTERN, Receipt, Value, make_derived_receipt
from server.receipts.store import ReceiptNotFound, get_store
from server.tools import verify

_ALL_METRICS = frozenset(m for ms in METRICS.values() for m in ms)
_UNIT_METRICS: dict[str, frozenset[str]] = {
    "USD": frozenset(METRICS["US"]),
    "BRL": frozenset(METRICS["BR"]),
}

_COMPARE_CODE = (
    "diff = round(claim - official, 2); "
    "abs_diff = round(abs(diff), 2); "
    "error_pct = round(abs_diff / abs(official) * 100, 2) if official != 0 else (0.0 if diff == 0 else None)"
)


@dataclass
class _ParsedClaim:
    claim: verify._Claim | None
    said_metric: frozenset[str] | None
    said_periods: list[verify._Period]


def _extract_candidates(text: str) -> list[_ParsedClaim]:
    scrubbed = verify._TAG_RE.sub(lambda m: " " * len(m.group(0)), text)
    extracted = verify._extract(text)
    if not extracted:
        return []
    taken = [(c.start, c.end) for c in extracted]
    metric_terms = verify._metric_terms(scrubbed, taken)
    period_terms = verify._period_terms(scrubbed, taken)
    sentences = verify._sentence_starts(scrubbed)

    parsed: list[_ParsedClaim] = []
    for claim in extracted:
        near_metric = verify._nearest(claim, metric_terms, extracted, scrubbed, sentences, prefer_after=False)
        said_metric: frozenset[str] | None = near_metric[0].payload if near_metric else None  # type: ignore[assignment]
        near_period = verify._nearest(claim, period_terms, extracted, scrubbed, sentences, prefer_after=True)
        said_periods: list[verify._Period] = [t.payload for t in near_period]  # type: ignore[misc]
        if claim.unit != "percent":
            said_periods = said_periods[:1]
        parsed.append(_ParsedClaim(claim=claim, said_metric=said_metric, said_periods=said_periods))
    return parsed


def _pick_parsed(candidates: list[_ParsedClaim], available_units: set[str]) -> _ParsedClaim:
    if not candidates:
        return _ParsedClaim(claim=None, said_metric=None, said_periods=[])
    for item in candidates:
        if item.claim is not None and item.claim.unit in available_units:
            return item
    return candidates[0]


def _period_matches_target(target_period: str, value_period: str) -> bool:
    if value_period.strip().lower() == target_period.strip().lower():
        return True
    target_parsed = verify._value_periods(target_period)
    value_parsed = verify._value_periods(value_period)
    if not target_parsed or not value_parsed:
        return False
    return any(verify._period_compatible(t, v) for t in target_parsed for v in value_parsed)


def _metric_label(said_metric: frozenset[str] | None, unit: str | None) -> str | None:
    if not said_metric:
        return None
    if len(said_metric) == 1:
        return next(iter(said_metric))
    if unit in _UNIT_METRICS:
        narrowed = said_metric & _UNIT_METRICS[unit]
        if len(narrowed) == 1:
            return next(iter(narrowed))
    return None


def _value_ref(receipt_id: str, value: Value) -> dict[str, Any]:
    return {
        "receipt_id": receipt_id,
        "label": value.label,
        "amount": value.amount,
        "unit": value.unit,
        "metric": value.metric,
        "period": value.period,
    }


def _select_reference(
    all_values: list[tuple[str, Value]],
    parsed_a: _ParsedClaim,
    parsed_b: _ParsedClaim,
    target_metric: str | None,
    target_period: str | None,
) -> tuple[str, Value]:
    candidates = list(all_values)

    if target_metric is not None:
        candidates = [(rid, v) for rid, v in candidates if v.metric == target_metric]
        if not candidates:
            raise NotFound(f"no receipt value with metric {target_metric!r} in the provided receipts")

    if target_period is not None:
        candidates = [(rid, v) for rid, v in candidates if _period_matches_target(target_period, v.period)]
        if not candidates:
            raise NotFound(f"no receipt value with period {target_period!r} in the provided receipts")

    # Prefer a reference in a unit shared by the claims (e.g., BRL when a converted receipt is included).
    claim_units = [p.claim.unit for p in (parsed_a, parsed_b) if p.claim is not None]
    candidate_units = {v.unit for _, v in candidates}
    matching_units = [u for u in claim_units if u in candidate_units]
    if matching_units:
        preferred_unit = matching_units[0]
        if len(matching_units) == 2 and matching_units[0] == matching_units[1]:
            preferred_unit = matching_units[0]
        candidates = [(rid, v) for rid, v in candidates if v.unit == preferred_unit]

    return candidates[0]


def _find_other_match(
    claim: verify._Claim,
    said_metric: frozenset[str] | None,
    said_periods: list[verify._Period],
    ref_value: Value,
    same_unit: list[tuple[str, Value]],
) -> tuple[str, tuple[str, Value]] | None:
    """If the claim's number matches a different metric or period in the receipts, explain which one."""
    matching = [(rid, v) for rid, v in same_unit if verify._matches(claim, v.amount)]

    # 1. Different metric in the same period as the official reference.
    other_metric_same_period = [
        (rid, v)
        for rid, v in matching
        if v.period == ref_value.period and v.metric is not None and v.metric != ref_value.metric
    ]
    if other_metric_same_period:
        consistent = [(rid, v) for rid, v in other_metric_same_period if verify._metric_ok(said_metric, v.metric)]
        return "metric_mismatch", (consistent[0] if consistent else other_metric_same_period[0])

    # 2. Different period with the same metric as the official reference.
    other_period_same_metric = [
        (rid, v)
        for rid, v in matching
        if v.period != ref_value.period
        and (ref_value.metric is None or v.metric == ref_value.metric)
    ]
    if other_period_same_metric:
        consistent = [(rid, v) for rid, v in other_period_same_metric if verify._period_ok(said_periods, v.period)]
        return "period_mismatch", (consistent[0] if consistent else other_period_same_metric[0])

    # 3. Both metric and period differ -> verify_answer prioritizes metric_mismatch.
    other_any = [
        (rid, v)
        for rid, v in matching
        if v.metric is not None and v.metric != ref_value.metric
    ]
    if other_any:
        return "metric_mismatch", other_any[0]

    return None


def _evaluate_claim(
    speaker: str,
    text: str,
    parsed: _ParsedClaim,
    ref_value: Value,
    same_unit: list[tuple[str, Value]],
) -> dict[str, Any]:
    stated_period = parsed.said_periods[0].label() if parsed.said_periods else None

    if parsed.claim is None or parsed.claim.unit != ref_value.unit:
        claim_unit = parsed.claim.unit if parsed.claim is not None else None
        return {
            "speaker": speaker,
            "text": text,
            "status": "no_comparable_value",
            "text_span": parsed.claim.text_span if parsed.claim is not None else None,
            "amount": float(parsed.claim.value) if parsed.claim is not None else None,
            "unit": claim_unit,
            "metric": _metric_label(parsed.said_metric, claim_unit),
            "period": stated_period,
            "diff": None,
            "abs_diff": None,
            "error_pct": None,
            "matches_official": False,
            "reason": "no_comparable_value",
            "matched_other": None,
        }

    claim = parsed.claim
    claim_amount = float(claim.value)
    diff = round(claim_amount - ref_value.amount, 2)
    abs_diff = round(abs(claim_amount - ref_value.amount), 2)
    if ref_value.amount != 0:
        error_pct: float | None = round(abs(claim_amount - ref_value.amount) / abs(ref_value.amount) * 100, 2)
    else:
        error_pct = 0.0 if claim_amount == 0 else None

    num_ok = verify._matches(claim, ref_value.amount)
    metric_ok = verify._metric_ok(parsed.said_metric, ref_value.metric)
    period_ok = verify._period_ok(parsed.said_periods, ref_value.period)

    matched_other: dict[str, Any] | None = None
    if num_ok and metric_ok and period_ok:
        matches_official = True
        reason: str | None = None
    elif num_ok:
        matches_official = False
        reason = "metric_mismatch" if not metric_ok else "period_mismatch"
    else:
        matches_official = False
        other = _find_other_match(claim, parsed.said_metric, parsed.said_periods, ref_value, same_unit)
        if other is not None:
            reason, (other_rid, other_val) = other
            matched_other = _value_ref(other_rid, other_val)
        elif not metric_ok:
            reason = "metric_mismatch"
        elif not period_ok:
            reason = "period_mismatch"
        else:
            reason = "value_mismatch"

    return {
        "speaker": speaker,
        "text": text,
        "status": "comparable",
        "text_span": claim.text_span,
        "amount": claim_amount,
        "unit": claim.unit,
        "metric": _metric_label(parsed.said_metric, claim.unit),
        "period": stated_period,
        "diff": diff,
        "abs_diff": abs_diff,
        "error_pct": error_pct,
        "matches_official": matches_official,
        "reason": reason,
        "matched_other": matched_other,
    }


def _closer(eval_a: dict[str, Any], eval_b: dict[str, Any]) -> str | None:
    a_ok = eval_a["status"] == "comparable"
    b_ok = eval_b["status"] == "comparable"
    if not a_ok and not b_ok:
        return None
    if a_ok and not b_ok:
        return "claim_a"
    if b_ok and not a_ok:
        return "claim_b"
    if eval_a["abs_diff"] < eval_b["abs_diff"]:
        return "claim_a"
    if eval_b["abs_diff"] < eval_a["abs_diff"]:
        return "claim_b"
    return "tie"


def _describe_claim_cause(ev: dict[str, Any], ref: dict[str, Any]) -> str:
    speaker = ev["speaker"]
    if ev["status"] == "no_comparable_value":
        if ev["amount"] is None:
            return f"{speaker} stated no numeric value."
        return f"{speaker} stated a value in {ev['unit']}, which does not match the official unit ({ref['unit']})."

    pct = f"{ev['error_pct']}%" if ev["error_pct"] is not None else "n/a"
    if ev["matches_official"]:
        return f"{speaker} matches the official {ref['metric'] or 'value'} for {ref['period']} ({pct} diff)."

    other = ev["matched_other"]
    if ev["reason"] == "metric_mismatch":
        if other is not None:
            return (
                f"{speaker} is {pct} off because the figure matches {other['metric']} "
                f"({other['period']}) rather than {ref['metric']}."
            )
        return f"{speaker} is {pct} off and cited a different metric ({ev['metric']}) than {ref['metric']}."
    if ev["reason"] == "period_mismatch":
        if other is not None:
            return (
                f"{speaker} is {pct} off because the figure matches {other['period']} "
                f"rather than {ref['period']}."
            )
        return f"{speaker} is {pct} off and cited a different period ({ev['period']}) than {ref['period']}."
    return f"{speaker} is {pct} off the official figure (value_mismatch)."


def _build_explanation(closer: str | None, eval_a: dict[str, Any], eval_b: dict[str, Any], ref: dict[str, Any]) -> str:
    if closer == "claim_a":
        lead = f"{eval_a['speaker']} (claim_a) is closer to the official {ref['period']} {ref['metric'] or 'figure'}."
    elif closer == "claim_b":
        lead = f"{eval_b['speaker']} (claim_b) is closer to the official {ref['period']} {ref['metric'] or 'figure'}."
    elif closer == "tie":
        lead = f"{eval_a['speaker']} and {eval_b['speaker']} are equally close to the official {ref['period']} {ref['metric'] or 'figure'}."
    else:
        lead = f"Neither claim contains a value comparable to the official {ref['period']} {ref['unit']} figure."
    return f"{lead} {_describe_claim_cause(eval_a, ref)} {_describe_claim_cause(eval_b, ref)}"


def _validate_inputs(
    claim_a: str,
    claim_b: str,
    receipt_ids: list[str],
    target_metric: str | None,
    target_period: str | None,
) -> tuple[str, str, list[str], str | None, str | None]:
    if not isinstance(claim_a, str) or not claim_a.strip():
        raise BadParams("claim_a must be a non-empty string")
    if not isinstance(claim_b, str) or not claim_b.strip():
        raise BadParams("claim_b must be a non-empty string")
    if not isinstance(receipt_ids, list) or not receipt_ids:
        raise BadParams("receipt_ids must be a non-empty list of receipt ids")

    unique_ids: list[str] = []
    for rid in receipt_ids:
        if not isinstance(rid, str) or not re.fullmatch(RECEIPT_ID_PATTERN, rid):
            raise BadParams(f"invalid receipt id: {rid!r} (expected rcpt_ + 8 hex chars)")
        if rid not in unique_ids:
            unique_ids.append(rid)

    metric: str | None = None
    if target_metric is not None:
        if not isinstance(target_metric, str) or target_metric.strip().lower() not in _ALL_METRICS:
            raise BadParams(
                f"unknown target_metric {target_metric!r}; use one of: {', '.join(sorted(_ALL_METRICS))}"
            )
        metric = target_metric.strip().lower()

    period: str | None = None
    if target_period is not None:
        if not isinstance(target_period, str):
            raise BadParams(f"target_period must be a string, got {target_period!r}")
        period = target_period.strip() or None

    return claim_a.strip(), claim_b.strip(), unique_ids, metric, period


def _compare(
    claim_a: str,
    claim_b: str,
    receipt_ids: list[str],
    speaker_a: str,
    speaker_b: str,
    target_metric: str | None,
    target_period: str | None,
) -> tuple[dict[str, Any], Receipt]:
    ca, cb, unique_ids, metric, period = _validate_inputs(
        claim_a, claim_b, receipt_ids, target_metric, target_period
    )
    sa = (speaker_a or "").strip() or "Claim A"
    sb = (speaker_b or "").strip() or "Claim B"

    store = get_store()
    receipts: list[Receipt] = []
    for rid in unique_ids:
        try:
            receipts.append(store.get(rid))
        except ReceiptNotFound as exc:
            raise NotFound(str(exc)) from exc

    all_values = [(r.id, v) for r in receipts for v in r.values]
    if not all_values:
        raise NotFound("provided receipts contain no values")

    available_units = {v.unit for _, v in all_values}
    parsed_a = _pick_parsed(_extract_candidates(ca), available_units)
    parsed_b = _pick_parsed(_extract_candidates(cb), available_units)

    ref_rid, ref_value = _select_reference(all_values, parsed_a, parsed_b, metric, period)
    same_unit = [(rid, v) for rid, v in all_values if v.unit == ref_value.unit]

    eval_a = _evaluate_claim(sa, ca, parsed_a, ref_value, same_unit)
    eval_b = _evaluate_claim(sb, cb, parsed_b, ref_value, same_unit)
    closer = _closer(eval_a, eval_b)
    ref_dict = _value_ref(ref_rid, ref_value)
    explanation = _build_explanation(closer, eval_a, eval_b, ref_dict)

    result = {
        "closer_to_official": closer,
        "reference": ref_dict,
        "claim_a": eval_a,
        "claim_b": eval_b,
        "explanation": explanation,
    }

    values = [
        Value(
            label=f"official reference ({ref_value.label})",
            amount=ref_value.amount,
            unit=ref_value.unit,
            period=ref_value.period,
            metric=ref_value.metric,
        )
    ]
    for key, ev in (("claim_a", eval_a), ("claim_b", eval_b)):
        if ev["status"] == "comparable":
            tag = ev["speaker"] if ev["speaker"] not in ("Claim A", "Claim B") else key
            values.append(
                Value(
                    label=f"{tag} absolute difference",
                    amount=ev["abs_diff"],
                    unit=ref_value.unit,
                    period=ref_value.period,
                )
            )
            if ev["error_pct"] is not None:
                values.append(
                    Value(
                        label=f"{tag} error percent",
                        amount=ev["error_pct"],
                        unit="percent",
                        period=ref_value.period,
                    )
                )

    derived = make_derived_receipt(
        source="spendproof",
        endpoint="compare_claims",
        params={
            "speaker_a": sa,
            "claim_a": ca,
            "speaker_b": sb,
            "claim_b": cb,
            "receipt_ids": unique_ids,
            "target_metric": metric,
            "target_period": period,
        },
        inputs=unique_ids,
        code=_COMPARE_CODE,
        result=result,
        stdout="",
        values=values,
    )
    return result, derived


def compare_claims(
    claim_a: str,
    claim_b: str,
    receipt_ids: list[str],
    speaker_a: str = "Claim A",
    speaker_b: str = "Claim B",
    target_metric: str | None = None,
    target_period: str | None = None,
) -> dict[str, Any]:
    """Compare two claims about the same public spending against official receipts.

    Extracts the number, unit, metric and period from each claim using the same
    rules as verify_answer, measures each claim's distance from the official
    reference value in `receipt_ids`, reports `closer_to_official` ("claim_a",
    "claim_b", "tie", or None if neither is comparable), and diagnoses why a
    claim diverges (`metric_mismatch`, `period_mismatch`, `value_mismatch`, or
    `no_comparable_value`). Produces one derived receipt recording the reference
    value and computed differences.

    Args:
        claim_a: First claim text (e.g. "NASA obligated $25.4B in FY2025").
        claim_b: Second claim text (e.g. "NASA paid $23.1B in FY2025").
        receipt_ids: Non-empty list of official receipt ids to compare against.
        speaker_a: Optional label for the first claim (default "Claim A").
        speaker_b: Optional label for the second claim (default "Claim B").
        target_metric: Optional metric to select as official reference (e.g. "obligated", "outlay", "pago", "empenhado").
        target_period: Optional period to select as official reference (e.g. "FY2025", "2025").

    Returns {"result": {"closer_to_official", "reference", "claim_a", "claim_b", "explanation"},
    "receipt_ids": [<derived receipt id>]}. On failure returns {"error": {"code", "message"}}.
    """
    try:
        result, derived = _compare(
            claim_a=claim_a,
            claim_b=claim_b,
            receipt_ids=receipt_ids,
            speaker_a=speaker_a,
            speaker_b=speaker_b,
            target_metric=target_metric,
            target_period=target_period,
        )
    except AdapterError as exc:
        return {"error": {"code": exc.code, "message": str(exc)}}
    get_store().save(derived)
    return {"result": result, "receipt_ids": [derived.id]}


def register(mcp: Any) -> None:
    mcp.tool()(compare_claims)
