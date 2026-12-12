"""verify_answer: check every number in an agent answer against receipts.

Pure functions over receipts as dicts (format of contracts/receipt.schema.json).
Registration as an MCP tool happens elsewhere.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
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


def verify_answer(text: str, receipts: list[dict], receipt_ids: list[str] | None = None) -> dict:
    """Check every number in `text` against the cited receipts.

    Only receipts in `receipt_ids` are used; when it is None, the `[rcpt_xxxxxxxx]`
    tags in `text` are used. A value only matches a receipt value with the same unit,
    so a currency conversion is verified only through a `derived` conversion receipt.
    """
    cited = set(extract_receipt_tags(text) if receipt_ids is None else receipt_ids)
    usable = [r for r in receipts if r.get("id") in cited]

    claims = []
    for claim in _extract(text):
        receipt_id = next(
            (
                r["id"]
                for r in usable
                for v in r.get("values", [])
                if v.get("unit") == claim.unit and _matches(claim, v["amount"])
            ),
            None,
        )
        claims.append({
            "text_span": claim.text_span,
            "amount": float(claim.value),
            "unit": claim.unit,
            "status": "verified" if receipt_id else "unverified",
            "receipt_id": receipt_id,
        })

    return {"claims": claims, "all_verified": all(c["status"] == "verified" for c in claims)}
