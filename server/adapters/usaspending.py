"""USAspending.gov adapter (US federal spending, no API key).

Endpoints used (https://api.usaspending.gov/docs/endpoints):

- GET  /api/v2/references/toptier_agencies/                        name/abbreviation/code -> toptier agency
- GET  /api/v2/agency/{toptier_code}/budgetary_resources/         agency_summary
- POST /api/v2/search/spending_by_award/                           search_spending (contracts: A, B, C, D)
- POST /api/v2/search/spending_by_category/recipient/              top_recipients

Metrics (contracts/tools.md, "Metrics"): `obligated` (default) and `outlay`.
- agency_summary: `agency_total_obligated` / `agency_total_outlayed` of the fiscal
  year, both from the same call, so both go in the receipt.
- search_spending: `Award Amount` / `Total Outlays` (award lifetime totals).
- top_recipients: obligated only. The recipient endpoint has outlays only with
  `spending_level: "awards"`, where they are award lifetime totals instead of
  fiscal-year amounts, so `outlay` is refused (bad_params) rather than mislabelled.

Every call that backs a number produces exactly one source receipt built from the
raw response bytes. The toptier agency list is only used to resolve the agency
the caller named; it backs no number in the result, so it is cached in memory
and does not produce a receipt (each tool returns 1 receipt, per contracts/tools.md).
"""
from __future__ import annotations

from datetime import date
from typing import Any

from server.adapters.base import BadParams, HttpResult, NotFound, UpstreamError, check_metric, http_request
from server.receipts.model import Receipt, Value, make_source_receipt

API_BASE = "https://api.usaspending.gov"
WEB_BASE = "https://www.usaspending.gov"

TOPTIER_AGENCIES = "/api/v2/references/toptier_agencies/"
AGENCY_BUDGETARY_RESOURCES = "/api/v2/agency/{code}/budgetary_resources/"
SPENDING_BY_AWARD = "/api/v2/search/spending_by_award/"
SPENDING_BY_RECIPIENT = "/api/v2/search/spending_by_category/recipient/"

# spending_by_award only accepts award type codes from one group per call.
CONTRACT_AWARD_CODES = ["A", "B", "C", "D"]
AWARD_FIELDS = ["Award ID", "Recipient Name", "Award Amount", "Total Outlays", "Description", "generated_internal_id"]
# Field of each metric in spending_by_award results (also the sort field).
AWARD_METRIC_FIELD = {"obligated": "Award Amount", "outlay": "Total Outlays"}
# Field of each metric in budgetary_resources.agency_data_by_year.
AGENCY_METRIC_FIELD = {"obligated": "agency_total_obligated", "outlay": "agency_total_outlayed"}
METRIC_WORD = {"obligated": "obligations", "outlay": "outlays"}

# USAspending search filters reject dates before 2007-10-01 (FY2008).
MIN_FISCAL_YEAR = 2008
DESCRIPTION_MAX = 280
UNIT = "USD"


def fiscal_period(fiscal_year: int) -> str:
    return f"FY{fiscal_year}"


def fiscal_year_dates(fiscal_year: int) -> tuple[str, str]:
    """US federal FY2025 runs from 2024-10-01 to 2025-09-30."""
    return f"{fiscal_year - 1}-10-01", f"{fiscal_year}-09-30"


def _check_fiscal_year(fiscal_year: int) -> None:
    latest = date.today().year + 1
    if not isinstance(fiscal_year, int) or isinstance(fiscal_year, bool):
        raise BadParams(f"fiscal_year must be an integer, got {fiscal_year!r}")
    if not MIN_FISCAL_YEAR <= fiscal_year <= latest:
        raise BadParams(f"fiscal_year must be between {MIN_FISCAL_YEAR} and {latest}, got {fiscal_year}")


def _check_keyword(query: str, field: str = "query") -> str:
    q = (query or "").strip()
    if len(q) < 3:
        raise BadParams(f"{field} must have at least 3 characters (USAspending keyword minimum)")
    return q


def _parse(result: HttpResult) -> Any:
    try:
        return result.json()
    except ValueError as exc:
        raise UpstreamError(f"{result.url} returned invalid JSON") from exc


def _short(text: Any, limit: int = DESCRIPTION_MAX) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


class USAspendingAdapter:
    country = "US"

    def __init__(self, base_url: str = API_BASE, web_base: str = WEB_BASE):
        self.base_url = base_url.rstrip("/")
        self.web_base = web_base.rstrip("/")
        self._agencies: list[dict] | None = None

    # ---- helpers -------------------------------------------------------

    def _url(self, endpoint: str) -> str:
        return self.base_url + endpoint

    def agency_url(self, agency: dict, fiscal_year: int) -> str | None:
        slug = agency.get("agency_slug")
        return f"{self.web_base}/agency/{slug}?fy={fiscal_year}" if slug else None

    def award_url(self, generated_internal_id: str | None) -> str | None:
        return f"{self.web_base}/award/{generated_internal_id}" if generated_internal_id else None

    def recipient_url(self, recipient_id: str | None) -> str | None:
        return f"{self.web_base}/recipient/{recipient_id}/latest" if recipient_id else None

    def _toptier_agencies(self) -> list[dict]:
        if self._agencies is None:
            data = _parse(http_request("GET", self._url(TOPTIER_AGENCIES)))
            try:
                self._agencies = list(data["results"])
            except (KeyError, TypeError) as exc:
                raise UpstreamError("toptier_agencies response has no 'results'") from exc
        return self._agencies

    def resolve_agency(self, agency: str) -> dict:
        """Resolve a name, abbreviation or toptier code (e.g. 'NASA', '080') to a toptier agency."""
        needle = (agency or "").strip()
        if not needle:
            raise BadParams("agency must not be empty")
        low = needle.lower()
        agencies = self._toptier_agencies()

        code = needle.zfill(3) if needle.isdigit() else None
        for a in agencies:
            if code and a.get("toptier_code") == code:
                return a
        for key in ("abbreviation", "agency_name"):
            for a in agencies:
                if str(a.get(key) or "").lower() == low:
                    return a
        partial = [a for a in agencies if low in str(a.get("agency_name") or "").lower()]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            names = ", ".join(f"{a['agency_name']} ({a.get('abbreviation') or a['toptier_code']})" for a in partial[:6])
            raise BadParams(f"agency {agency!r} is ambiguous; did you mean one of: {names}")
        raise NotFound(f"no US toptier agency matches {agency!r} (try a full name, abbreviation like 'NASA', or toptier code like '080')")

    def _filters(self, fiscal_year: int, agency: dict | None, query: str | None) -> dict:
        start, end = fiscal_year_dates(fiscal_year)
        filters: dict[str, Any] = {"time_period": [{"start_date": start, "end_date": end}]}
        if query:
            filters["keywords"] = [query]
        if agency:
            filters["agencies"] = [{"type": "awarding", "tier": "toptier", "name": agency["agency_name"]}]
        return filters

    # ---- SpendingAdapter ----------------------------------------------

    def agency_summary(
        self, *, agency: str, fiscal_year: int, metric: str | None = None
    ) -> tuple[dict, list[Receipt]]:
        metric = check_metric(self.country, metric, tool="agency_summary")
        _check_fiscal_year(fiscal_year)
        ag = self.resolve_agency(agency)
        code = ag["toptier_code"]
        endpoint = AGENCY_BUDGETARY_RESOURCES.format(code=code)
        resp = http_request("GET", self._url(endpoint))
        data = _parse(resp)
        try:
            year = next((y for y in data["agency_data_by_year"] if y.get("fiscal_year") == fiscal_year), None)
            totals = {
                m: (None if year is None or year.get(field) is None else float(year[field]))
                for m, field in AGENCY_METRIC_FIELD.items()
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise UpstreamError(f"unexpected response from {endpoint}") from exc
        if totals[metric] is None:
            raise NotFound(f"USAspending has no {metric} total for {ag['agency_name']} in {fiscal_period(fiscal_year)}")

        period = fiscal_period(fiscal_year)
        name = ag["agency_name"]
        label = ag.get("abbreviation") or name
        # Requested metric first; the other one comes from the same response.
        order = [metric] + [m for m in AGENCY_METRIC_FIELD if m != metric]
        values = [
            Value(label=f"{label} total {METRIC_WORD[m]}", amount=totals[m], unit=UNIT, period=period, metric=m)
            for m in order
            if totals[m] is not None
        ]
        receipt = make_source_receipt(
            source="usaspending",
            method="GET",
            endpoint=endpoint,
            params={},
            request_url=resp.url,
            public_url=self.agency_url(ag, fiscal_year),
            raw=resp.raw,
            excerpt={"fiscal_year": fiscal_year, **{AGENCY_METRIC_FIELD[m]: totals[m] for m in AGENCY_METRIC_FIELD}},
            values=values,
        )
        result = {
            "agency_name": name,
            "agency_code": code,
            "amount": totals[metric],
            "metric": metric,
            "unit": UNIT,
            "period": period,
            f"{metric}_amount": totals[metric],  # deprecated alias (contracts/tools.md)
        }
        return result, [receipt]

    def search_spending(
        self, *, query: str, fiscal_year: int, agency: str | None, limit: int, metric: str | None = None
    ) -> tuple[dict, list[Receipt]]:
        metric = check_metric(self.country, metric, tool="search_spending")
        field = AWARD_METRIC_FIELD[metric]
        _check_fiscal_year(fiscal_year)
        q = _check_keyword(query)
        ag = self.resolve_agency(agency) if agency else None
        body = {
            "filters": {**self._filters(fiscal_year, ag, q), "award_type_codes": CONTRACT_AWARD_CODES},
            "fields": AWARD_FIELDS,
            "sort": field,
            "order": "desc",
            "limit": limit,
            "page": 1,
        }
        resp = http_request("POST", self._url(SPENDING_BY_AWARD), json_body=body)
        data = _parse(resp)
        try:
            items = [
                {
                    "id": str(r["Award ID"]),
                    "recipient": str(r.get("Recipient Name") or ""),
                    "amount": float(r.get(field) or 0),
                    "description": _short(r.get("Description")),
                    "url": self.award_url(r.get("generated_internal_id")),
                }
                for r in data["results"]
            ]
        except (KeyError, TypeError, ValueError) as exc:
            raise UpstreamError(f"unexpected response from {SPENDING_BY_AWARD}") from exc
        if not items:
            scope = f" at {ag['agency_name']}" if ag else ""
            raise NotFound(f"no contract awards match {q!r}{scope} in {fiscal_period(fiscal_year)}")

        period = fiscal_period(fiscal_year)
        total = round(sum(i["amount"] for i in items), 2)
        word = "award amount" if metric == "obligated" else "outlays"
        values = [
            Value(label=f"total {word} of top {len(items)} contracts matching '{q}'", amount=total, unit=UNIT, period=period, metric=metric)
        ]
        values += [
            Value(label=f"award {i['id']} {'amount' if metric == 'obligated' else 'outlays'}", amount=i["amount"], unit=UNIT, period=period, metric=metric) for i in items
        ]
        public_url = self.agency_url(ag, fiscal_year) if ag else items[0]["url"]
        receipt = make_source_receipt(
            source="usaspending",
            method="POST",
            endpoint=SPENDING_BY_AWARD,
            params=body,
            request_url=resp.url,
            public_url=public_url,
            raw=resp.raw,
            excerpt={
                "results": [{k: r.get(k) for k in AWARD_FIELDS if k != "Description"} for r in data["results"]],
                "page_metadata": data.get("page_metadata"),
            },
            values=values,
        )
        result = {"total_amount": total, "metric": metric, "unit": UNIT, "period": period, "items": items}
        return result, [receipt]

    def top_recipients(
        self, *, fiscal_year: int, agency: str | None, query: str | None, limit: int, metric: str | None = None
    ) -> tuple[dict, list[Receipt]]:
        if isinstance(metric, str) and metric.strip().lower() == "outlay":
            raise BadParams(
                "metric 'outlay' is not available for US top_recipients: USAspending gives recipient "
                "outlays only as award lifetime totals, not per fiscal year; use metric 'obligated', "
                "or agency_summary / search_spending for outlays"
            )
        metric = check_metric(self.country, metric, available=("obligated",), tool="top_recipients")
        _check_fiscal_year(fiscal_year)
        q = _check_keyword(query) if query else None
        ag = self.resolve_agency(agency) if agency else None
        body = {"filters": self._filters(fiscal_year, ag, q), "limit": limit, "page": 1}
        resp = http_request("POST", self._url(SPENDING_BY_RECIPIENT), json_body=body)
        data = _parse(resp)
        try:
            rows = [(str(r["name"]), float(r["amount"] or 0), r.get("recipient_id")) for r in data["results"]]
        except (KeyError, TypeError, ValueError) as exc:
            raise UpstreamError(f"unexpected response from {SPENDING_BY_RECIPIENT}") from exc
        if not rows:
            raise NotFound(f"no recipients found for {fiscal_period(fiscal_year)} with these filters")

        period = fiscal_period(fiscal_year)
        values = [
            Value(label=f"{name} obligations", amount=amt, unit=UNIT, period=period, metric=metric) for name, amt, _ in rows
        ]
        public_url = self.agency_url(ag, fiscal_year) if ag else self.recipient_url(rows[0][2])
        receipt = make_source_receipt(
            source="usaspending",
            method="POST",
            endpoint=SPENDING_BY_RECIPIENT,
            params=body,
            request_url=resp.url,
            public_url=public_url,
            raw=resp.raw,
            excerpt={"results": [{"name": n, "amount": a, "recipient_id": rid} for n, a, rid in rows]},
            values=values,
        )
        result = {
            "recipients": [{"name": n, "amount": a} for n, a, _ in rows],
            "metric": metric,
            "unit": UNIT,
            "period": period,
        }
        return result, [receipt]
