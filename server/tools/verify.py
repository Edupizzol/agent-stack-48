"""verify_answer: check every number in an agent answer against receipts.

Pure functions over receipts as dicts (format of contracts/receipt.schema.json).
Registration as an MCP tool happens elsewhere.

A number is verified only by a cited receipt value with the same unit, amount,
metric and period. The metric and period of a number are read from the words
nearest to it in its sentence (contracts/tools.md, verify_answer).
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

RELATIVE_TOLERANCE = Decimal("0.005")

_TAG_RE = re.compile(r"\[(rcpt_[0-9a-f]{8})\]")

_NUM = r"(?P<num>\d{1,3}(?:[.,]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"

# Longest alternatives first so "milhões" is not read as "mil".
_SCALE_WORDS = {
    "trillion": 12, "billion": 9, "million": 6, "thousand": 3,
    "trilhões": 12, "trilhoes": 12, "trilhão": 12, "trilhao": 12,
    "bilhões": 9, "bilhoes": 9, "bilhão": 9, "bilhao": 9,
    "milhões": 6, "milhoes": 6, "milhão": 6, "milhao": 6,
    "mil": 3, "bn": 9, "tri": 12, "bi": 9, "mi": 6,
    "t": 12, "b": 9, "m": 6, "k": 3,
}
_PT_SCALES = {
    "trilhões", "trilhoes", "trilhão", "trilhao", "bilhões", "bilhoes", "bilhão",
    "bilhao", "milhões", "milhoes", "milhão", "milhao", "mil", "tri", "bi", "mi",
}
_SCALE = r"(?P<scale>(?i:" + "|".join(sorted(_SCALE_WORDS, key=len, reverse=True)) + r"))\b"

_PREFIX = {"us$": "USD", "$": "USD", "usd": "USD", "r$": "BRL", "brl": "BRL"}
_SUFFIX = {
    "usd": "USD", "dollars": "USD", "dólares": "USD", "dolares": "USD",
    "brl": "BRL", "reais": "BRL",
}
_SUFFIX_RE = r"(?P<suffix>(?i:USD|BRL|dollars|dólares|dolares|(?:de\s+)?reais))\b"

_MONEY_PREFIX_RE = re.compile(
    r"(?P<prefix>US\$|R\$|\$|\bUSD\b|\bBRL\b)\s?" + _NUM
    + r"(?:\s?" + _SCALE + r")?(?:\s" + _SUFFIX_RE + r")?"
)
_MONEY_SUFFIX_RE = re.compile(
    r"(?<![\w.,$])" + _NUM + r"(?:\s?" + _SCALE + r")?\s" + _SUFFIX_RE
)
_PERCENT_RE = re.compile(
    r"(?<![\w.,])(?P<sign>[-−])?" + _NUM + r"\s?(?:%|(?i:percent|por\s+cento)\b)"
)


@dataclass
class _Claim:
    start: int
    end: int
    text_span: str
    value: Decimal
    unit: str
    sig_figs: int
    signed: bool  # True when the text wrote an explicit minus sign


def extract_receipt_tags(text: str) -> list[str]:
    """Receipt ids cited as `[rcpt_xxxxxxxx]`, unique, in order of appearance."""
    return list(dict.fromkeys(_TAG_RE.findall(text)))


def _normalize_number(raw: str, portuguese: bool) -> str:
    """Turn `1,234.5` / `1.234,5` / `3,4` into a plain `1234.5` style string."""
    commas, dots = raw.count(","), raw.count(".")
    if commas and dots:
        decimal_sep = "," if raw.rfind(",") > raw.rfind(".") else "."
    elif commas:
        tail = len(raw) - raw.rfind(",") - 1
        if commas > 1:
            decimal_sep = None
        elif portuguese:
            decimal_sep = ","
        else:
            decimal_sep = None if tail == 3 else ","
    elif dots:
        tail = len(raw) - raw.rfind(".") - 1
        if dots > 1:
            decimal_sep = None
        elif portuguese:
            decimal_sep = None if tail == 3 else "."
        else:
            decimal_sep = "."
    else:
        decimal_sep = None

    if decimal_sep is None:
        return raw.replace(",", "").replace(".", "")
    thousands_sep = "." if decimal_sep == "," else ","
    return raw.replace(thousands_sep, "").replace(decimal_sep, ".")


def _significant_figures(number: str) -> int:
    """Every digit of the mantissa as written, trailing zeros included ("$30 billion" = 2)."""
    digits = number.replace(".", "").lstrip("0")
    return max(len(digits), 1)


def _build_claim(match: re.Match, text: str, unit: str, portuguese: bool, signed: bool = False) -> _Claim:
    number = _normalize_number(match.group("num"), portuguese)
    scale = match.group("scale") if "scale" in match.re.groupindex else None
    exponent = _SCALE_WORDS[scale.lower()] if scale else 0
    value = Decimal(number).scaleb(exponent)
    if signed:
        value = -value
    return _Claim(
        start=match.start(),
        end=match.end(),
        text_span=text[match.start():match.end()],
        value=value,
        unit=unit,
        sig_figs=_significant_figures(number),
        signed=signed,
    )


def _is_portuguese(currency: str, match: re.Match) -> bool:
    scale = match.group("scale")
    return currency == "BRL" or (scale is not None and scale.lower() in _PT_SCALES)


def _extract(text: str) -> list[_Claim]:
    # Blank out receipt tags (keeping offsets) so their digits are never read as numbers.
    scrubbed = _TAG_RE.sub(lambda m: " " * len(m.group(0)), text)
    found: list[_Claim] = []

    for m in _MONEY_PREFIX_RE.finditer(scrubbed):
        currency = _PREFIX[m.group("prefix").lower()]
        found.append(_build_claim(m, text, currency, _is_portuguese(currency, m)))
    for m in _MONEY_SUFFIX_RE.finditer(scrubbed):
        suffix = m.group("suffix").lower().split()[-1]
        currency = _SUFFIX[suffix]
        found.append(_build_claim(m, text, currency, _is_portuguese(currency, m)))
    for m in _PERCENT_RE.finditer(scrubbed):
        portuguese = re.search(r"(?i)por\s+cento", m.group(0)) is not None
        found.append(_build_claim(m, text, "percent", portuguese, signed=m.group("sign") is not None))

    # Keep non-overlapping matches, earliest first, longest on ties.
    found.sort(key=lambda c: (c.start, -(c.end - c.start)))
    claims: list[_Claim] = []
    for claim in found:
        if claims and claim.start < claims[-1].end:
            continue
        claims.append(claim)
    return claims


def extract_claims(text: str) -> list[dict]:
    """Monetary and percent values in `text`: `{text_span, amount, unit, sig_figs}`."""
    return [
        {"text_span": c.text_span, "amount": float(c.value), "unit": c.unit, "sig_figs": c.sig_figs}
        for c in _extract(text)
    ]


def _round_sig(value: Decimal, sig_figs: int) -> Decimal:
    if value == 0:
        return value
    quantum = Decimal(1).scaleb(value.adjusted() - sig_figs + 1)
    return value.quantize(quantum, rounding=ROUND_HALF_UP)


def _matches(claim: _Claim, amount: float) -> bool:
    target = Decimal(repr(float(amount)))
    if not claim.signed:
        target = abs(target)
    if _round_sig(target, claim.sig_figs) == claim.value:
        return True
    if target == 0:
        return claim.value == 0
    return abs(claim.value - target) / abs(target) <= RELATIVE_TOLERANCE


# ---------------------------------------------------------------------------
# Metric and period stated in the text
# ---------------------------------------------------------------------------

# Words that state a metric -> the metrics they can mean.
_METRIC_TERMS: list[tuple[re.Pattern, frozenset[str]]] = [
    (re.compile(r"(?i)\bobligat(?:ed|ion|ions|ing|es|e)\b"), frozenset({"obligated"})),
    (re.compile(r"(?i)\boutla(?:y|ys|yed|id)\b"), frozenset({"outlay"})),
    (re.compile(r"(?i)\bpaid\b"), frozenset({"outlay", "pago"})),
    (re.compile(r"(?i)\bcommit(?:ted|ments?)\b"), frozenset({"obligated", "empenhado"})),
    (re.compile(r"(?i)\bcomprometid[oa]s?\b"), frozenset({"obligated", "empenhado"})),
    (re.compile(r"(?i)\bempenh(?:os?|ad[oa]s?|ou|aram|ar)\b"), frozenset({"empenhado"})),
    (re.compile(r"(?i)\bliquid(?:ad[oa]s?|ou|aram|a[çc][ãa]o|a[çc][õo]es)\b"), frozenset({"liquidado"})),
    # Not "pagar": "restos a pagar" means not paid yet.
    (re.compile(r"(?i)\bpag(?:[oa]s?|ou|aram|amentos?)\b"), frozenset({"pago"})),
]

# Period mentions, most specific first. Kinds: fy (US fiscal year), cy (calendar
# year), year (either), date (one day). "Ano fiscal" is the calendar year in
# Brazil, so it is read as a bare year.
_PERIOD_TERMS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?i)\bFY\s?(?P<y>\d{4}|\d{2})\b"), "fy"),
    (re.compile(r"(?i)\bfiscal(?:\s+year)?\s+(?P<y>\d{4})\b"), "fy"),
    (re.compile(r"(?i)\bcalendar\s+year\s+(?P<y>\d{4})\b"), "cy"),
    (re.compile(r"(?i)\bano[\s-]+(?:civil|calend[aá]rio)\s+(?:de\s+)?(?P<y>\d{4})\b"), "cy"),
    (re.compile(r"\b(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})\b"), "date"),
    (re.compile(r"\b(?P<d>\d{2})/(?P<m>\d{2})/(?P<y>\d{4})\b"), "date"),
    (re.compile(r"\b(?P<y>(?:19|20)\d{2})\b"), "year"),
]

_SENTENCE_END_RE = re.compile(r"[.!?;](?=\s|$)|\n")
_WORD_RE = re.compile(r"\w+")
_VALUE_FY_RE = re.compile(r"^FY(\d{4})$")
_VALUE_YEAR_RE = re.compile(r"^(\d{4})$")
_VALUE_RANGE_RE = re.compile(r"^(FY\d{4}|\d{4})\s*(?:-|–|→|to)\s*(FY\d{4}|\d{4})$")

# A word separated from the number by another number is a worse candidate than any
# word in the number's own stretch of text.
_CROSS_PENALTY = 1000


@dataclass(frozen=True)
class _Period:
    kind: str  # "fy" | "cy" | "year" | "date"
    year: int
    day: date | None = None

    def label(self) -> str:
        if self.kind == "fy":
            return f"FY{self.year}"
        if self.kind == "date" and self.day is not None:
            return self.day.isoformat()
        return str(self.year)


@dataclass
class _Term:
    start: int
    end: int
    payload: object  # frozenset of metrics, or a _Period


def _metric_terms(text: str, taken: list[tuple[int, int]]) -> list[_Term]:
    terms = []
    for pattern, metrics in _METRIC_TERMS:
        for m in pattern.finditer(text):
            if not _overlaps(m.start(), m.end(), taken):
                terms.append(_Term(m.start(), m.end(), metrics))
    return terms


def _period_terms(text: str, taken: list[tuple[int, int]]) -> list[_Term]:
    spans = list(taken)
    terms = []
    for pattern, kind in _PERIOD_TERMS:
        for m in pattern.finditer(text):
            if _overlaps(m.start(), m.end(), spans):
                continue
            period = _period_from_match(m, kind)
            if period is None:
                continue
            spans.append((m.start(), m.end()))
            terms.append(_Term(m.start(), m.end(), period))
    return terms


def _period_from_match(m: re.Match, kind: str) -> _Period | None:
    year = int(m.group("y"))
    if year < 100:
        year += 2000
    if kind != "date":
        return _Period(kind, year)
    try:
        day = date(year, int(m.group("m")), int(m.group("d")))
    except ValueError:
        return None
    return _Period("date", year, day)


def _overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(start < e and s < end for s, e in spans)


def _sentence_starts(text: str) -> list[int]:
    return [0] + [m.end() for m in _SENTENCE_END_RE.finditer(text)]


def _nearest(claim: _Claim, terms: list[_Term], claims: list[_Claim], text: str,
             sentences: list[int], prefer_after: bool) -> list[_Term]:
    """Terms in the claim's sentence, nearest first (in words, then the preferred side)."""
    sentence = bisect_right(sentences, claim.start)
    ranked = []
    for t in terms:
        if bisect_right(sentences, t.start) != sentence:
            continue
        after = t.start >= claim.end
        lo, hi = (claim.end, t.start) if after else (t.end, claim.start)
        crosses = any(lo <= c.start and c.end <= hi for c in claims if c is not claim)
        gap = len(_WORD_RE.findall(text[lo:hi])) + (_CROSS_PENALTY if crosses else 0)
        ranked.append((gap, 0 if after == prefer_after else 1, t))
    ranked.sort(key=lambda x: (x[0], x[1]))
    return [t for _, _, t in ranked]


def _value_periods(period: str | None) -> list[_Period] | None:
    """Parse a receipt value period; None when its format is unknown (not checked)."""
    p = (period or "").strip()
    if m := _VALUE_FY_RE.match(p):
        return [_Period("fy", int(m.group(1)))]
    if m := _VALUE_YEAR_RE.match(p):
        return [_Period("cy", int(m.group(1)))]
    try:
        day = date.fromisoformat(p)
    except ValueError:
        pass
    else:
        return [_Period("date", day.year, day)]
    if m := _VALUE_RANGE_RE.match(p):
        return [q for part in m.groups() for q in (_value_periods(part) or [])]
    return None


def _in_fiscal_year(day: date, fy: int) -> bool:
    return date(fy - 1, 10, 1) <= day <= date(fy, 9, 30)


def _period_compatible(said: _Period, value: _Period) -> bool:
    if said.kind == "date":
        if value.kind == "date":
            return said.day == value.day
        if value.kind == "fy":
            return _in_fiscal_year(said.day, value.year)
        return said.year == value.year
    if value.kind == "date":
        if said.kind == "fy":
            return _in_fiscal_year(value.day, said.year)
        return said.year == value.year
    if said.kind == "year" or said.kind == value.kind:
        return said.year == value.year
    return False  # fiscal year vs calendar year


def _period_ok(said: list[_Period], value_period: str | None) -> bool:
    if not said:
        return True
    parsed = _value_periods(value_period)
    if parsed is None:
        return True
    return any(_period_compatible(s, v) for s in said for v in parsed)


def _metric_ok(said: frozenset[str] | None, value_metric: str | None) -> bool:
    return said is None or value_metric is None or value_metric in said


# ---------------------------------------------------------------------------
# verify_answer
# ---------------------------------------------------------------------------


def _judge(
    claim: _Claim,
    same_unit: list[tuple[str, dict]],
    said_metric: frozenset[str] | None,
    said_periods: list[_Period],
) -> tuple[str | None, dict | None, str | None]:
    """(receipt_id, matching value or None, reason) for one claim.

    Verified only by a value with the same number, metric and period. Otherwise
    the reason is, in this order: metric_mismatch, period_mismatch (the number is
    in a cited value of another metric / period, whose receipt is returned),
    value_mismatch (cited values in this unit, none with this number) or
    no_receipt (no cited value in this unit).
    """
    same_number = [
        (rid, v, _metric_ok(said_metric, v.get("metric")), _period_ok(said_periods, v.get("period")))
        for rid, v in same_unit
        if _matches(claim, v["amount"])
    ]
    for rid, v, metric_ok, period_ok in same_number:
        if metric_ok and period_ok:
            return rid, v, None
    for wanted, reason in (
        (lambda m, p: not m and p, "metric_mismatch"),
        (lambda m, p: m and not p, "period_mismatch"),
        (lambda m, p: True, "metric_mismatch"),  # both wrong
    ):
        for rid, _, metric_ok, period_ok in same_number:
            if wanted(metric_ok, period_ok):
                return rid, None, reason
    return None, None, ("value_mismatch" if same_unit else "no_receipt")


def verify_answer(text: str, receipts: list[dict], receipt_ids: list[str] | None = None) -> dict:
    """Check every number in `text` against the cited receipts.

    Only receipts in `receipt_ids` are used; when it is None, the `[rcpt_xxxxxxxx]`
    tags in `text` are used. A value only matches a receipt value with the same unit,
    so a currency conversion is verified only through a `derived` conversion receipt.
    It must also have the metric and the period the text states for the number;
    otherwise the claim is unverified with reason `metric_mismatch` or
    `period_mismatch` (contracts/tools.md, verify_answer).
    """
    cited = set(extract_receipt_tags(text) if receipt_ids is None else receipt_ids)
    usable = [r for r in receipts if r.get("id") in cited]

    scrubbed = _TAG_RE.sub(lambda m: " " * len(m.group(0)), text)
    extracted = _extract(text)
    taken = [(c.start, c.end) for c in extracted]
    metric_terms = _metric_terms(scrubbed, taken)
    period_terms = _period_terms(scrubbed, taken)
    sentences = _sentence_starts(scrubbed)

    claims = []
    for claim in extracted:
        near_metric = _nearest(claim, metric_terms, extracted, scrubbed, sentences, prefer_after=False)
        said_metric: frozenset[str] | None = near_metric[0].payload if near_metric else None  # type: ignore[assignment]
        near_period = _nearest(claim, period_terms, extracted, scrubbed, sentences, prefer_after=True)
        # A percent compares two periods, so any period of its sentence counts.
        said_periods: list[_Period] = [t.payload for t in near_period]  # type: ignore[misc]
        if claim.unit != "percent":
            said_periods = said_periods[:1]

        same_unit = [(r["id"], v) for r in usable for v in r.get("values", []) if v.get("unit") == claim.unit]
        receipt_id, value, reason = _judge(claim, same_unit, said_metric, said_periods)

        stated_metric = next(iter(said_metric)) if said_metric and len(said_metric) == 1 else None
        stated_period = said_periods[0].label() if said_periods else None
        if value is not None:  # verified: report what the receipt says
            metric = value.get("metric") or stated_metric
            period = value.get("period") or stated_period
        else:
            metric, period = stated_metric, stated_period

        claims.append({
            "text_span": claim.text_span,
            "amount": float(claim.value),
            "unit": claim.unit,
            "metric": metric,
            "period": period,
            "status": "verified" if value is not None else "unverified",
            "receipt_id": receipt_id,
            "reason": reason,
        })

    return {"claims": claims, "all_verified": all(c["status"] == "verified" for c in claims)}
