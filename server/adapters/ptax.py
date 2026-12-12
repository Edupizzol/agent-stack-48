"""Banco Central do Brasil PTAX adapter (Olinda OData service).

Uses the closing PTAX selling rate (`cotacaoVenda`), in BRL per USD.
Each public function makes one HTTP call and returns one `bcb_ptax` source receipt.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from server.adapters.base import BadParams, NotFound, UpstreamError, http_request
from server.receipts.model import Receipt, Value, make_source_receipt

BASE_URL = "https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/"
ENDPOINT_PREFIX = "/olinda/servico/PTAX/versao/v1/odata/"
PUBLIC_URL = "https://www.bcb.gov.br/estabilidadefinanceira/historicocotacoes"
UNIT = "BRL_per_USD"

DAY_FUNCTION = "CotacaoDolarDia(dataCotacao=@dataCotacao)"
PERIOD_FUNCTION = "CotacaoDolarPeriodo(dataInicial=@dataInicial,dataFinalCotacao=@dataFinalCotacao)"

_FY_RE = re.compile(r"^FY(\d{4})$")
_YEAR_RE = re.compile(r"^(\d{4})$")


def _parse_date(value: str | date, name: str = "date") -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as e:
        raise BadParams(f"{name} must be an ISO date (YYYY-MM-DD), got {value!r}") from e


def _olinda_date(d: date) -> str:
    """Olinda expects 'MM-DD-YYYY', quoted as an OData string literal."""
    return f"'{d.strftime('%m-%d-%Y')}'"


def period_to_dates(period: str) -> tuple[date, date]:
    """Map a contract period to its date range.

    "FY2025" (US fiscal year) -> 2024-10-01..2025-09-30; "2025" -> 2025-01-01..2025-12-31;
    an ISO date -> that single day.
    """
    if m := _FY_RE.fullmatch(period):
        year = int(m.group(1))
        return date(year - 1, 10, 1), date(year, 9, 30)
    if m := _YEAR_RE.fullmatch(period):
        year = int(m.group(1))
        return date(year, 1, 1), date(year, 12, 31)
    try:
        d = date.fromisoformat(period)
    except ValueError as e:
        raise BadParams(f"unsupported period {period!r}: use FY2025, 2025 or YYYY-MM-DD") from e
    return d, d


def _rows(raw_json: Any) -> list[dict]:
    if not isinstance(raw_json, dict) or not isinstance(raw_json.get("value"), list):
        raise UpstreamError("unexpected PTAX response: missing 'value' list")
    rows = raw_json["value"]
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("cotacaoVenda"), (int, float)):
            raise UpstreamError("unexpected PTAX response: row without numeric cotacaoVenda")
    return rows


def _call(function: str, odata_params: dict[str, str]):
    params = {**odata_params, "$format": "json"}
    result = http_request("GET", BASE_URL + function, params=params)
    try:
        payload = result.json()
    except ValueError as e:
        raise UpstreamError(f"PTAX returned invalid JSON: {e}") from e
    return result, _rows(payload)


def rate_on_date(on: str | date) -> tuple[float, Receipt]:
    """PTAX closing selling rate (BRL per USD) on one day. No rate that day -> NotFound."""
    d = _parse_date(on)
    result, rows = _call(DAY_FUNCTION, {"@dataCotacao": _olinda_date(d)})
    if not rows:
        raise NotFound(f"no PTAX rate on {d.isoformat()} (weekend, holiday or future date)")
    row = rows[-1]
    rate = float(row["cotacaoVenda"])
    receipt = make_source_receipt(
        source="bcb_ptax",
        method="GET",
        endpoint=ENDPOINT_PREFIX + "CotacaoDolarDia",
        params={"dataCotacao": d.isoformat()},
        request_url=result.url,
        public_url=PUBLIC_URL,
        raw=result.raw,
        excerpt=row,
        values=[Value(label=f"PTAX venda {d.isoformat()}", amount=rate, unit=UNIT, period=d.isoformat())],
    )
    return rate, receipt


def rate_period_average(
    start: str | date, end: str | date, period_label: str
) -> tuple[float, Receipt]:
    """Mean of the daily PTAX closing selling rates between start and end (inclusive)."""
    d0 = _parse_date(start, "start")
    d1 = _parse_date(end, "end")
    if d0 > d1:
        raise BadParams(f"start {d0.isoformat()} is after end {d1.isoformat()}")
    result, rows = _call(
        PERIOD_FUNCTION,
        {"@dataInicial": _olinda_date(d0), "@dataFinalCotacao": _olinda_date(d1)},
    )
    if not rows:
        raise NotFound(f"no PTAX rates between {d0.isoformat()} and {d1.isoformat()}")
    sells = [float(r["cotacaoVenda"]) for r in rows]
    average = round(sum(sells) / len(sells), 5)
    excerpt = {
        "days_used": len(rows),
        "first_date": str(rows[0].get("dataHoraCotacao", ""))[:10],
        "last_date": str(rows[-1].get("dataHoraCotacao", ""))[:10],
        "average_cotacaoVenda": average,
        "cotacaoVenda": [
            {"data": str(r.get("dataHoraCotacao", ""))[:10], "cotacaoVenda": r["cotacaoVenda"]}
            for r in rows
        ],
    }
    receipt = make_source_receipt(
        source="bcb_ptax",
        method="GET",
        endpoint=ENDPOINT_PREFIX + "CotacaoDolarPeriodo",
        params={"dataInicial": d0.isoformat(), "dataFinalCotacao": d1.isoformat()},
        request_url=result.url,
        public_url=PUBLIC_URL,
        raw=result.raw,
        excerpt=excerpt,
        values=[
            Value(label=f"PTAX venda média {period_label}", amount=average, unit=UNIT, period=period_label)
        ],
    )
    return average, receipt
