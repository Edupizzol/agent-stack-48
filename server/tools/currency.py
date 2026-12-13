"""convert_currency tool: converts one receipt value between BRL and USD using PTAX."""
from __future__ import annotations

import re
from typing import Any, Literal

from server.adapters import ptax
from server.adapters.base import AdapterError
from server.receipts.model import Value, make_derived_receipt
from server.receipts.store import ReceiptNotFound, get_store

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CURRENCIES = ("USD", "BRL")


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def convert_currency(
    receipt_id: str,
    value_label: str,
    to_unit: Literal["USD", "BRL"],
    rate: Literal["ptax_period_average", "ptax_on_date"] = "ptax_period_average",
    date: str | None = None,
) -> dict[str, Any]:
    """Convert one value of an existing receipt between BRL and USD with the Banco Central PTAX
    selling rate. `rate="ptax_period_average"` uses the mean rate over the value's period
    (FY2025 = 2024-10-01..2025-09-30, 2025 = calendar year); `rate="ptax_on_date"` needs `date`
    (YYYY-MM-DD). Returns the converted amount plus a derived receipt and the PTAX receipt."""
    if to_unit not in _CURRENCIES:
        return _error("bad_params", f"to_unit must be 'USD' or 'BRL', got {to_unit!r}")
    if rate not in ("ptax_period_average", "ptax_on_date"):
        return _error("bad_params", f"rate must be 'ptax_period_average' or 'ptax_on_date', got {rate!r}")
    if rate == "ptax_on_date" and not date:
        return _error("bad_params", "date is required when rate is 'ptax_on_date'")

    store = get_store()
    try:
        original = store.get(receipt_id)
    except ReceiptNotFound:
        return _error("not_found", f"receipt not found: {receipt_id}")

    value = next((v for v in original.values if v.label == value_label), None)
    if value is None:
        labels = ", ".join(repr(v.label) for v in original.values)
        return _error("bad_params", f"no value labelled {value_label!r} in {receipt_id}; labels: {labels}")
    if value.unit not in _CURRENCIES:
        return _error("bad_params", f"value {value_label!r} is in {value.unit}, not a currency")
    if value.unit == to_unit:
        return _error("bad_params", f"value {value_label!r} is already in {to_unit}")

    try:
        if rate == "ptax_on_date":
            fx, fx_receipt = ptax.rate_on_date(date)
            rate_period = fx_receipt.values[0].period
        elif _ISO_DATE_RE.fullmatch(value.period):
            fx, fx_receipt = ptax.rate_on_date(value.period)
            rate_period = value.period
        else:
            start, end = ptax.period_to_dates(value.period)
            fx, fx_receipt = ptax.rate_period_average(start, end, value.period)
            rate_period = value.period
    except AdapterError as e:
        return _error(e.code, str(e))

    if to_unit == "USD":
        amount = round(value.amount / fx, 2)
        code = "amount_usd = round(amount_brl / rate, 2)"
    else:
        amount = round(value.amount * fx, 2)
        code = "amount_brl = round(amount_usd * rate, 2)"

    result = {"amount": amount, "unit": to_unit, "rate": fx, "rate_period": rate_period}
    derived = make_derived_receipt(
        source="spendproof",
        endpoint="convert_currency",
        params={
            "receipt_id": receipt_id,
            "value_label": value_label,
            "to_unit": to_unit,
            "rate": rate,
            "date": date,
        },
        inputs=[original.id, fx_receipt.id],
        code=code,
        result=result,
        stdout="",
        values=[
            Value(
                label=f"{value_label} (in {to_unit})",
                amount=amount,
                unit=to_unit,
                period=value.period,
                metric=value.metric,
            )
        ],
    )
    store.save(fx_receipt)
    store.save(derived)
    return {"result": result, "receipt_ids": [derived.id, fx_receipt.id]}


def register(mcp) -> None:
    mcp.tool()(convert_currency)
