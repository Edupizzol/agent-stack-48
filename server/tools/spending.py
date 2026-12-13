"""Spending tools: search_spending, agency_summary, top_recipients (contracts/tools.md).

Dispatches by country to a SpendingAdapter, saves every receipt the adapter
returns and wraps the answer in the contract envelope.
"""
from __future__ import annotations

from typing import Any, Callable

from server.adapters.base import AdapterError, BadParams, SpendingAdapter
from server.adapters.usaspending import USAspendingAdapter
from server.receipts.model import Receipt
from server.receipts.store import get_store

DEFAULT_LIMIT = 10
MAX_LIMIT = 50

_adapters: dict[str, SpendingAdapter] = {}


def _load_br() -> SpendingAdapter | None:
    try:
        from server.adapters.transparencia import TransparenciaAdapter
    except ImportError:
        return None
    return TransparenciaAdapter()


_FACTORIES: dict[str, Callable[[], SpendingAdapter | None]] = {
    "US": USAspendingAdapter,
    "BR": _load_br,
}


def get_adapter(country: str) -> SpendingAdapter:
    code = (country or "").strip().upper()
    if code not in _adapters:
        factory = _FACTORIES.get(code)
        adapter = factory() if factory else None
        if adapter is None:
            raise BadParams(f"country {country!r} is not available; available: {', '.join(available_countries()) or 'none'}")
        _adapters[code] = adapter
    return _adapters[code]


def available_countries() -> list[str]:
    out = ["US"]
    try:
        import server.adapters.transparencia  # noqa: F401
    except ImportError:
        pass
    else:
        out.append("BR")
    return out


def _check_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise BadParams(f"limit must be an integer between 1 and {MAX_LIMIT}, got {limit!r}")
    return limit


def _run(call: Callable[[], tuple[dict, list[Receipt]]]) -> dict[str, Any]:
    try:
        result, receipts = call()
    except AdapterError as exc:
        return {"error": {"code": exc.code, "message": str(exc)}}
    store = get_store()
    for r in receipts:
        store.save(r)
    return {"result": result, "receipt_ids": [r.id for r in receipts]}


def search_spending(
    country: str,
    query: str,
    fiscal_year: int,
    agency: str | None = None,
    limit: int = DEFAULT_LIMIT,
    metric: str | None = None,
) -> dict[str, Any]:
    """Find the largest awards (US: contracts) or expenses (BR) matching a keyword in one fiscal year.

    Args:
        country: "US" (USAspending.gov, amounts in USD, US federal fiscal year Oct-Sep)
            or "BR" (Portal da Transparência, amounts in BRL, calendar year).
        query: keyword to search for, at least 3 characters (e.g. "satellite", "vaccine").
        fiscal_year: year as an integer, e.g. 2025 (US FY2025 = 2024-10-01 to 2025-09-30).
        agency: optional agency/órgão to restrict to: full name, abbreviation ("NASA", "DOD")
            or code ("080").
        limit: number of items to return, 1 to 50 (default 10).
        metric: optional spending stage. US: "obligated" (committed, default) or "outlay"
            (actually paid out). BR: "pago" (paid, default), "empenhado" (committed) or
            "liquidado" (delivery checked, payment due).

    Returns {"result": {"total_amount", "metric", "unit", "period", "items": [{"id",
    "recipient", "amount", "description", "url"}]}, "receipt_ids": [...]}. Every amount is
    in `metric`. US total_amount is the sum of the returned items; BR is the sum of all
    matching rows. Cite each number with its receipt id, e.g. "$2.9B [rcpt_1a2b3c4d]".
    On failure returns {"error": {"code", "message"}}.
    """

    def call():
        lim = _check_limit(limit)
        return get_adapter(country).search_spending(
            query=query, fiscal_year=fiscal_year, agency=agency, limit=lim, metric=metric
        )

    return _run(call)


def agency_summary(country: str, agency: str, fiscal_year: int, metric: str | None = None) -> dict[str, Any]:
    """Total of one spending metric for one government agency (US) or órgão (BR) in a fiscal year.

    Args:
        country: "US" (USAspending.gov, USD, fiscal year Oct-Sep) or "BR" (Portal da
            Transparência, BRL, calendar year).
        agency: full name, abbreviation ("NASA", "DOD", "HHS") or code ("080").
        fiscal_year: year as an integer, e.g. 2025.
        metric: optional spending stage. US: "obligated" (committed, default) or "outlay"
            (actually paid out). BR: "pago" (paid, default), "empenhado" (committed) or
            "liquidado" (delivery checked, payment due). Call once per metric.

    Returns {"result": {"agency_name", "agency_code", "amount", "metric", "unit", "period"},
    "receipt_ids": [...]}; `amount` is in `metric` (a deprecated `<metric>_amount` copy is also
    returned). For the US the receipt has both the obligated and the outlay total.
    Cite the number with its receipt id and say its metric.
    On failure returns {"error": {"code", "message"}}; "not_found" means the agency name
    did not match, "bad_params" with "ambiguous" lists candidate agencies.
    """

    def call():
        return get_adapter(country).agency_summary(agency=agency, fiscal_year=fiscal_year, metric=metric)

    return _run(call)


def top_recipients(
    country: str,
    fiscal_year: int,
    agency: str | None = None,
    query: str | None = None,
    limit: int = DEFAULT_LIMIT,
    metric: str | None = None,
) -> dict[str, Any]:
    """Largest recipients (companies, universities, states...) of government money in a fiscal year.

    Args:
        country: "US" (USAspending.gov, USD, fiscal year Oct-Sep) or "BR" (Portal da
            Transparência, BRL, calendar year).
        fiscal_year: year as an integer, e.g. 2025.
        agency: optional agency/órgão filter: full name, abbreviation ("NASA") or code ("080").
        query: optional keyword filter, at least 3 characters.
        limit: number of recipients to return, 1 to 50 (default 10).
        metric: optional spending stage. US: only "obligated" (default). BR: "pago" (default),
            "empenhado" or "liquidado".

    Returns {"result": {"recipients": [{"name", "amount"}], "metric", "unit", "period"},
    "receipt_ids": [...]}, sorted by amount, largest first. Cite each number with its
    receipt id. On failure returns {"error": {"code", "message"}}.
    """

    def call():
        lim = _check_limit(limit)
        return get_adapter(country).top_recipients(
            fiscal_year=fiscal_year, agency=agency, query=query, limit=lim, metric=metric
        )

    return _run(call)


def register(mcp) -> None:
    mcp.tool()(search_spending)
    mcp.tool()(agency_summary)
    mcp.tool()(top_recipients)
