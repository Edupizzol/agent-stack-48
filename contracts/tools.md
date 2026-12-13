# SpendProof — tool contract

Shared contract between the MCP server (A*) and the agent (B*). Change only via a PR reviewed by both.

## Rules

1. Every tool that returns a number also returns the `receipt_ids` that back it.
2. Every success response has the shape `{"result": <object>, "receipt_ids": ["rcpt_xxxxxxxx", ...]}`.
3. Every error has the shape `{"error": {"code": "<snake_case>", "message": "<human readable>"}}`. Error codes: `not_found`, `bad_params`, `upstream_error`, `rate_limited`, `unverifiable`.
4. Amounts are always numbers in the unit stated in `unit` (`USD`, `BRL`, `percent`, `BRL_per_USD`). Adapters never convert currency; only `convert_currency` does.
5. `period` is a string: `FY2025` (US fiscal year), `2025` (calendar year), or an ISO date `2025-03-14`.
6. Receipt format: `contracts/receipt.schema.json`. A receipt with `kind: "source"` comes from one HTTP call to an official API. A receipt with `kind: "derived"` is a computation over other receipts, listed in `derived.inputs`.
7. `response_sha256` is the SHA-256 of the exact raw bytes returned by the API (source). For a derived receipt it is the SHA-256 of the UTF-8 bytes of the canonical JSON `json.dumps(obj, sort_keys=True, separators=(",", ":"))` (Python defaults otherwise, so non-ASCII is escaped as `\uXXXX`), where `obj` is:
   - `compute` (`source: "sandcovery"`): the tool's whole `result` object, **`values` and `stdout`**: `{"values": [...], "stdout": "..."}`. The stdout is also hashed alone in `derived.stdout_sha256`. The receipt `excerpt` holds only `{"values": [...]}`.
   - `source: "spendproof"` (`convert_currency`, multi-page sums): the receipt's `excerpt`, which is the object computed (`convert_currency`: its `result`, `{"amount", "unit", "rate", "rate_period"}`; a multi-page sum: the total value object).
8. Every receipt is viewable at `{SPENDPROOF_PUBLIC_BASE_URL}/r/{id}`.
9. Every spending amount says which **metric** (spending stage) it measures, in `metric` of the result and of each receipt value. The metric is never swapped silently: asking a tool for a metric its source does not have is a `bad_params` error.

## Metrics

| Country | `metric` | Meaning | Default |
|---|---|---|---|
| US | `obligated` | money committed (contract signed, grant awarded) | yes |
| US | `outlay` | money actually paid out by the Treasury | |
| BR | `empenhado` | committed (empenho: budget reserved for an expense) | |
| BR | `liquidado` | delivery checked, payment due (liquidação) | |
| BR | `pago` | paid (pagamento) | yes |

A metric from the other country (e.g. `pago` with `country: "US"`) is `bad_params`.

Where each metric comes from:

| Tool | US `obligated` | US `outlay` | BR `empenhado` / `liquidado` / `pago` |
|---|---|---|---|
| `agency_summary` | `agency_total_obligated` of `GET /api/v2/agency/{code}/budgetary_resources/` | `agency_total_outlayed`, same call | fields `empenhado`, `liquidado`, `pago` of `GET /despesas/por-orgao` |
| `search_spending` | `Award Amount` of `POST /api/v2/search/spending_by_award/` | `Total Outlays`, same call (sorted by it) | same fields of `/despesas/por-funcional-programatica` or `/despesas/por-orgao` |
| `top_recipients` | `amount` of `POST /api/v2/search/spending_by_category/recipient/` | **not available** → `bad_params` | same fields of `/despesas/por-orgao` |

US `top_recipients` has no `outlay`: USAspending only gives a recipient's outlays as lifetime totals of its awards (`spending_level: "awards"`), not per fiscal year, so returning them for a fiscal year would mislabel the period. US `search_spending` amounts (`Award Amount`, `Total Outlays`) are award lifetime totals of the contracts that had activity in the fiscal year, for both metrics.

## Tools

### search_spending
Find awards or expenses matching a keyword.

- Params: `country` (`"US"` | `"BR"`), `query` (str), `fiscal_year` (int), `agency` (str, optional: name or code), `limit` (int, default 10, max 50), `metric` (str, optional, see [Metrics](#metrics); default `obligated` US, `pago` BR)
- Result: `{"total_amount": number, "metric": str, "unit": "USD"|"BRL", "period": str, "items": [{"id": str, "recipient": str, "amount": number, "description": str, "url": str|null}]}`. Every amount is in `metric`.
- Receipts: 1 source receipt (BR: one per API page, plus a derived total first when there are several pages); `values` contains the total and each item amount, each with `metric`.

### agency_summary
Total of one metric for one agency (US) or órgão (BR) in a year.

- Params: `country`, `agency` (str: name or code), `fiscal_year` (int), `metric` (str, optional; default `obligated` US, `pago` BR)
- Result: `{"agency_name": str, "agency_code": str, "amount": number, "metric": str, "unit": "USD"|"BRL", "period": str}`
  - Deprecated alias, to be removed once the agent reads `amount`: `"<metric>_amount"` (e.g. `obligated_amount`, `pago_amount`) with the same number. It always matches `metric`, so a `pago` total is never returned as `obligated_amount`.
- Receipts: 1 source receipt (BR: see `search_spending`). US: the receipt has both the `obligated` and the `outlay` total of that fiscal year (one API call returns both), the requested metric first.

### top_recipients
Largest recipients in a year, optionally filtered by agency or keyword.

- Params: `country`, `fiscal_year` (int), `agency` (str, optional), `query` (str, optional), `limit` (int, default 10, max 50), `metric` (str, optional; default `obligated` US, `pago` BR; US accepts only `obligated`)
- Result: `{"recipients": [{"name": str, "amount": number}], "metric": str, "unit": "USD"|"BRL", "period": str}`
- Receipts: 1 source receipt (BR: see `search_spending`).

### convert_currency
Convert one value of an existing receipt using the Banco Central PTAX rate.

- Params: `receipt_id` (str), `value_label` (str: the `label` of the value to convert), `to_unit` (`"USD"` | `"BRL"`), `rate` (`"ptax_period_average"` | `"ptax_on_date"`), `date` (ISO date, required when `rate` is `ptax_on_date`)
- Result: `{"amount": number, "unit": "USD"|"BRL", "rate": number, "rate_period": str}`
  - `rate` is the PTAX selling rate in BRL per USD.
  - `rate_period` is the period the rate covers, in the `period` format of rule 5:
    - `ptax_period_average`: the converted value's own `period`. `"FY2025"` = mean of the daily rates from 2024-10-01 to 2025-09-30; `"2025"` = mean over 2025-01-01..2025-12-31; when the value's period is an ISO date, the rate of that day is used and `rate_period` is that date.
    - `ptax_on_date`: the ISO date (`YYYY-MM-DD`) of the quote used, which is `date` (no quote that day, e.g. a weekend → `not_found`).
- Receipts: 1 source receipt from `bcb_ptax` + 1 derived receipt (`source: "spendproof"`) whose `derived.inputs` = [original receipt, PTAX receipt]. `receipt_ids` returns both, derived first. The converted value keeps the original value's `period` and `metric`.

### compute
Run Python over receipt values in an isolated Sandcovery sandbox (sums, % change, ratios).

- Params: `receipt_ids` (list of str, min 1), `code` (str)
- Inside the sandbox the code gets `inputs: dict[str, list[dict]]`, mapping each receipt id to its `values`, and must assign `result` as one value object or a list of value objects (`{"label", "amount", "unit", "period"}`). No network, no environment variables, 10 s timeout, 64 KB max output.
- Result: `{"values": [value objects], "stdout": str}`
- Receipts: 1 derived receipt (`source: "sandcovery"`) with `code`, `inputs` and `stdout_sha256`.

### get_receipt
- Params: `receipt_id` (str)
- Result: `{"receipt": <receipt object>, "page_url": str}`
- Receipts: `[receipt_id]`

### verify_answer
Check every number in an agent answer against receipts.

- Params: `text` (str), `receipt_ids` (list of str, optional; when omitted, extract `[rcpt_xxxxxxxx]` tags from `text`)
- Result: `{"claims": [{"text_span": str, "amount": number, "unit": str, "metric": str|null, "period": str|null, "status": "verified"|"unverified", "receipt_id": str|null, "reason": str|null}], "all_verified": bool}`
  - `metric`: the metric of the receipt value that verified the number; otherwise the metric the text states for it (`null` if none or ambiguous).
  - `period`: the `period` of the receipt value that verified the number; otherwise the period the text states (`"FY2025"`, `"2025"`, `"2025-03-14"`), or `null`.
  - `reason` is `null` when `verified`. When `unverified`, `receipt_id` is the receipt whose value has the same number (if any) and `reason` is, checked in this order:
    - `metric_mismatch`: the number matches a cited value of another metric (e.g. the text says "pago" for an `empenhado` value);
    - `period_mismatch`: the number matches a cited value of the same metric but another period (e.g. "US$ 25 bi em 2024" citing a `FY2025` value);
    - `value_mismatch`: there are cited values in that unit but none has this number;
    - `no_receipt`: no cited receipt has a value in that unit.
- Matching. A number is `verified` only by a cited value with the same `unit`, the same amount (rounded to the significant figures written, or within 0.5%), a compatible metric and a compatible period:
  - **Metric** stated in the text: the metric word nearest to the number in the same sentence, preferring words not separated from it by another number. English: `obligated`/`obligations` → obligated; `outlay(s)`/`outlayed` → outlay; `paid` → outlay or pago; `committed`/`commitments` → obligated or empenhado. Portuguese: `empenho`, `empenhado`, `empenhou`... → empenhado; `liquidado`, `liquidou`, `liquidação`... → liquidado; `pago`, `pagou`, `pagamento`... → pago; `comprometido` → obligated or empenhado. Words like "spent"/"gastou" state no metric. No metric in the text, or a value with no `metric`, skips the check.
  - **Period** stated in the text: the period mention nearest to the number in the same sentence (for a percent, any period in the sentence, since a change spans two). `FY2025`, `FY25`, `fiscal year 2025`, `ano fiscal 2025` → fiscal year; `calendar year 2025`, `ano civil 2025` → calendar year; a bare `2025` → either; `2025-03-14` or `14/03/2025` → that day. It is compatible when the years agree: a fiscal year only with `FY` values, a calendar year only with calendar-year values, a bare year with both; a day with the same day or a year containing it. A value period that is a range (`FY2024-FY2025`) is compatible with either end. No period in the text, or a value period in another format, skips the check.
- Receipts: none (`receipt_ids: []`).

### compare_claims
Compare two claims about the same spending against official receipts, reporting which is closer to the official figure and diagnosing divergences by metric or period.

- Params: `claim_a` (str), `claim_b` (str), `receipt_ids` (list of str, min 1), `speaker_a` (str, optional, default `"Claim A"`), `speaker_b` (str, optional, default `"Claim B"`), `target_metric` (str, optional), `target_period` (str, optional)
- Result: `{"closer_to_official": "claim_a"|"claim_b"|"tie"|null, "reference": {"receipt_id", "label", "amount", "unit", "metric", "period"}, "claim_a": <claim_eval>, "claim_b": <claim_eval>, "explanation": str}`
  - `<claim_eval>`: `{"speaker", "text", "status": "comparable"|"no_comparable_value", "text_span", "amount", "unit", "metric", "period", "diff", "abs_diff", "error_pct", "matches_official": bool, "reason": null|"metric_mismatch"|"period_mismatch"|"value_mismatch"|"no_comparable_value", "matched_other": <reference_like>|null}`
  - Uses the same extraction and matching rules as `verify_answer`. If a claim has no number or its unit does not match any provided receipt, only that claim gets `status: "no_comparable_value"` and `reason: "no_comparable_value"` (no tool error).
- Receipts: 1 derived receipt (`source: "spendproof"`, `endpoint: "compare_claims"`) whose `derived.inputs` are the inspected `receipt_ids`; `values` contains the official reference value plus each comparable claim's `abs_diff` (in the reference unit) and `error_pct` (in `percent`).

## Citation format for agents

Write the receipt tag right after the number: `NASA obligated $24.9B in FY2025 [rcpt_7f3a9c21].` A number without a tag is treated as unverified.

## Examples

`contracts/examples/` has one source and one derived receipt. Their values are illustrative only, not real data.
