# Contrato do lado do agente (B1–B6)

Contrato interno compartilhado pelas tasks do Heitor: o núcleo do agente (`agent/core.py`), o backend HTTP (`agent/api.py`), a UI (Native.Builder e o fallback em `web/`) e o MCP fake (`agent/dev/`).

> **Provisório.** O formato do recibo e das tools MCP é do Eduardo (issue #1, A1). Este arquivo copia o que está na issue até a A1 sair. Quando sair, `contracts/receipt.schema.json` e `contracts/tools.md` passam a valer sobre a seção 3 daqui.

Regra de ouro: **todo número que o agente afirma tem recibo**, e é citado como `[rcpt_xxxxxxxx]` logo depois do número. Sempre com a **métrica** (`obligated`, `outlay`, `empenhado`, `liquidado`, `pago`) e o **tipo de ano** (`fiscal_year` ou `calendar_year`) explícitos.

---

## 1. Núcleo do agente (`agent/core.py`)

```python
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Literal

@dataclass
class PlanStep:
    tool: str               # nome da tool MCP (ex.: "search_spending")
    args: dict[str, Any]    # argumentos exatamente como vão para o MCP
    why: str                # 1 frase, mostrada ao humano

@dataclass
class Plan:
    run_id: str             # "run_" + 8 hex
    question: str
    steps: list[PlanStep]
    assumptions: list[str]  # ex.: "Interpretei 'spent' como outlay (pago), FY2025"

EventType = Literal[
    "plan_approved", "tool_call", "tool_result",
    "answer", "verification", "error", "done",
]

@dataclass
class AgentEvent:
    type: EventType
    data: dict[str, Any] = field(default_factory=dict)

async def plan_question(question: str, *, session, llm) -> Plan:
    """Pede ao Gemini um plano estruturado (JSON). NÃO chama nenhuma tool MCP."""

async def execute_plan(plan: Plan, *, session, llm, max_steps: int = 8) -> AsyncIterator[AgentEvent]:
    """Executa um plano aprovado (possivelmente editado pelo humano).

    Loop manual de tool calling (D1): o Gemini pode chamar tools além das do
    plano só para completar a resposta, até max_steps. Antes de responder,
    sempre chama verify_answer; se houver item unverified, remove ou corrige
    o número e verifica de novo (no máximo 1 nova tentativa).
    Emite, em ordem: plan_approved, (tool_call, tool_result)*, answer,
    verification, done. Em erro: error e depois done.
    """
```

- `session` é uma `mcp.ClientSession` já inicializada (de `agent/mcp_client.py`).
- `llm` é um objeto fino sobre o `google-genai`, que dá para trocar por um fake nos testes.
- **Rejeitar o plano não chama `execute_plan`.** Nenhuma tool é chamada.

## 2. HTTP (`agent/api.py`, FastAPI)

| Método e rota | Corpo | Resposta |
|---|---|---|
| `GET /health` | — | `{"status": "ok"}` |
| `POST /ask` | `{"question": str}` | `200 {"run_id": str, "plan": Plan}` |
| `POST /approve/{run_id}` | `{"plan": Plan}` (opcional, com o plano editado) | `200 text/event-stream` |
| `POST /reject/{run_id}` | — | `200 {"run_id": str, "status": "rejected"}` |
| `GET /` | — | serve o fallback `web/index.html` |

- Os runs ficam em memória (dict). Um run aprovado ou rejeitado não pode ser aprovado de novo (`409`). Um `run_id` desconhecido dá `404`.
- **CORS** liberado para as origens em `SPENDPROOF_CORS_ORIGINS` (lista separada por vírgula; o padrão é `*`), por causa do Native.Builder (D3).
- **SSE:** cada `AgentEvent` vira

  ```
  event: <type>
  data: <json de data>

  ```

  O stream fecha depois de `done`.

### `data` de cada evento

| Evento | `data` |
|---|---|
| `plan_approved` | `{"run_id", "edited": bool}` |
| `tool_call` | `{"step": int, "tool": str, "args": {...}}` |
| `tool_result` | `{"step": int, "tool": str, "receipt_ids": [str], "summary": str}` |
| `answer` | `{"text": str, "receipt_ids": [str], "receipt_base_url": str}` |
| `verification` | `{"all_verified": bool, "items": [VerifyItem]}` |
| `error` | `{"message": str}` |
| `done` | `{"status": "ok" \| "error"}` |

- `VerifyItem` = `{"text_span", "value", "currency", "metric", "status": "verified"|"unverified", "receipt_id", "reason"}`. O `reason` vale `null` ou um de `no_receipt`, `value_mismatch`, `metric_mismatch`.
- A página de um recibo é `{receipt_base_url}/r/{receipt_id}`, servida pelo MCP server (A4). O `receipt_base_url` vem de `SPENDPROOF_PUBLIC_BASE_URL`.

### O que a UI faz com isso

1. Mostra o plano (passos com `why` + `assumptions`) e oferece **aprovar / editar args / rejeitar**.
2. Durante o stream, mostra cada `tool_call` e `tool_result`.
3. Renderiza o `answer.text` trocando cada `[rcpt_xxxxxxxx]` por um link para `/r/{id}`.
4. Coloca um selo por número: verde `verified` ou vermelho `unverified` (com o `reason`), a partir de `verification.items`.

## 3. Provisório: recibo e tools MCP (copiado da issue #1)

### Recibo

```json
{
  "id": "rcpt_7f3a9c21",
  "kind": "source",
  "source": "usaspending",
  "method": "POST",
  "endpoint": "/api/v2/search/spending_by_category/awarding_agency/",
  "params": {"...": "..."},
  "request_url": "https://api.usaspending.gov/api/v2/...",
  "public_url": "https://www.usaspending.gov/agency/...",
  "retrieved_at": "2026-12-12T20:00:00Z",
  "response_sha256": "…",
  "excerpt": {"...": "..."},
  "values": [
    {"label": "NASA total obligations", "amount": 25384000000.0, "currency": "USD",
     "metric": "obligated", "period": {"type": "fiscal_year", "value": 2025}}
  ],
  "derived": null
}
```

- `kind`: `source` ou `derived`. `source`: `usaspending`, `portal_transparencia`, `bcb_ptax` ou `sandcovery`.
- Um recibo `derived` traz `derived = {"inputs": [ids], "code": str, "stdout_sha256": str}`.

### Tools MCP

Toda tool que devolve número também devolve `receipt_ids`.

| Tool | Argumentos | Retorno |
|---|---|---|
| `search_spending` | `source`, `agency`, `metric`, `period: {type, value}`, `category?` | `{values: [...], receipt_ids}` |
| `agency_summary` | `source`, `agency`, `metric`, `period` | `{values: [...], receipt_ids}` |
| `top_recipients` | `source`, `agency`, `metric`, `period`, `limit=5` | `{values: [...], receipt_ids}` |
| `convert_currency` | `amount`, `from`, `to`, `date` | `{value, receipt_ids}` (recibo `derived` + `bcb_ptax`) |
| `compute` | `receipt_ids`, `code` | `{result, stdout, receipt_ids}` (recibo `derived`, B3) |
| `get_receipt` | `id` | recibo completo |
| `verify_answer` | `text`, `receipt_ids?` | `{items: [VerifyItem], all_verified}` |

- Uma métrica que não existe na fonte dá **erro claro**, nunca troca silenciosa.
- O `verify_answer` só aceita um número se o valor do recibo tiver a **mesma métrica**.

## 4. Variáveis de ambiente usadas pelo agente

`GEMINI_API_KEY`, `GEMINI_MODEL`, `SPENDPROOF_MCP_URL`, `SPENDPROOF_PUBLIC_BASE_URL`, `SPENDPROOF_CORS_ORIGINS`, `SANDCOVERY_API_KEY` (B3) e `WELLKNOWN_API_KEY` (B6).

O MCP fake (`agent/dev/fake_server.py`) sobe em `http://localhost:8001/mcp` e serve recibos fixos neste formato.
