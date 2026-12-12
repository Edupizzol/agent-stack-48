# SpendProof

**Public-spending data for AI agents, where every number comes with a receipt.**

Agent Stack 48 — Track 02: Tools & Toolkits for AI Agents (lablab.build, Dec 11–13, 2026).

## The problem

Ask an AI agent how much a government spent on something and it will round, guess, or invent a number with no source. Journalists, fact-checkers and citizens can't trust it or check it.

## The solution

SpendProof is an MCP server that gives agents official public-spending data (US: USAspending.gov, Brazil: Portal da Transparência) and returns a **receipt** for every number:

- source and exact endpoint + parameters
- public link to check the data yourself
- UTC timestamp and SHA-256 of the raw response (proves what the source said at query time)
- for computed numbers (sums, % change, currency conversion): the input receipts + the code, run in an isolated Sandcovery sandbox, so anyone can reproduce it

`verify_answer` closes the loop: it checks an agent's final answer and flags every number that has no matching receipt.

> Agent: "NASA obligated **$1.2B** in AI-related awards in FY2025 [rcpt_7f3a9c21]"
> Anyone opens `/r/rcpt_7f3a9c21` → source, query, raw-response hash, link to USAspending.

## Architecture

```
 User ──► Web UI (Native.Builder)
            │
            ▼
       Agent backend (Python, FastAPI) ── Gemini (planning + tool calls)
            │  plan → human approval → execute → verify_answer
            ▼  MCP (Streamable HTTP)
 ┌──────────────────── SpendProof MCP server (Python) ────────────────────┐
 │ search_spending · agency_summary · top_recipients · convert_currency   │
 │ compute (Sandcovery sandbox) · get_receipt · verify_answer             │
 │ Adapters: USAspending · Portal da Transparência · BCB PTAX (FX)        │
 │ Receipt store (SQLite) · public receipt page /r/{id}                   │
 └────────────────────────────────────────────────────────────────────────┘
   hosted on BoxLite Cloud (public HTTPS) · listed on Wellknown
```

## Stack

| Layer | Tech |
|---|---|
| Language | Python 3.12, managed with `uv` |
| MCP server | official `mcp` Python SDK (FastMCP), Streamable HTTP transport |
| Data | USAspending API (no key), Portal da Transparência API (`chave-api-dados`), BCB PTAX (FX) |
| HTTP / models | `httpx`, `pydantic` v2 |
| Receipt store | SQLite (stdlib `sqlite3`) |
| Agent | Gemini via `google-genai` SDK (function calling) |
| Agent backend | FastAPI + SSE |
| Computed numbers | Sandcovery sandboxes |
| Hosting | BoxLite Cloud (public HTTPS preview) |
| Discovery | Wellknown (publish our MCP; agent discovers extra tools) |
| UI | Native.Builder (fallback: single static HTML page) |
| Tests | `pytest` |

## Repo layout

```
contracts/        receipt.schema.json, tools.md   (shared contract — change only via PR reviewed by both)
server/           MCP server
  adapters/       usaspending.py, transparencia.py, ptax.py
  receipts/       model.py, store.py
  tools/          spending.py, currency.py, compute.py, verify.py
  web/            public receipt page /r/{id}
agent/            Gemini agent + FastAPI backend
web/              UI
tests/
```

## Team

| Owner | Area |
|---|---|
| Eduardo (@Edupizzol) | contracts, receipts, data adapters, MCP server, `verify_answer`, deploy (BoxLite) + Wellknown listing |
| Heitor (@HeitorM50) | Gemini agent, human-approval flow, Sandcovery `compute`, agent backend, UI, Wellknown discovery |

Issues use IDs: `A*` = Eduardo, `B*` = Heitor, `C*` = both. Branch per issue, named after the ID (e.g. `A3-usaspending`). PR to `main`, the other person reviews.

## Timeline (Brasília time, UTC-3)

| Milestone | Target | Goal |
|---|---|---|
| M1 | Sat 21:00 | US question → MCP tool → receipt → agent answer with citation, all local |
| M2 | Sun 02:00 | verify_answer, Brazil adapter, FX, Sandcovery compute, human approval, backend |
| M3 | Sun 06:00 | Deployed on BoxLite, listed on Wellknown, UI working |
| Submit | Sun 09:00 | video, slides, cover, lablab submission (hard deadline 13:00) |

## Live deployment

Hosted on BoxLite Cloud (one box running both processes, public HTTPS):

| What | URL |
|---|---|
| Web UI (agent) | https://8080-d-4e697357326d33447274704d.proxy.boxlite.ai/ |
| MCP endpoint (Streamable HTTP) | https://8000-d-4e697357326d33447274704d.proxy.boxlite.ai/mcp |
| Health + tool list | https://8000-d-4e697357326d33447274704d.proxy.boxlite.ai/health |
| Receipt pages | `https://8000-d-4e697357326d33447274704d.proxy.boxlite.ai/r/{receipt_id}` |
| Wellknown listing (verified owner, liveness) | https://wellknown.network/agents/spendproof |

No API key is needed to connect to the MCP server. Agents can discover it through the [Wellknown](https://wellknown.network) index: `GET https://wellknown.network/api/v1/search?q=spendproof&protocol=mcp`, or the `search_agents` tool of `https://wellknown.network/mcp`.

**MCP Inspector**

```bash
npx @modelcontextprotocol/inspector
```

Choose transport **Streamable HTTP**, URL `https://8000-d-4e697357326d33447274704d.proxy.boxlite.ai/mcp`, then **Connect** and **List Tools**. Try `agency_summary` with `{"country": "US", "agency": "NASA", "fiscal_year": 2025}` and open the returned receipt at `/r/{receipt_id}`.

**Claude Desktop**

Settings → Connectors → **Add custom connector**, and paste the MCP URL above. Or, through the `mcp-remote` bridge (needs Node.js), add this to `claude_desktop_config.json` and restart Claude Desktop:

```json
{
  "mcpServers": {
    "spendproof": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://8000-d-4e697357326d33447274704d.proxy.boxlite.ai/mcp"]
    }
  }
}
```

**Python (MCP SDK)**

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async with streamablehttp_client("https://8000-d-4e697357326d33447274704d.proxy.boxlite.ai/mcp") as (r, w, _):
    async with ClientSession(r, w) as s:
        await s.initialize()
        res = await s.call_tool("agency_summary", {"country": "US", "agency": "NASA", "fiscal_year": 2025})
```

### Deploying

`deploy/boxlite.sh` drives the [BoxLite CLI](https://docs.boxlite.ai/cloud/quickstart) (log in first with `boxlite auth login`). `deploy/start.sh` is the box's main command: it runs `uv sync`, starts `spendproof-server` on port 8000 and `spendproof-api` on port 8080, and restarts either one if it exits.

```bash
deploy/boxlite.sh create   # 1 vCPU / 1 GiB / 5 GB, auto-stop off, inbound on
deploy/boxlite.sh urls     # opens the 8000 and 8080 tunnels, saves them to deploy/.urls
deploy/boxlite.sh push     # uploads the code and the box's .env, then restarts
deploy/boxlite.sh logs     # tail of data/start.log on the box
deploy/boxlite.sh backup   # copies the receipts SQLite to data/backup/
```

`push` builds the box's `/app/.env` from your local `.env`, with only `GEMINI_API_KEY`, `GEMINI_MODEL`, `PORTAL_TRANSPARENCIA_API_KEY` and `SANDCOVERY_API_KEY`. It sets `SPENDPROOF_PUBLIC_BASE_URL` to the public 8000 URL and `SPENDPROOF_MCP_URL` to `http://127.0.0.1:8000/mcp`. Keys never go into the repo or the image. Receipts live in `/app/data/receipts.db` on the box disk: they survive stop, start and restart, but `deploy/boxlite.sh rm` deletes them.

## Environment

Copy `.env.example` to `.env`. Never commit `.env`.

## Running

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env        # then fill in the keys you have
uv run spendproof-server    # MCP at http://localhost:8000/mcp
```

Host and port come from `SPENDPROOF_HOST` (default `0.0.0.0`) and `SPENDPROOF_PORT` (default `8000`).

Check that it is up and which tools are registered:

```bash
curl http://localhost:8000/health
# {"status":"ok","tools":["get_receipt","verify_answer", ...]}
```

Every receipt has a public page at `http://localhost:8000/r/{receipt_id}`.

Connect the MCP Inspector:

```bash
npx @modelcontextprotocol/inspector
```

In the Inspector, choose transport **Streamable HTTP**, URL `http://localhost:8000/mcp`, then **Connect** and **List Tools**.

Tests: `uv run pytest`.
