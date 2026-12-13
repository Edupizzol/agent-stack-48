"""Backend HTTP + SSE do agente SpendProof.

Implementa a seção 2 de ``contracts/agent-api.md``:
- ``GET /health``
- ``POST /ask`` -> devolve ``{run_id, plan}`` sem chamar tools MCP
- ``POST /approve/{run_id}`` -> valida plano editado (se houver) e transmite ``AgentEvent`` via SSE
- ``POST /reject/{run_id}`` -> cancela o run sem chamar tools
- ``GET /`` -> serve a UI fallback (``web/``)

Proteções da demo pública (A12, #38 e #39):
- ``GET /health/deep`` -> confere MCP e Gemini, com o resultado em cache por alguns minutos
- rate limit por IP em ``/ask`` e ``/approve`` (429 com mensagem em JSON)
- timeout do planejamento e da execução, com mensagem amigável
- cota do Gemini esgotada -> 429 com mensagem limpa (``/ask``) ou evento ``error`` limpo (``/approve``)
- cache de respostas completas e verificadas: pergunta repetida não chama o Gemini
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import Body, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from agent.core import (
    VERIFY_TOOL,
    AgentEvent,
    Plan,
    PlanError,
    execute_plan,
    plan_from_dict,
    plan_question,
    plan_to_dict,
)
from agent.errors import QUOTA_MESSAGE, TIMEOUT_MESSAGE, classify, friendly_message, is_quota_text
from agent.llm import LLM, GeminiLLM, Message
from agent.mcp_client import connect

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

log = logging.getLogger("spendproof.api")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Rate limit por IP
# ---------------------------------------------------------------------------


def client_ip(request: Request, trusted_hops: int) -> tuple[str, str]:
    """IP do cliente e de onde ele veio (``"x-forwarded-for"`` ou ``"peer"``).

    Atrás do proxy do BoxLite a conexão chega do proxy, e o IP real vem em
    ``X-Forwarded-For``. Cada proxy confiável *acrescenta* o IP que viu à direita;
    o que está à esquerda pode ter sido escrito pelo próprio cliente. Por isso,
    com ``trusted_hops`` proxies na frente, o IP real é o ``trusted_hops``-ésimo a
    contar da direita. Com 0 (padrão, sem proxy) o cabeçalho é ignorado, senão
    qualquer um burlaria o limite mandando um ``X-Forwarded-For`` inventado.
    """
    peer = request.client.host if request.client else "unknown"
    if trusted_hops <= 0:
        return peer, "peer"
    parts = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
    if not parts:
        return peer, "peer"
    return parts[max(len(parts) - trusted_hops, 0)], "x-forwarded-for"


class RateLimiter:
    """Janela deslizante em memória: no máximo ``limit`` pedidos por ``window`` s por chave."""

    def __init__(self, limit: int, window: float, *, clock: Any = time.monotonic) -> None:
        self.limit = limit
        self.window = window
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}

    def hit(self, key: str) -> float | None:
        """Registra um pedido. Devolve ``None`` se passou, ou os segundos até liberar."""
        if self.limit <= 0:
            return None
        now = self._clock()
        bucket = self._hits.setdefault(key, deque())
        while bucket and bucket[0] <= now - self.window:
            bucket.popleft()
        if len(bucket) >= self.limit:
            return max(bucket[0] + self.window - now, 0.0)
        bucket.append(now)
        if len(self._hits) > 10_000:  # não deixa a memória crescer com IPs antigos
            self._prune(now)
        return None

    def _prune(self, now: float) -> None:
        for key in [k for k, b in self._hits.items() if not b or b[-1] <= now - self.window]:
            del self._hits[key]


class DemoQuota:
    """Teto global da demo: perguntas que chamam o Gemini, somadas de todos os usuários.

    Existe porque atrás do proxy do BoxLite o IP do cliente não chega ao box (o
    ``X-Forwarded-For`` é reescrito só com o IP do balanceador do Google), então um
    limite por IP não separa as pessoas. O que este teto protege é a cota do Gemini.
    Cada janela é ``(nome, limite, segundos)``; limite <= 0 desliga aquela janela.
    """

    def __init__(self, windows: list[tuple[str, int, float]], *, clock: Any = time.monotonic) -> None:
        self.windows = [(name, limit, seconds) for name, limit, seconds in windows]
        self._clock = clock
        self._hits: deque[float] = deque()
        self._longest = max((seconds for _, limit, seconds in self.windows if limit > 0), default=0.0)

    def _used(self, now: float, seconds: float) -> list[float]:
        return [t for t in self._hits if t > now - seconds]

    def acquire(self) -> float | None:
        """Conta uma pergunta. Devolve ``None`` se passou, ou os segundos até liberar."""
        now = self._clock()
        while self._hits and self._hits[0] <= now - self._longest:
            self._hits.popleft()
        wait = 0.0
        for _name, limit, seconds in self.windows:
            if limit <= 0:
                continue
            used = self._used(now, seconds)
            if len(used) >= limit:
                wait = max(wait, used[len(used) - limit] + seconds - now)
        if wait > 0:
            return wait
        self._hits.append(now)
        return None

    def status(self) -> dict[str, dict[str, int | None]]:
        now = self._clock()
        out: dict[str, dict[str, int | None]] = {}
        for name, limit, seconds in self.windows:
            used = len(self._used(now, seconds))
            out[name] = {
                "limit": limit if limit > 0 else None,
                "used": used,
                "remaining": max(limit - used, 0) if limit > 0 else None,
            }
        return out


BROWSER_COOKIE = "spendproof_browser"


def demo_busy_message(wait: float) -> str:
    minutes = max(math.ceil(wait / 60), 1)
    when = "1 minuto" if minutes == 1 else f"{minutes} minutos"
    return (
        f"A demo está com muita procura agora; tente em {when}. "
        "Perguntas de exemplo continuam respondendo na hora."
    )


# ---------------------------------------------------------------------------
# Cache de respostas completas (#38, item 8)
# ---------------------------------------------------------------------------


def normalize_question(question: str) -> str:
    return " ".join(question.lower().split())


@dataclass
class CachedAnswer:
    plan: dict[str, Any]  # plano original (steps + assumptions)
    events: list[tuple[str, dict[str, Any]]]  # tool_call/tool_result/answer/verification
    valid_tools: set[str] | None
    created: float  # time.monotonic()
    created_at: str  # ISO, para a UI


class AnswerCache:
    """Respostas verificadas (``all_verified``) por pergunta normalizada, com TTL."""

    def __init__(self, ttl: float, *, max_entries: int = 256, clock: Any = time.monotonic) -> None:
        self.ttl = ttl
        self.max_entries = max_entries
        self._clock = clock
        self._items: OrderedDict[str, CachedAnswer] = OrderedDict()

    def get(self, question: str) -> CachedAnswer | None:
        key = normalize_question(question)
        entry = self._items.get(key)
        if entry is None:
            return None
        if self.ttl > 0 and self._clock() - entry.created > self.ttl:
            del self._items[key]
            return None
        return entry

    def put(
        self,
        question: str,
        plan: dict[str, Any],
        events: list[tuple[str, dict[str, Any]]],
        valid_tools: set[str] | None,
    ) -> None:
        key = normalize_question(question)
        self._items.pop(key, None)
        cached_plan: dict[str, Any] = {"steps": plan["steps"], "assumptions": plan["assumptions"]}
        if plan.get("missing_capabilities"):
            cached_plan["missing_capabilities"] = list(plan["missing_capabilities"])
        self._items[key] = CachedAnswer(
            plan=cached_plan,
            events=events,
            valid_tools=valid_tools,
            created=self._clock(),
            created_at=_now_iso(),
        )
        while len(self._items) > self.max_entries:
            self._items.popitem(last=False)


# ---------------------------------------------------------------------------
# Healthcheck profundo (#39, item 4)
# ---------------------------------------------------------------------------


@dataclass
class HealthCache:
    ttl: float
    result: dict[str, Any] | None = None
    checked: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


async def check_mcp(timeout: float) -> dict[str, Any]:
    started = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            async with connect() as session:
                tools = (await session.list_tools()).tools
        return {"ok": True, "tools": len(tools), "latency_ms": int((time.monotonic() - started) * 1000)}
    except BaseException as exc:  # noqa: BLE001 - ExceptionGroup do anyio incluso
        if isinstance(exc, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
            raise
        return {"ok": False, "detail": friendly_message(exc)}


async def check_gemini(timeout: float) -> dict[str, Any]:
    """Uma chamada mínima ao modelo. Gasta 1 pedido de cota; por isso o resultado fica em cache.

    O ping começa pelo primeiro modelo da fila que não está em descanso (o mesmo que
    uma pergunta usaria agora), não sempre pelo principal, e diz qual modelo respondeu.
    """
    started = time.monotonic()
    queue: dict[str, Any] = {}
    try:
        llm = make_llm()
        if hasattr(llm, "next_model"):
            queue = {"tried_first": llm.next_model(), "cooling_down": llm.cooling_down()}
        async with asyncio.timeout(timeout):
            await llm.generate([Message("user", text="ping")], None, "Responda apenas: ok")
        return {
            "ok": True,
            "model": getattr(llm, "last_model", None),
            **queue,
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:
        kind = classify(exc)
        out: dict[str, Any] = {"ok": False, "detail": friendly_message(exc), **queue}
        if kind:
            out["reason"] = kind
        return out

RunStatus = Literal["pending", "approved", "rejected"]


@dataclass
class RunRecord:
    plan: Plan
    status: RunStatus = "pending"
    valid_tools: set[str] | None = None
    cached: CachedAnswer | None = None  # resposta pronta, quando a pergunta veio do cache


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1)


class PlanStepPayload(BaseModel):
    tool: str = Field(..., min_length=1)
    args: dict[str, Any] = Field(default_factory=dict)
    why: str = ""


class PlanPayload(BaseModel):
    run_id: str | None = None
    question: str | None = None
    steps: list[PlanStepPayload] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    missing_capabilities: list[str] | None = None


class ApproveRequest(BaseModel):
    plan: PlanPayload | None = None


def make_llm() -> LLM:
    """Fábrica do cliente LLM (trocável por fake nos testes)."""
    return GeminiLLM()


def _parse_cors_origins(raw: str | None = None) -> list[str]:
    value = os.environ.get("SPENDPROOF_CORS_ORIGINS", "*") if raw is None else raw
    origins = [origin.strip() for origin in value.split(",") if origin.strip()]
    return origins or ["*"]


def _format_sse(event: AgentEvent) -> str:
    payload = json.dumps(event.data, ensure_ascii=False, default=str)
    return f"event: {event.type}\ndata: {payload}\n\n"


async def _fetch_valid_tools(session: Any) -> set[str] | None:
    if session is None or not hasattr(session, "list_tools"):
        return None
    result = await session.list_tools()
    tools = getattr(result, "tools", None)
    if tools is None:
        return None
    return {t.name for t in tools} - {VERIFY_TOOL}


def _sse_response(stream: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


async def _aclose_quietly(agen: Any) -> None:
    try:
        await agen.aclose()
    except BaseException:  # noqa: BLE001 - já cancelado/fechado
        pass


async def _replay_cached(plan: Plan, cached: CachedAnswer) -> AsyncIterator[str]:
    """Reemite os eventos de uma resposta verificada, com os mesmos recibos."""
    yield _format_sse(AgentEvent("plan_approved", {"run_id": plan.run_id, "edited": False, "cached": True}))
    for type_, data in cached.events:
        if type_ == "answer":
            data = {**data, "cached": True, "cached_at": cached.created_at}
        yield _format_sse(AgentEvent(type_, data))  # type: ignore[arg-type]
    yield _format_sse(AgentEvent("done", {"status": "ok"}))


def _validate_edited_plan(payload: PlanPayload, run: RunRecord) -> Plan:
    raw = payload.model_dump()
    if payload.missing_capabilities is None:
        raw["missing_capabilities"] = list(run.plan.missing_capabilities)
    for idx, step in enumerate(raw["steps"], start=1):
        try:
            json.dumps(step["args"], allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Passo {idx}: 'args' não é JSON válido ({exc}).",
            ) from exc

    question = (payload.question or "").strip() or run.plan.question
    try:
        return plan_from_dict(
            raw,
            run_id=run.plan.run_id,
            question=question,
            valid_tools=run.valid_tools,
        )
    except PlanError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def create_app(*, cors_origins: str | None = None, web_dir: Path | None = None) -> FastAPI:
    """Cria a aplicação FastAPI do SpendProof."""
    application = FastAPI(title="SpendProof Agent API")

    raw_cors = os.environ.get("SPENDPROOF_CORS_ORIGINS", "*") if cors_origins is None else cors_origins
    # "off": quem cuida de CORS é o proxy na frente (o BoxLite já devolve
    # Access-Control-Allow-Origin). Se a app também mandar, a resposta sai com o
    # cabeçalho duplicado e o navegador recusa ("Failed to fetch").
    if raw_cors.strip().lower() != "off":
        application.add_middleware(
            CORSMiddleware,
            allow_origins=_parse_cors_origins(raw_cors),
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    runs: dict[str, RunRecord] = {}
    application.state.runs = runs

    rate_limit = int(_env_float("SPENDPROOF_RATE_LIMIT", 10))
    rate_window = _env_float("SPENDPROOF_RATE_WINDOW_SECONDS", 60)
    trusted_hops = int(_env_float("SPENDPROOF_TRUSTED_PROXY_HOPS", 0))
    ask_timeout = _env_float("SPENDPROOF_ASK_TIMEOUT", 90)
    run_timeout = _env_float("SPENDPROOF_RUN_TIMEOUT", 240)
    # Um limite por rota: uma pergunta normal usa 1 /ask + 1 /approve.
    limiters = {
        "ask": RateLimiter(rate_limit, rate_window),
        "approve": RateLimiter(rate_limit, rate_window),
    }
    application.state.limiters = limiters
    browser_limiters = {
        route: RateLimiter(int(_env_float("SPENDPROOF_BROWSER_RATE_LIMIT", 10)), 60)
        for route in ("ask", "approve")
    }
    application.state.browser_limiters = browser_limiters
    demo_quota = DemoQuota(
        [
            ("minute", int(_env_float("SPENDPROOF_DEMO_LIMIT_PER_MINUTE", 6)), 60),
            ("hour", int(_env_float("SPENDPROOF_DEMO_LIMIT_PER_HOUR", 40)), 3600),
        ]
    )
    application.state.demo_quota = demo_quota
    answer_cache = (
        AnswerCache(_env_float("SPENDPROOF_ANSWER_CACHE_TTL", 6 * 3600))
        if _env_flag("SPENDPROOF_ANSWER_CACHE", True)
        else None
    )
    application.state.answer_cache = answer_cache
    health_cache = HealthCache(ttl=_env_float("SPENDPROOF_HEALTH_CACHE_TTL", 300))
    health_timeout = _env_float("SPENDPROOF_HEALTH_TIMEOUT", 20)

    def enforce_rate_limit(request: Request, route: str) -> None:
        ip, _source = client_ip(request, trusted_hops)
        wait = limiters[route].hit(ip)
        if wait is None:
            return
        retry = max(int(wait + 0.999), 1)
        log.warning("rate limit: %s em /%s (tente em %ss)", ip, route, retry)
        raise HTTPException(
            status_code=429,
            detail=(
                f"Muitos pedidos deste endereço: o limite é {limiters[route].limit} por "
                f"{rate_window:g} s em /{route}. Tente de novo em {retry} s."
            ),
            headers={"Retry-After": str(retry)},
        )

    def enforce_browser_limit(request: Request, route: str) -> str | None:
        """Limite por navegador (cookie). Fácil de burlar; é só uma camada extra.

        Devolve o id novo quando o navegador ainda não tinha cookie, para a rota gravá-lo.
        """
        browser = request.cookies.get(BROWSER_COOKIE)
        new_id = None
        if not browser or len(browser) > 64:
            browser = new_id = os.urandom(12).hex()
        wait = browser_limiters[route].hit(browser)
        if wait is not None:
            retry = max(int(wait + 0.999), 1)
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Muitos pedidos deste navegador: o limite é {browser_limiters[route].limit} por "
                    f"minuto em /{route}. Tente de novo em {retry} s."
                ),
                headers={"Retry-After": str(retry)},
            )
        return new_id

    def set_browser_cookie(response: Response, request: Request, browser: str | None) -> None:
        if browser is None:
            return
        secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        response.set_cookie(
            BROWSER_COOKIE, browser, max_age=30 * 24 * 3600, httponly=True, samesite="lax", secure=secure
        )

    def enforce_demo_quota() -> None:
        """Teto global: chamado só quando a pergunta vai mesmo ao Gemini (cache hit não conta)."""
        wait = demo_quota.acquire()
        if wait is None:
            return
        log.warning("teto global da demo atingido (tente em %.0fs)", wait)
        raise HTTPException(
            status_code=429,
            detail=demo_busy_message(wait),
            headers={"Retry-After": str(max(int(wait + 0.999), 1))},
        )

    @application.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/health/deep")
    async def health_deep(request: Request) -> JSONResponse:
        """MCP e Gemini respondem? O resultado fica em cache para não gastar cota a cada chamada."""
        async with health_cache.lock:
            now = time.monotonic()
            cached = health_cache.result is not None and now - health_cache.checked < health_cache.ttl
            if not cached:
                mcp, gemini = await asyncio.gather(check_mcp(health_timeout), check_gemini(health_timeout))
                health_cache.result = {
                    "status": "ok" if mcp["ok"] and gemini["ok"] else "degraded",
                    "mcp": mcp,
                    "gemini": gemini,
                    "checked_at": _now_iso(),
                }
                health_cache.checked = now
            result = dict(health_cache.result or {})
        ip, source = client_ip(request, trusted_hops)
        result["cached"] = cached
        result["cache_ttl_seconds"] = health_cache.ttl
        # Mostra a quem pergunta o IP que o rate limit enxerga (para conferir o proxy).
        result["client"] = {"ip": ip, "source": source}
        # Por requisição, fora do cache: quanto do teto global já foi usado.
        result["demo_quota"] = demo_quota.status()
        return JSONResponse(result, status_code=200 if result.get("status") == "ok" else 503)

    @application.post("/ask")
    async def ask(body: AskRequest, request: Request, response: Response) -> dict[str, Any]:
        enforce_rate_limit(request, "ask")
        new_browser = enforce_browser_limit(request, "ask")
        set_browser_cookie(response, request, new_browser)
        question = body.question.strip()
        if not question:
            raise HTTPException(status_code=422, detail="Pergunta vazia.")

        hit = answer_cache.get(question) if answer_cache is not None else None
        if hit is not None:
            # Mesma pergunta já respondida e verificada: nem MCP nem Gemini.
            plan = plan_from_dict(hit.plan, run_id="run_" + os.urandom(4).hex(), question=question)
            runs[plan.run_id] = RunRecord(plan=plan, status="pending", valid_tools=hit.valid_tools, cached=hit)
            return {"run_id": plan.run_id, "plan": plan_to_dict(plan), "cached": True}

        enforce_demo_quota()
        try:
            llm = make_llm()
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        try:
            async with asyncio.timeout(ask_timeout if ask_timeout > 0 else None):
                async with connect() as session:
                    valid_tools = await _fetch_valid_tools(session)
                    plan = await plan_question(question, session=session, llm=llm)
        except PlanError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except Exception as exc:
            kind = classify(exc)
            if kind == "quota":
                log.warning("cota do Gemini esgotada em /ask: %s", exc)
                raise HTTPException(
                    status_code=429, detail=QUOTA_MESSAGE, headers={"Retry-After": "60"}
                ) from exc
            if kind == "timeout":
                raise HTTPException(status_code=504, detail=TIMEOUT_MESSAGE) from exc
            raise HTTPException(
                status_code=502,
                detail=f"Falha ao planejar pergunta: {friendly_message(exc)}",
            ) from exc

        runs[plan.run_id] = RunRecord(plan=plan, status="pending", valid_tools=valid_tools)
        return {"run_id": plan.run_id, "plan": plan_to_dict(plan), "cached": False}

    @application.post("/approve/{run_id}")
    async def approve(
        run_id: str,
        request: Request,
        body: ApproveRequest | None = Body(default=None),
    ) -> StreamingResponse:
        enforce_rate_limit(request, "approve")
        enforce_browser_limit(request, "approve")
        run = runs.get(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' não encontrado.")
        if run.status != "pending":
            raise HTTPException(status_code=409, detail=f"Run '{run_id}' já foi {run.status}.")

        if body is not None and body.plan is not None:
            plan_to_run = _validate_edited_plan(body.plan, run)
            edited = plan_to_dict(plan_to_run) != plan_to_dict(run.plan)
        else:
            plan_to_run = run.plan
            edited = False

        if run.cached is not None and not edited:
            run.status = "approved"
            return _sse_response(_replay_cached(plan_to_run, run.cached))
        if run.cached is not None:
            # Plano do cache editado: vai ao Gemini sem ter passado pelo teto no /ask.
            enforce_demo_quota()

        run.status = "approved"

        async def event_stream() -> AsyncIterator[str]:
            saw_done = False
            recorded: list[tuple[str, dict[str, Any]]] = []
            all_verified = False
            loop = asyncio.get_running_loop()
            deadline = loop.time() + run_timeout if run_timeout > 0 else None
            try:
                llm = make_llm()
                async with connect() as session:
                    events = execute_plan(plan_to_run, session=session, llm=llm, edited=edited)
                    try:
                        while True:
                            remaining = None if deadline is None else deadline - loop.time()
                            if remaining is not None and remaining <= 0:
                                raise TimeoutError("execução passou do tempo limite")
                            try:
                                event = await asyncio.wait_for(anext(events), remaining)
                            except StopAsyncIteration:
                                break
                            if event.type == "error" and is_quota_text(str(event.data.get("message", ""))):
                                event = AgentEvent("error", {"message": QUOTA_MESSAGE})
                            if event.type == "answer":
                                event = AgentEvent("answer", {**event.data, "cached": False})
                            if event.type == "verification":
                                all_verified = bool(event.data.get("all_verified"))
                            if event.type in {"tool_call", "tool_result", "tool_discovered", "answer", "verification"}:
                                recorded.append((event.type, event.data))
                            yield _format_sse(event)
                            if event.type == "done":
                                saw_done = True
                                if (
                                    answer_cache is not None
                                    and not edited
                                    and event.data.get("status") == "ok"
                                    and all_verified
                                    and any(t == "answer" for t, _ in recorded)
                                ):
                                    answer_cache.put(
                                        run.plan.question, plan_to_dict(run.plan), recorded, run.valid_tools
                                    )
                                break
                    finally:
                        await _aclose_quietly(events)
            except Exception as exc:
                if not saw_done:
                    yield _format_sse(AgentEvent("error", {"message": friendly_message(exc)}))
                    yield _format_sse(AgentEvent("done", {"status": "error"}))

        return _sse_response(event_stream())

    @application.post("/reject/{run_id}")
    async def reject(run_id: str) -> dict[str, str]:
        run = runs.get(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' não encontrado.")
        if run.status != "pending":
            raise HTTPException(status_code=409, detail=f"Run '{run_id}' já foi {run.status}.")

        run.status = "rejected"
        return {"run_id": run_id, "status": "rejected"}

    static_dir = WEB_DIR if web_dir is None else web_dir
    if static_dir.is_dir():
        application.mount("/", StaticFiles(directory=static_dir, html=True), name="web")

    return application


app = create_app()


def main() -> None:
    from dotenv import load_dotenv
    import uvicorn

    load_dotenv()
    port = int(os.environ.get("PORT", "8080"))
    uvicorn.run(create_app(), host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
