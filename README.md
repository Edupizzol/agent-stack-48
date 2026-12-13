# SpendProof

**Public-spending data for AI agents, where every number comes with a verifiable receipt.**

Agent Stack 48 -- Track 02: Tools & Toolkits for AI Agents (lablab.build).

## The problem

Ask an AI agent how much a government spent on a program or agency and it will round, guess, or invent a number with no auditable source. Journalists, fact-checkers, and citizens cannot verify where the figure came from, whether it measures money committed or money actually paid, or which fiscal period it covers.

## The solution

SpendProof is an MCP server and human-in-the-loop agent over official public-spending APIs (US: USAspending.gov; Brazil: Portal da Transparencia) and Banco Central do Brasil PTAX exchange rates. Every number returned by a tool is backed by an immutable **receipt** stored in SQLite and viewable at `/r/{receipt_id}`:

- Official source, HTTP method, exact endpoint, and parameters
- Public portal link so anyone can cross-check the data directly
- UTC timestamp and SHA-256 of the exact raw API response bytes
- Explicit spending stage (`metric`) and period (`FY2025`, `2025`, or ISO date)
- For derived numbers (`compute` in Sandcovery, `convert_currency`, or multi-page sums): the input receipt IDs, the exact code executed, and SHA-256 hashes of the canonical result and stdout

`verify_answer` closes the loop: it parses every monetary and percentage claim in an agent's final answer and flags any number that lacks a matching receipt, uses the wrong spending metric, or cites the wrong period.

## Live deployment

Hosted on BoxLite Cloud (one box running both processes behind public HTTPS) and registered on Wellknown:

| Resource | URL |
|---|---|
| Web UI (Native.Builder, calls the same API) | https://6biegq1di8ull55kn3mfm97pq.nativelyai.app |
| Web UI (Fallback, BoxLite) | https://8080-d-4e697357326d33447274704d.proxy.boxlite.ai/ |
| MCP endpoint (Streamable HTTP) | https://8000-d-4e697357326d33447274704d.proxy.boxlite.ai/mcp |
| Wellknown listing (verified owner) | https://wellknown.network/agents/spendproof |
| MCP health + tool list | https://8000-d-4e697357326d33447274704d.proxy.boxlite.ai/health |
| Public receipt pages | `https://8000-d-4e697357326d33447274704d.proxy.boxlite.ai/r/{receipt_id}` |

No API key is required to connect to the live MCP server. Agents can discover it through the [Wellknown](https://wellknown.network) index via `GET https://wellknown.network/api/v1/search?q=spendproof&protocol=mcp` or the `search_agents` tool on `https://wellknown.network/mcp`.

## Try it in 60 seconds

### 1. Connect with MCP Inspector

```bash
npx @modelcontextprotocol/inspector
```

Select transport **Streamable HTTP**, paste `https://8000-d-4e697357326d33447274704d.proxy.boxlite.ai/mcp`, then click **Connect** and **List Tools**.

### 2. Connect from a desktop client (Claude Desktop)

In Claude Desktop, go to **Settings -> Connectors -> Add custom connector** and paste the MCP URL above. Alternatively, using the `mcp-remote` bridge (requires Node.js), add this to `claude_desktop_config.json` and restart Claude Desktop:

```json
{
  "mcpServers": {
    "spendproof": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "https://8000-d-4e697357326d33447274704d.proxy.boxlite.ai/mcp"
      ]
    }
  }
}
```

Or connect programmatically with the official Python MCP SDK:

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async with streamablehttp_client("https://8000-d-4e697357326d33447274704d.proxy.boxlite.ai/mcp") as (r, w, _):
    async with ClientSession(r, w) as s:
        await s.initialize()
        res = await s.call_tool("agency_summary", {"country": "US", "agency": "NASA", "fiscal_year": 2025})
```

### 3. Example question (NASA FY2025)

In the [Web UI](https://6biegq1di8ull55kn3mfm97pq.nativelyai.app) (or the [BoxLite fallback UI](https://8080-d-4e697357326d33447274704d.proxy.boxlite.ai/)), ask:

> How much did NASA obligate in FY2025?

Review and approve the proposed plan (or call `agency_summary` directly with `{"country": "US", "agency": "NASA", "fiscal_year": 2025}`).

Expected result:
- **US$ 28.77B obligated** in **FY2025** (`$28,773,421,746.59` from USAspending.gov; the same source receipt also captures FY2025 outlays of `$26,820,529,908.40` / ~`$26.82B`)
- Every number is cited inline as `[rcpt_xxxxxxxx]` and verified by `verify_answer`
- Opening `/r/{receipt_id}` displays the exact USAspending endpoint, UTC retrieval time, raw-response SHA-256, extracted values, and a direct link to NASA's FY2025 page on USAspending.gov

## How it works

### Receipts

Every tool call that fetches or derives a number stores an immutable receipt validated against [contracts/receipt.schema.json](contracts/receipt.schema.json). A `source` receipt comes from one HTTP call to an official API and hashes the exact raw bytes returned (`response_sha256`). Below is a shortened source receipt matching NASA's FY2025 USAspending budgetary resources response:

```json
{
  "id": "rcpt_7f3a9c21",
  "kind": "source",
  "source": "usaspending",
  "method": "GET",
  "endpoint": "/api/v2/agency/080/budgetary_resources/",
  "params": {},
  "public_url": "https://www.usaspending.gov/agency/national-aeronautics-and-space-administration?fy=2025",
  "retrieved_at": "2026-12-12T20:15:03Z",
  "response_sha256": "9cdad51dbe917247dc068adba9e49f1eb02471646e205491513ab3369d3ee0d9",
  "values": [
    { "label": "NASA total obligations", "amount": 28773421746.59, "unit": "USD", "period": "FY2025", "metric": "obligated" },
    { "label": "NASA total outlays", "amount": 26820529908.4, "unit": "USD", "period": "FY2025", "metric": "outlay" }
  ]
}
```

A `derived` receipt records a calculation over existing receipts (`compute` in Sandcovery, `convert_currency`, or multi-page Portal da Transparencia sums). It stores `derived.inputs` (the parent receipt IDs), `derived.code`, `derived.stdout_sha256`, and the canonical JSON `response_sha256` so anyone can trace and reproduce the math.

### Verification with `verify_answer`

`verify_answer` extracts every monetary (`USD`, `BRL`) and percentage claim from an answer and checks it against the cited `[rcpt_xxxxxxxx]` tags (or an explicit `receipt_ids` list). A claim is marked `verified` only if a cited receipt contains a value with:

1. the same `unit` (an unconverted currency cannot match another currency),
2. a matching `amount` (rounded to the significant figures written, or within 0.5% relative tolerance),
3. a compatible `metric` (parsed from the metric word nearest to the number in English or Portuguese), and
4. a compatible `period` (fiscal year vs. calendar year vs. exact date).

Otherwise the claim is `unverified` with a `reason`, checked in this order:

| Status / Reason | Example claim citing NASA FY2025 receipt (`obligated: $28.77B`, `outlay: $26.82B`) | Why |
|---|---|---|
| `verified` (`reason: null`) | `"NASA obligated $28.77B in FY2025 [rcpt_7f3a9c21]."` | Amount, unit (`USD`), metric (`obligated`), and period (`FY2025`) all match. |
| `unverified` / `metric_mismatch` | `"NASA outlays were $28.77B in FY2025 [rcpt_7f3a9c21]."` | `$28.77B` is the `obligated` total, not `outlay`. |
| `unverified` / `period_mismatch` | `"NASA obligated $28.77B in calendar year 2025 [rcpt_7f3a9c21]."` | The receipt is `FY2025`, not calendar year `2025` (or another year such as `2024`). |
| `unverified` / `value_mismatch` | `"NASA obligated $31.0B in FY2025 [rcpt_7f3a9c21]."` | Cited receipt has `USD` values, but none matches `$31.0B`. |
| `unverified` / `no_receipt` | `"NASA obligated $28.77B in FY2025."` | No cited receipt backs a `USD` value (missing tag or wrong currency). |

In the agent loop (`agent/core.py`), `verify_answer` is mandatory before emitting the final answer. If `all_verified` is `false`, the agent feeds the failed claims back to Gemini for at most one correction pass and re-verifies.

### Sandboxed `compute` on Sandcovery

When an answer requires derived math (sums, percent changes, ratios), the agent calls `compute` with input `receipt_ids` and Python code. Untrusted code is **never** executed locally: `server/tools/compute.py` uploads `inputs.json`, `script.py`, and a wrapper runner to an ephemeral [Sandcovery](https://www.sandcovery.com) sandbox via `server/tools/sandcovery_client.py`. No host environment variables are forwarded, Python sockets are blocked inside the runner, code size is capped at 8 KB, execution times out at 10 s, stdout is capped at 64 KB, and the sandbox is always destroyed in a `finally` block.

### Discovering external tools on Wellknown (suggestion only)

Some questions need data SpendProof does not have, such as "How did US inflation affect NASA's FY2025 budget?". The planner lists that gap in `missing_capabilities`, and after `verify_answer` the agent asks the Wellknown index for MCP servers that might cover it (`resolve_agent` and `check_status` on `https://wellknown.network/mcp`, plus `GET /api/v1/agents/{handle}/tools`). This is a suggestion, not execution: the agent never connects to a third-party server, never calls its tools, and never puts its numbers into the verified answer. The suggestions are appended to the answer text in a separate section labeled "not called, no SpendProof receipt" (and emitted as `tool_discovered` SSE events).

A candidate is suggested only if it passes every filter:

- **Payment:** dropped if its summary, pricing, tool names, descriptions, or input schemas mention `x402`, `price`, `pricing`, or `paid`.
- **Relevance:** dropped if its `resolve_agent` score is below `SPENDPROOF_WELLKNOWN_MIN_SCORE` (default `0.30`) or missing.
- **Hidden text:** dropped unless Wellknown reports `hiddenText.level == "none"` for its current tool list.
- **Liveness:** dropped unless `check_status` returns `live`. SpendProof's own listing is skipped too.

If nothing passes, the answer says "No free, live tool for this was found in the Wellknown index." If Wellknown is down or slow (`SPENDPROOF_WELLKNOWN_TIMEOUT`, default 5 s), the answer is returned without a suggestion section. `WELLKNOWN_API_KEY` is optional and is only ever sent to `https://wellknown.network`. Set `SPENDPROOF_WELLKNOWN_ENABLED=0` to turn discovery off. Code: [agent/wellknown.py](agent/wellknown.py).

## MCP tools and spending metrics

### MCP tools (8)

All tools follow [contracts/tools.md](contracts/tools.md): successes return `{"result": ..., "receipt_ids": [...]}` and errors return `{"error": {"code", "message"}}`.

| Tool | Purpose | Key parameters | Receipts produced |
|---|---|---|---|
| `search_spending` | Find contracts (US) or expenses (BR) matching a keyword in a year | `country`, `query`, `fiscal_year`, `agency?`, `limit?`, `metric?` | 1 source receipt (BR: 1 per page + derived total when multi-page) |
| `agency_summary` | Total spending for one agency (US) or orgao (BR) in a year | `country`, `agency`, `fiscal_year`, `metric?` | 1 source receipt (US includes both `obligated` and `outlay`; BR: 1 per page + derived total) |
| `top_recipients` | Largest recipients (US) or linked entities of an orgao (BR) in a year | `country`, `fiscal_year`, `agency?` (required for BR), `query?`, `limit?`, `metric?` | 1 source receipt (US accepts `obligated` only; BR: 1 source receipt per API page) |
| `convert_currency` | Convert a receipt value between `USD` and `BRL` using BCB PTAX selling rate | `receipt_id`, `value_label`, `to_unit`, `rate?`, `date?` | Derived conversion receipt + `bcb_ptax` source receipt |
| `compute` | Run Python over receipt values in an isolated Sandcovery sandbox | `receipt_ids`, `code` | 1 derived receipt (`source: "sandcovery"`) |
| `get_receipt` | Fetch a stored receipt JSON and its public `/r/{id}` URL | `receipt_id` | `[receipt_id]` |
| `verify_answer` | Verify every monetary and percentage claim in text against receipts | `text`, `receipt_ids?` | `[]` |
| `compare_claims` | Compare two claims about the same spending against official receipts and say which is closer | `claim_a`, `claim_b`, `receipt_ids`, `speaker_a?`, `speaker_b?`, `target_metric?`, `target_period?` | 1 derived receipt (`source: "spendproof"`) |

### Comparing two claims with `compare_claims`

`compare_claims` takes two statements about the same spending (for example, from two speakers in a debate) and the receipts to judge them against. It extracts the number, unit, metric and period of each claim with the same rules as `verify_answer`, picks the official reference value (narrowed by `target_metric` and `target_period` when given), and reports `closer_to_official` (`claim_a`, `claim_b`, `tie`, or `null`), each claim's `diff`, `abs_diff` and `error_pct`, and a `reason` when a claim does not match: `metric_mismatch`, `period_mismatch`, `value_mismatch`, or `no_comparable_value`. When a claim's number matches a different value in the receipts, `matched_other` names that value and the receipt that holds it. The result is backed by one derived receipt that records the reference value and each claim's difference and error percentage.

Real example with NASA, FY2025 (USAspending `agency_summary`, whose receipt holds both totals: obligated US$ 28.77B and outlay US$ 26.82B):

```json
{
  "claim_a": "NASA obligated $28.77B in FY2025",
  "claim_b": "NASA obligated $26.82B in FY2025",
  "receipt_ids": ["<obligated receipt>", "<outlay receipt>"],
  "target_metric": "obligated"
}
```

Claim A matches the official obligated total of US$ 28,773,421,746.59 (0.01% off). Claim B is 6.79% off, and `compare_claims` explains why: US$ 26.82B is NASA's FY2025 outlay (US$ 26,820,529,908.40), not its obligations, so the result is `closer_to_official: "claim_a"` with `reason: "metric_mismatch"` for claim B and `matched_other` pointing to the `NASA total outlays` value.

### Spending metrics by country

Metrics are explicit on every spending value and are never silently swapped across spending stages or countries (requesting an unavailable metric returns `bad_params`):

| Country | Period format | Currency | Metric | Meaning | Default |
|---|---|---|---|---|---|
| US | `FY{year}` (Oct 1 to Sep 30) | `USD` | `obligated` | Binding commitments (contracts signed, grants awarded) | yes |
| US | `FY{year}` (Oct 1 to Sep 30) | `USD` | `outlay` | Cash actually disbursed by the US Treasury (not available in `top_recipients`) | no |
| Brazil | `{year}` (calendar year) | `BRL` | `pago` | Cash paid (`pagamento`) | yes |
| Brazil | `{year}` (calendar year) | `BRL` | `empenhado` | Budget reserved / committed (`empenho`) | no |
| Brazil | `{year}` (calendar year) | `BRL` | `liquidado` | Delivery verified, payment due (`liquidacao`) | no |

## Architecture and sponsor stack

```text
  User
   |
   v
  Web UI (Native.Builder UI via CORS, or bundled static fallback in web/)
   |  POST /ask -> human approves / edits / rejects plan -> POST /approve/{run_id} (SSE)
   v
  Agent Backend (agent/api.py, FastAPI + SSE, port 8080)
   |-- Demo protections: AnswerCache, DemoQuota, browser cookie limit, /health/deep
   |-- Agent Core (agent/core.py) <---> Gemini (google-genai, manual tool loop + model fallback)
   |
   |  MCP over Streamable HTTP (/mcp)
   v
  SpendProof MCP Server (server/main.py, FastMCP, port 8000)
   |-- 8 tools: search_spending, agency_summary, top_recipients,
   |            convert_currency, compute, get_receipt, verify_answer,
   |            compare_claims
   |-- Public pages: /r/{id}, /health, /.well-known/wellknown-verify.txt
   |-- Receipt Store: SQLite (data/receipts.db) + optional raw-bytes HTTP cache
   |
   +--> USAspending.gov API (US federal spending, no key)
   +--> Portal da Transparencia API (BR federal spending, API key)
   +--> Banco Central Olinda PTAX API (BRL/USD FX, no key)
   +--> Sandcovery REST API (ephemeral sandboxes for `compute`)

  Hosted on BoxLite Cloud (1 box, 2 processes via deploy/start.sh)
  Discoverable on Wellknown (verified owner)
```

### Where each sponsor technology fits

| Technology | Role in SpendProof | Code / Config |
|---|---|---|
| **BoxLite** | Hosts both `spendproof-server` (port 8000) and `spendproof-api` (port 8080) in one cloud box with public HTTPS tunnels and persistent SQLite disk storage (`/app/data/receipts.db`). | [deploy/boxlite.sh](deploy/boxlite.sh), [deploy/start.sh](deploy/start.sh) |
| **Sandcovery** | Runs untrusted LLM-generated Python for the `compute` tool inside ephemeral remote boxes (`sandcovery/2x4:cheapest`) with no host env vars, short timeouts, and automatic teardown. | [server/tools/sandcovery_client.py](server/tools/sandcovery_client.py), [server/tools/compute.py](server/tools/compute.py) |
| **Wellknown** | Publishes SpendProof in the public MCP index with domain-based ownership verification served at `/.well-known/wellknown-verify.txt`. The agent also queries the index to suggest free, live external MCP tools for capabilities SpendProof lacks (suggestion only, never executed). | [server/main.py](server/main.py), `WELLKNOWN_VERIFY_TOKEN`, [agent/wellknown.py](agent/wellknown.py), `WELLKNOWN_API_KEY` |
| **Gemini** | Drives structured planning (`json_mode`), manual tool calling (`automatic_function_calling` disabled), and verification self-correction via `google-genai`. Defaults to `gemini-3.5-flash-lite` and automatically falls back across `gemini-3.8-flash`, `gemini-3.7-flash`, `gemini-3.6-flash`, `gemini-3.5-flash`, `gemini-3.1-flash-lite`, `gemma-4-31b-it`, and `gemma-4-26b-a4b-it` on 429/404/5xx with per-minute (60 s) and per-day (600 s) cooldowns. Also supports Vertex AI (`GOOGLE_GENAI_USE_VERTEXAI=true`). | [agent/llm.py](agent/llm.py), [agent/core.py](agent/core.py) |
| **Native.Builder** | Hosts the live [Native.Builder UI](https://6biegq1di8ull55kn3mfm97pq.nativelyai.app) against the FastAPI + SSE contract ([contracts/agent-api.md](contracts/agent-api.md)) with configurable CORS (`SPENDPROOF_CORS_ORIGINS`), alongside the repository's bundled static fallback UI in [web/](web/) served at `/`. | [agent/api.py](agent/api.py), [contracts/agent-api.md](contracts/agent-api.md), [web/index.html](web/index.html) |

## Public demo protections

Implemented in [agent/api.py](agent/api.py), [agent/errors.py](agent/errors.py), [server/adapters/base.py](server/adapters/base.py), and configured in [deploy/boxlite.sh](deploy/boxlite.sh):

- **Verified answer cache (`AnswerCache`):** Normalized questions (lowercased, whitespace-collapsed) answered with `all_verified=true` are cached in memory for `SPENDPROOF_ANSWER_CACHE_TTL` seconds (default 6 h, up to 256 entries). Repeated unedited runs replay the recorded SSE stream and original receipts without calling Gemini or MCP. Disable with `SPENDPROOF_ANSWER_CACHE=0`.
- **Global demo cap (`DemoQuota`):** Caps live Gemini-backed questions across all users (`SPENDPROOF_DEMO_LIMIT_PER_MINUTE=6`, `SPENDPROOF_DEMO_LIMIT_PER_HOUR=40`). Cache hits do not count and still answer immediately even when the cap is full. A cookie-based per-browser limit (`SPENDPROOF_BROWSER_RATE_LIMIT=10`/min per route) acts as an extra guard.
- **Upstream HTTP cache:** Enabled on BoxLite (`SPENDPROOF_HTTP_CACHE=1`, `SPENDPROOF_HTTP_CACHE_TTL=21600`) to cache raw API response bytes on disk, reducing upstream latency and rate-limit load while keeping `response_sha256` identical.
- **Clear quota and timeout errors:** `agent/errors.py` unwraps `anyio` `ExceptionGroup`s so Gemini quota exhaustion (429 / `RESOURCE_EXHAUSTED`) returns HTTP 429 with `Retry-After` on `/ask` or a clean SSE `error` event on `/approve`. Planning times out after `SPENDPROOF_ASK_TIMEOUT` (90 s -> HTTP 504), execution after `SPENDPROOF_RUN_TIMEOUT` (240 s -> SSE `error`), and individual Gemini calls after `GEMINI_TIMEOUT_SECONDS` (60 s).
- **Cached deep health check:** `GET /health/deep` checks MCP (`list_tools`) and Gemini (minimal ping, starting from the first fallback model not in cooldown and reporting which model answered), caches the result for `SPENDPROOF_HEALTH_CACHE_TTL` (300 s) to avoid burning quota, and returns live `demo_quota` counters on every request.

## Running locally and deploying

### Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)

### Local setup (under 5 minutes)

```bash
git clone https://github.com/Edupizzol/agent-stack-48.git
cd agent-stack-48
uv sync
cp .env.example .env
```

Edit `.env` with the keys you want to use (never commit `.env`):

| Variable | Required for | Notes |
|---|---|---|
| `GEMINI_API_KEY` | Agent (`spendproof-api`, `spendproof-agent`) | Not needed if running only the MCP server, or if using Vertex AI (`GOOGLE_GENAI_USE_VERTEXAI=true` + `GOOGLE_CLOUD_PROJECT`). |
| `GEMINI_MODEL` | Optional | Default `gemini-3.5-flash-lite`. Fallbacks configured via `GEMINI_FALLBACK_MODELS`. |
| `PORTAL_TRANSPARENCIA_API_KEY` | Brazil (`country="BR"`) | Free key from Portal da Transparencia (`chave-api-dados`). US and PTAX tools need no key. |
| `SANDCOVERY_API_KEY` | `compute` tool | Required to execute Python in Sandcovery sandboxes (never runs locally). |
| `WELLKNOWN_API_KEY` | Optional | Used only for agent-side Wellknown discovery; sent only to `wellknown.network`. |
| `WELLKNOWN_VERIFY_TOKEN` | Optional | Public token served at `/.well-known/wellknown-verify.txt` for Wellknown ownership proof. |
| `SPENDPROOF_MCP_URL` | Agent | Default `http://localhost:8000/mcp`. |
| `SPENDPROOF_PUBLIC_BASE_URL` | MCP server + Agent | Base URL for `/r/{receipt_id}` links; default `http://localhost:8000`. |

See [.env.example](.env.example) for all optional cache, timeout, rate-limit, and fallback tuning variables.

Start the MCP server in one terminal:

```bash
uv run spendproof-server
# MCP:    http://localhost:8000/mcp
# Health: http://localhost:8000/health
# Pages:  http://localhost:8000/r/{receipt_id}
```

Start the Agent API and built-in Web UI in a second terminal:

```bash
uv run spendproof-api
# UI + API: http://localhost:8080/
# Health:   http://localhost:8080/health and /health/deep
```

Or run the agent directly from the CLI (shows the plan and asks to approve, edit, or reject before calling tools):

```bash
uv run spendproof-agent "How much did NASA obligate in FY2025?"
```

Run the test suite (external integration tests marked `integration` are skipped when keys are absent):

```bash
uv run pytest
```

### Deploying to BoxLite Cloud

[deploy/boxlite.sh](deploy/boxlite.sh) automates deployment using the BoxLite CLI (`boxlite auth login` first), and [deploy/start.sh](deploy/start.sh) supervises both `spendproof-server` (port 8000) and `spendproof-api` (port 8080) inside the box:

```bash
deploy/boxlite.sh create   # 1 vCPU / 1 GiB / 5 GB disk, inbound enabled, auto-stop off
deploy/boxlite.sh urls     # creates 8000 and 8080 HTTPS tunnels, saves to deploy/.urls
deploy/boxlite.sh push     # bundles project files + filtered .env and restarts the box
deploy/boxlite.sh logs     # tails /app/data/start.log on the box
deploy/boxlite.sh backup   # copies /app/data/receipts.db to ./data/backup/
```

Only the secret keys listed in `SECRET_KEYS` inside [deploy/boxlite.sh](deploy/boxlite.sh) are copied to `/app/.env` on the box with mode `0600`. Secrets are never bundled into git or the container image.

### Contracts and reference docs

- [contracts/tools.md](contracts/tools.md) -- MCP tool signatures, error codes, metric semantics, and `verify_answer` rules
- [contracts/receipt.schema.json](contracts/receipt.schema.json) -- JSON Schema for `source` and `derived` receipts (examples in [contracts/examples/](contracts/examples/))
- [contracts/agent-api.md](contracts/agent-api.md) -- Agent core interface and FastAPI HTTP/SSE contract

## Honest limitations

- **Brazil data requires an API key and is rate-limited:** Portal da Transparencia calls require `PORTAL_TRANSPARENCIA_API_KEY`. The adapter throttles requests (`MIN_INTERVAL = 0.7` s, ~85 req/min) to fit the portal's daytime limit and caps multi-page scans at 40 pages.
- **In-memory API state:** Pending runs, `AnswerCache`, `DemoQuota`, browser rate limits, and `/health/deep` cache live in process memory in `agent/api.py` and reset when the API restarts. Receipts themselves persist on disk in SQLite (`SPENDPROOF_DB_PATH`).
- **Sandcovery `compute` requirements and free-tier egress:** `compute` requires `SANDCOVERY_API_KEY` and refuses local execution. `SANDCOVERY_DENY_NETWORK` defaults to `0` because Sandcovery's free Amazon EC2 pool rejects `egress: {"mode": "deny_all"}` with HTTP 422; as defense in depth, no host env vars or secrets enter the sandbox, inputs are public spending values, Python sockets are blocked inside the runner, and timeouts/TTLs are short. Setting `SANDCOVERY_DENY_NETWORK=1` enforces provider-level egress blocking where supported.
- **Upstream data scope:** US `top_recipients` supports `obligated` only (USAspending recipient outlays are award-lifetime totals rather than fiscal-year amounts, so `outlay` returns `bad_params`). US `search_spending` queries contract awards (`A, B, C, D`) and reports award-lifetime totals for contracts with activity in that fiscal year.
- **No client IP forwarding behind BoxLite proxy:** BoxLite's proxy replaces `X-Forwarded-For` with a rotating Google Cloud load-balancer IP, so IP-based rate limiting is disabled on BoxLite (`SPENDPROOF_RATE_LIMIT=0`) in favor of the global Gemini demo cap and per-browser cookie limit.

## Team and license

| Member | Focus |
|---|---|
| Eduardo Jesus Dal Pizzol ([@Edupizzol](https://github.com/Edupizzol)) | Shared contracts, receipt model and SQLite store, data adapters (USAspending, Portal da Transparencia, BCB PTAX), MCP server and `/r/{id}` pages, `verify_answer` (metric and period verification), public demo protections, BoxLite Cloud deploy, Wellknown listing |
| Heitor Ricardo ([@HeitorM50](https://github.com/HeitorM50)) | Gemini agent core and human-in-the-loop approval flow, multi-model fallback and Vertex AI support, Sandcovery `compute` tool, FastAPI + SSE backend, UI (Native.Builder integration and static fallback in `web/`) |

Licensed under the [MIT License](LICENSE).
