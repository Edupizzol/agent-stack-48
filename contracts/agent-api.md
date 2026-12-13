# Contrato do lado do agente (B1–B6)

Contrato interno compartilhado pelas tasks do Heitor: o núcleo do agente (`agent/core.py`), o backend HTTP (`agent/api.py`), a UI (Native.Builder e o fallback em `web/`) e o MCP fake (`agent/dev/`).

> O formato do recibo e das tools MCP é do Eduardo (A1) e vive em `contracts/tools.md` e `contracts/receipt.schema.json`, que são a fonte da verdade. Este arquivo cobre só o lado do agente: o núcleo (seção 1), o HTTP/SSE que a UI consome (seção 2) e como o agente liga as duas pontas (seção 3).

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
    missing_capabilities: list[str] = field(default_factory=list)  # opcional (B6): capacidades fora do SpendProof

EventType = Literal[
    "plan_approved", "tool_call", "tool_result", "tool_discovered",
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
    Emite, em ordem: plan_approved, (tool_call, tool_result)*, tool_discovered*,
    answer, verification, done. Em erro: error e depois done.
    Quando ``plan.missing_capabilities`` não está vazio, consulta o Wellknown
    (somente sugestão, sem executar tools externas), emite ``tool_discovered`` e
    anexa a seção ``Suggested external tools (not called, no SpendProof receipt)``
    ao texto final da resposta. Se nenhum candidato passar nos filtros (pagamento,
    hiddenText, live, score >= SPENDPROOF_WELLKNOWN_MIN_SCORE), anexa a linha
    ``No free, live tool for this was found in the Wellknown index.``; se o
    Wellknown falhar, não anexa nada.
    """
```

- `session` é uma `mcp.ClientSession` já inicializada (de `agent/mcp_client.py`).
- `llm` é um objeto fino sobre o `google-genai`, que dá para trocar por um fake nos testes.
- **Rejeitar o plano não chama `execute_plan`.** Nenhuma tool é chamada.

## 2. HTTP (`agent/api.py`, FastAPI)

| Método e rota | Corpo | Resposta |
|---|---|---|
| `GET /health` | — | `{"status": "ok"}` |
| `GET /health/deep` | — | `200`/`503 {"status": "ok"\|"degraded", "mcp": {...}, "gemini": {...}, "checked_at", "cached": bool, "client": {"ip", "source"}, "demo_quota": {"minute"\|"hour": {"limit", "used", "remaining"}}}` |
| `POST /ask` | `{"question": str}` | `200 {"run_id": str, "plan": Plan, "cached": bool}` |
| `POST /approve/{run_id}` | `{"plan": Plan}` (opcional, com o plano editado) | `200 text/event-stream` |
| `POST /reject/{run_id}` | — | `200 {"run_id": str, "status": "rejected"}` |
| `GET /` | — | serve o fallback `web/index.html` |

- Os runs ficam em memória (dict). Um run aprovado ou rejeitado não pode ser aprovado de novo (`409`). Um `run_id` desconhecido dá `404`.
- **Proteções da demo pública (A12):**
  - **Rate limit** por IP em `/ask` e `/approve` (cada rota com seu limite): `SPENDPROOF_RATE_LIMIT` pedidos (padrão 10) por `SPENDPROOF_RATE_WINDOW_SECONDS` (padrão 60). O excedente recebe `429 {"detail": "<mensagem>"}` com `Retry-After`. Atrás de proxy, `SPENDPROOF_TRUSTED_PROXY_HOPS=N` lê o IP real do `X-Forwarded-For` (o N-ésimo a contar da direita); com 0 (padrão) o cabeçalho é ignorado. `SPENDPROOF_RATE_LIMIT=0` desliga o limite por IP.
  - **No box do BoxLite o limite por IP fica desligado** (`deploy/boxlite.sh`): o proxy do BoxLite não repassa o IP do cliente. O `X-Forwarded-For` chega com uma entrada só, o IP de um balanceador do Google Cloud (35.191.0.0/16, diferente a cada pedido), e o IP real não está em nenhum cabeçalho. Nenhum valor de `SPENDPROOF_TRUSTED_PROXY_HOPS` resolve isso. O código fica para outros deploys, onde o proxy repasse o IP.
  - **Teto global da demo** em `/ask`: no máximo `SPENDPROOF_DEMO_LIMIT_PER_MINUTE` (padrão 6) e `SPENDPROOF_DEMO_LIMIT_PER_HOUR` (padrão 40) perguntas que chamam o Gemini, somando todos os usuários; 0 desliga a janela. Cache hit não conta e responde mesmo com o teto estourado. Um `/approve` com plano editado de um run do cache também conta. O excedente recebe `429 {"detail": "A demo está com muita procura agora; tente em 1 minuto. Perguntas de exemplo continuam respondendo na hora."}` com `Retry-After` (quando é a janela de 1 h que estourou, a mensagem diz quantos minutos faltam). O `/health/deep` mostra o uso (`demo_quota`), calculado por requisição, fora do cache.
  - **Limite por navegador** em `/ask` e `/approve` (cada rota com o seu): `SPENDPROOF_BROWSER_RATE_LIMIT` pedidos por minuto (padrão 10), pela chave do cookie `spendproof_browser` (HttpOnly, SameSite=Lax), criado no primeiro `/ask`. É fácil de burlar (basta apagar o cookie); é só uma camada extra.
  - **Cota do Gemini esgotada** (429/`RESOURCE_EXHAUSTED`, mesmo dentro de `ExceptionGroup`): `/ask` devolve `429 {"detail": "A demo atingiu o limite de uso do modelo; tente em alguns minutos."}`; no `/approve` o evento `error` leva a mesma mensagem.
  - **Timeout:** planejamento até `SPENDPROOF_ASK_TIMEOUT` s (padrão 90; estourou → `504`), execução até `SPENDPROOF_RUN_TIMEOUT` s (padrão 240; estourou → evento `error` + `done`). Chamadas ao Gemini até `GEMINI_TIMEOUT_SECONDS` (60); às APIs públicas, timeout com uma nova tentativa e mensagem amigável na tool.
  - **Cache de respostas:** pergunta normalizada (minúsculas, espaços colapsados) já respondida com `all_verified=true` nas últimas `SPENDPROOF_ANSWER_CACHE_TTL` s (padrão 6 h) volta do cache: `/ask` não chama o Gemini nem o MCP (`"cached": true`), e o `/approve` sem edição reemite os mesmos eventos, com os mesmos recibos e `answer.cached = true` (+ `cached_at`). Com plano editado, executa normalmente. Desligue com `SPENDPROOF_ANSWER_CACHE=0`.
  - **`/health/deep`** chama o MCP (`list_tools`) e o Gemini (1 pedido mínimo) e guarda o resultado por `SPENDPROOF_HEALTH_CACHE_TTL` s (padrão 300), para não gastar cota a cada chamada.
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
| `plan_approved` | `{"run_id", "edited": bool}` (+ `"cached": true` quando reemitido do cache) |
| `tool_call` | `{"step": int, "tool": str, "args": {...}}` |
| `tool_result` | `{"step": int, "tool": str, "receipt_ids": [str], "summary": str}` |
| `tool_discovered` | *(opcional, B6)* `{"handle": str, "status": str, "wellknown_url": str, "tools": [str]}` — servidor MCP externo sugerido via Wellknown (não executado; UIs que não tratam o evento podem ignorá-lo, pois a sugestão também aparece no texto de `answer`) |
| `answer` | `{"text": str, "receipt_ids": [str], "receipt_base_url": str, "cached": bool}` (+ `cached_at` quando `cached`) |
| `verification` | `{"all_verified": bool, "items": [VerifyItem]}` |
| `error` | `{"message": str}` |
| `done` | `{"status": "ok" \| "error"}` |

- `VerifyItem` = `{"text_span", "value", "currency", "metric", "status": "verified"|"unverified", "receipt_id", "reason"}`. O `reason` vale `null` ou um de `metric_mismatch`, `period_mismatch`, `value_mismatch`, `no_receipt` (nessa ordem de prioridade, como no `verify_answer`).
- A página de um recibo é `{receipt_base_url}/r/{receipt_id}`, servida pelo MCP server (A4). O `receipt_base_url` vem de `SPENDPROOF_PUBLIC_BASE_URL`.

### O que a UI faz com isso

1. Mostra o plano (passos com `why` + `assumptions`) e oferece **aprovar / editar args / rejeitar**.
2. Durante o stream, mostra cada `tool_call` e `tool_result`.
3. Renderiza o `answer.text` trocando cada `[rcpt_xxxxxxxx]` por um link para `/r/{id}`.
4. Coloca um selo por número: verde `verified` ou vermelho `unverified` (com o `reason`), a partir de `verification.items`.

## 3. Tools MCP e recibo: contrato oficial

As tools e o recibo seguem **`contracts/tools.md`** e **`contracts/receipt.schema.json`** (do Eduardo). Esta seção não os repete. O que o agente faz com eles:

- **Respostas.** Sucesso é `{"result": {...}, "receipt_ids": [...]}`: o agente desembrulha o `result` e lê os `receipt_ids` do nível de cima. Erro é `{"error": {"code", "message"}}` (`not_found`, `bad_params`, `upstream_error`, `rate_limited`, `unverifiable`): vira um `tool_result` com `summary` `"erro: <code>: <message>"` e sem `receipt_ids`, e o modelo recebe o erro como erro. Um `isError` do próprio MCP (argumentos inválidos, exceção) é tratado do mesmo jeito.
- **Claims -> `VerifyItem`.** O `verify_answer` devolve `{"result": {"claims", "all_verified"}}`. Cada claim vira um `VerifyItem` do evento `verification` (a seção 2 não muda): `value` ← `amount`, `currency` ← `unit`, `metric` ← `claim.metric` ou `null`, `status` e `receipt_id` iguais. O `reason` é `claim.reason` (se for um dos três valores da seção 2); sem ele, um item `unverified` com `receipt_id` nulo vira `no_receipt`, e os demais `unverified` viram `value_mismatch`. Item `verified` tem `reason: null`.
- **`metric` é opcional em todo lugar** e já faz parte do contrato oficial (A9, #51): parâmetro `metric` em `agency_summary`, `search_spending` e `top_recipients` (EUA: `obligated` padrão e `outlay`; Brasil: `pago` padrão, `empenhado` e `liquidado`), `metric` opcional nos `values` do recibo e nas `claims`, e `agency_summary` devolvendo `amount` + `metric` (com o alias `<métrica>_amount`, que o `tools_bridge` também lê). Se uma tool não trouxer `metric`, o agente funciona sem e diz a métrica pelo nome do campo; o tipo de ano vem do `period` (`"FY2025"` = ano fiscal; `"2025"` = ano civil).
- **MCP fake** (`agent/dev/fake_server.py`): implementa o contrato oficial **mais** a extensão `metric` (padrão `obligated` nos EUA e `pago` no Brasil). O schema do recibo ainda não aceita `metric` nos values; por isso o fake guarda a métrica de cada recibo à parte e a põe nos resultados das tools e nas claims.

## 4. Variáveis de ambiente usadas pelo agente

`GEMINI_API_KEY`, `GEMINI_MODEL`, `SPENDPROOF_MCP_URL`, `SPENDPROOF_PUBLIC_BASE_URL`, `SPENDPROOF_CORS_ORIGINS`, `SANDCOVERY_API_KEY` (B3), `WELLKNOWN_API_KEY` (B6, enviada apenas para `wellknown.network`), `SPENDPROOF_WELLKNOWN_TIMEOUT` (padrão `5` s), `SPENDPROOF_WELLKNOWN_MIN_SCORE` (padrão `0.30`) e `SPENDPROOF_WELLKNOWN_ENABLED` (padrão `1`).

O MCP fake (`agent/dev/fake_server.py`) sobe em `http://localhost:8001/mcp` e serve recibos fixos que validam contra `contracts/receipt.schema.json`.
