# SpendProof — tool contract

Shared contract between the MCP server (A*) and the agent (B*). Change only via a PR reviewed by both.

## Rules

1. Every tool that returns a number also returns the `receipt_ids` that back it.
2. Every success response has the shape `{"result": <object>, "receipt_ids": ["rcpt_xxxxxxxx", ...]}`.
3. Every error has the shape `{"error": {"code": "<snake_case>", "message": "<human readable>"}}`. Error codes: `not_found`, `bad_params`, `upstream_error`, `rate_limited`, `unverifiable`.
4. Amounts are always numbers in the unit stated in `unit` (`USD`, `BRL`, `percent`, `BRL_per_USD`). Adapters never convert currency; only `convert_currency` does.
5. `period` is a string: `FY2025` (US fiscal year), `2025` (calendar year), or an ISO date `2025-03-14`.
6. Receipt format: `contracts/receipt.schema.json`. A receipt with `kind: "source"` comes from one HTTP call to an official API. A receipt with `kind: "derived"` is a computation over other receipts, listed in `derived.inputs`.
7. `response_sha256` is the SHA-256 of the exact raw bytes returned by the API (source) or of the canonical JSON of the result, `json.dumps(result, sort_keys=True, separators=(",", ":"))` (derived).
8. Every receipt is viewable at `{SPENDPROOF_PUBLIC_BASE_URL}/r/{id}`.

## Tools

### search_spending
Find awards or expenses matching a keyword.

- Params: `country` (`"US"` | `"BR"`), `query` (str), `fiscal_year` (int), `agency` (str, optional: name or code), `limit` (int, default 10, max 50)
- Result: `{"total_amount": number, "unit": "USD"|"BRL", "period": str, "items": [{"id": str, "recipient": str, "amount": number, "description": str, "url": str|null}]}`
- Receipts: 1 source receipt; `values` contains the total and each item amount.

### agency_summary
Total obligated by one agency (US) or órgão (BR) in a year.

- Params: `country`, `agency` (str: name or code), `fiscal_year` (int)
- Result: `{"agency_name": str, "agency_code": str, "obligated_amount": number, "unit": "USD"|"BRL", "period": str}`
- Receipts: 1 source receipt.

### top_recipients
Largest recipients in a year, optionally filtered by agency or keyword.

- Params: `country`, `fiscal_year` (int), `agency` (str, optional), `query` (str, optional), `limit` (int, default 10, max 50)
- Result: `{"recipients": [{"name": str, "amount": number}], "unit": "USD"|"BRL", "period": str}`
- Receipts: 1 source receipt.

### convert_currency
Convert one value of an existing receipt using the Banco Central PTAX rate.

- Params: `receipt_id` (str), `value_label` (str: the `label` of the value to convert), `to_unit` (`"USD"` | `"BRL"`), `rate` (`"ptax_period_average"` | `"ptax_on_date"`), `date` (ISO date, required when `rate` is `ptax_on_date`)
- Result: `{"amount": number, "unit": "USD"|"BRL", "rate": number, "rate_period": str}`
- Receipts: 1 source receipt from `bcb_ptax` + 1 derived receipt (`source: "spendproof"`) whose `derived.inputs` = [original receipt, PTAX receipt]. `receipt_ids` returns both, derived first.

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
- Result: `{"claims": [{"text_span": str, "amount": number, "unit": str, "status": "verified"|"unverified", "receipt_id": str|null}], "all_verified": bool}`
- Receipts: none (`receipt_ids: []`).

## Citation format for agents

Write the receipt tag right after the number: `NASA obligated $24.9B in FY2025 [rcpt_7f3a9c21].` A number without a tag is treated as unverified.

## Examples

`contracts/examples/` has one source and one derived receipt. Their values are illustrative only, not real data.
