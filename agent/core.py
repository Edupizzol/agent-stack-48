"""Núcleo do agente SpendProof. Implementa a seção 1 de contracts/agent-api.md.

Fluxo: ``plan_question`` (sem tools) -> humano aprova/edita/rejeita ->
``execute_plan`` (loop manual de tool calling, D1) -> ``verify_answer``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal

from agent import prompts
from agent.errors import friendly_message
from agent.llm import LLM, FunctionResponse, Message
from agent.tools_bridge import (
    RECEIPT_RE,
    claims_to_items,
    mcp_tools_to_declarations,
    parse_result,
    summarize_output,
)
from agent.wellknown import DiscoveredServer, Discoverer, default_discover, format_suggestions

VERIFY_TOOL = prompts.VERIFY_TOOL


@dataclass
class PlanStep:
    tool: str  # nome da tool MCP (ex.: "search_spending")
    args: dict[str, Any]  # argumentos exatamente como vão para o MCP
    why: str  # 1 frase, mostrada ao humano


@dataclass
class Plan:
    run_id: str  # "run_" + 8 hex
    question: str
    steps: list[PlanStep]
    assumptions: list[str]  # ex.: "Interpretei 'spent' como outlay (pago), FY2025"
    missing_capabilities: list[str] = field(default_factory=list)


EventType = Literal[
    "plan_approved", "tool_call", "tool_result", "tool_discovered",
    "answer", "verification", "error", "done",
]


@dataclass
class AgentEvent:
    type: EventType
    data: dict[str, Any] = field(default_factory=dict)


class PlanError(ValueError):
    """O modelo devolveu um plano inválido."""


# ---------------------------------------------------------------------------
# Planejamento
# ---------------------------------------------------------------------------


def _parse_json_object(text: str) -> dict[str, Any]:
    text = text.strip()
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    if fenced:
        text = fenced.group(1)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise PlanError(f"O modelo não devolveu um JSON válido: {exc}") from exc
    if not isinstance(data, dict):
        raise PlanError("O plano deve ser um objeto JSON.")
    return data


def plan_from_dict(data: dict[str, Any], *, run_id: str, question: str, valid_tools: set[str] | None = None) -> Plan:
    """Valida e monta um ``Plan`` a partir de um dict (resposta do modelo ou plano editado)."""
    raw_steps = data.get("steps", [])
    if not isinstance(raw_steps, list):
        raise PlanError("'steps' deve ser uma lista.")
    steps: list[PlanStep] = []
    for i, raw in enumerate(raw_steps, start=1):
        if not isinstance(raw, dict) or not isinstance(raw.get("tool"), str):
            raise PlanError(f"Passo {i}: faltou 'tool'.")
        args = raw.get("args") or {}
        if not isinstance(args, dict):
            raise PlanError(f"Passo {i}: 'args' deve ser um objeto.")
        # verify_answer é chamado só pelo núcleo, no fim; nunca como passo do plano.
        if raw["tool"] == VERIFY_TOOL:
            raise PlanError(f"Passo {i}: '{VERIFY_TOOL}' não pode ser um passo do plano.")
        if valid_tools is not None and raw["tool"] not in valid_tools:
            raise PlanError(f"Passo {i}: tool desconhecida '{raw['tool']}'.")
        steps.append(PlanStep(tool=raw["tool"], args=args, why=str(raw.get("why", ""))))
    assumptions = data.get("assumptions") or []
    if not isinstance(assumptions, list):
        raise PlanError("'assumptions' deve ser uma lista.")
    raw_missing = data.get("missing_capabilities")
    if raw_missing is None:
        missing_capabilities: list[str] = []
    elif isinstance(raw_missing, list):
        missing_capabilities = list(dict.fromkeys(str(m).strip() for m in raw_missing if str(m).strip()))
    else:
        raise PlanError("'missing_capabilities' deve ser uma lista.")
    return Plan(
        run_id=run_id,
        question=question,
        steps=steps,
        assumptions=[str(a) for a in assumptions],
        missing_capabilities=missing_capabilities,
    )


def plan_to_dict(plan: Plan) -> dict[str, Any]:
    out: dict[str, Any] = {
        "run_id": plan.run_id,
        "question": plan.question,
        "steps": [{"tool": s.tool, "args": s.args, "why": s.why} for s in plan.steps],
        "assumptions": plan.assumptions,
    }
    if plan.missing_capabilities:
        out["missing_capabilities"] = list(plan.missing_capabilities)
    return out


async def plan_question(question: str, *, session: Any, llm: LLM) -> Plan:
    """Pede ao Gemini um plano estruturado (JSON). NÃO chama nenhuma tool MCP.

    Só usa ``session.list_tools()`` para o modelo saber o que existe.
    """
    tools = (await session.list_tools()).tools
    names = {t.name for t in tools} - {VERIFY_TOOL}
    response = await llm.generate(
        [Message("user", text=prompts.plan_prompt(question, prompts.describe_tools(tools)))],
        None,
        prompts.PLAN_SYSTEM_PROMPT,
        json_mode=True,
    )
    data = _parse_json_object(response.text)
    return plan_from_dict(data, run_id="run_" + secrets.token_hex(4), question=question, valid_tools=names)


# ---------------------------------------------------------------------------
# Execução
# ---------------------------------------------------------------------------


@dataclass
class _State:
    session: Any
    llm: LLM
    max_steps: int
    declarations: list[Any]
    messages: list[Message] = field(default_factory=list)
    used: int = 0  # tool calls já feitas (plano + extras); verify_answer não conta
    receipt_ids: list[str] = field(default_factory=list)
    answer: str = ""
    answer_message: Message | None = None


@dataclass
class _Outcome:
    payload: Any  # o que o modelo lê: o JSON do servidor, ou {"code", "message"} num erro
    receipt_ids: list[str]
    summary: str
    failed: bool

    @property
    def response(self) -> dict[str, Any]:
        return {"error": self.payload} if self.failed else {"output": self.payload}


async def _call(session: Any, name: str, args: dict[str, Any]) -> _Outcome:
    try:
        result = await session.call_tool(name, args)
    except Exception as exc:  # tool inexistente, args inválidos, queda de conexão...
        message = f"{type(exc).__name__}: {exc}"
        return _Outcome(
            payload={"code": "call_failed", "message": message},
            receipt_ids=[],
            summary=f"erro: {message}"[:200],
            failed=True,
        )
    out = parse_result(result)  # desembrulha result/receipt_ids ou error (contracts/tools.md)
    return _Outcome(
        payload=out.data if not out.ok else out.payload,
        receipt_ids=out.receipt_ids,
        summary=summarize_output(out),
        failed=not out.ok,
    )


async def _run_tool(state: _State, name: str, args: dict[str, Any]) -> AsyncIterator[AgentEvent | _Outcome]:
    """Executa uma tool contando o passo. Emite ``tool_call``, ``tool_result`` e, por último, o ``_Outcome``."""
    state.used += 1
    step = state.used
    yield AgentEvent("tool_call", {"step": step, "tool": name, "args": args})
    outcome = await _call(state.session, name, args)
    for rid in outcome.receipt_ids:
        if rid not in state.receipt_ids:
            state.receipt_ids.append(rid)
    yield AgentEvent(
        "tool_result",
        {"step": step, "tool": name, "receipt_ids": outcome.receipt_ids, "summary": outcome.summary},
    )
    yield outcome


async def _converse(state: _State) -> AsyncIterator[AgentEvent]:
    """Deixa o modelo chamar tools (até ``max_steps``) e termina com ``state.answer``."""
    while True:
        can_call = state.used < state.max_steps
        response = await state.llm.generate(
            state.messages, state.declarations if can_call else None, prompts.SYSTEM_PROMPT
        )
        if not response.function_calls or not can_call:
            state.answer = response.text.strip()
            state.answer_message = response.as_message()
            return

        state.messages.append(response.as_message())
        responses: list[FunctionResponse] = []
        for call in response.function_calls:
            if state.used >= state.max_steps:
                responses.append(
                    FunctionResponse(call.name, {"error": "step limit reached; answer with the data you have"}, call.id)
                )
                continue
            async for item in _run_tool(state, call.name, call.args):
                if isinstance(item, _Outcome):
                    responses.append(FunctionResponse(call.name, item.response, call.id))
                else:
                    yield item
        nudge = prompts.STEP_LIMIT_NUDGE if state.used >= state.max_steps else ""
        state.messages.append(Message("user", text=nudge, function_responses=responses))


async def _verify(state: _State, text: str) -> dict[str, Any]:
    """Chama ``verify_answer`` e converte as ``claims`` em ``VerifyItem`` (agent-api.md, seção 2)."""
    raw = await state.session.call_tool(VERIFY_TOOL, {"text": text, "receipt_ids": state.receipt_ids})
    out = parse_result(raw)
    if not out.ok:
        raise RuntimeError(f"verify_answer falhou: {out.error_text}")
    if not isinstance(out.data, dict) or not isinstance(out.data.get("claims"), list):
        raise RuntimeError(f"verify_answer falhou: resposta fora do contrato: {str(out.data)[:200]}")
    items = claims_to_items(out.data["claims"])
    all_verified = all(i["status"] == "verified" for i in items)
    return {"all_verified": bool(out.data.get("all_verified", all_verified)) and all_verified, "items": items}


def _cited_receipts(text: str) -> list[str]:
    return list(dict.fromkeys(RECEIPT_RE.findall(text)))


async def execute_plan(
    plan: Plan,
    *,
    session: Any,
    llm: LLM,
    max_steps: int = 8,
    edited: bool = False,
    discover: Discoverer | None = None,
) -> AsyncIterator[AgentEvent]:
    """Executa um plano aprovado (possivelmente editado pelo humano).

    Loop manual de tool calling (D1): o Gemini pode chamar tools além das do
    plano só para completar a resposta, até ``max_steps`` (contando as do plano).
    Antes de responder, sempre chama ``verify_answer``; se houver item
    ``unverified``, pede uma correção ao modelo e verifica de novo (1 tentativa).
    Quando ``plan.missing_capabilities`` não está vazio, consulta o Wellknown
    (somente sugestão, sem executar tools externas), emite ``tool_discovered`` e
    anexa a seção de sugestões ao texto da resposta.
    Emite, em ordem: plan_approved, (tool_call, tool_result)*, tool_discovered*,
    answer, verification, done. Em erro: error e depois done.

    ``edited`` alimenta o campo ``edited`` do evento ``plan_approved`` e avisa o
    modelo de que as escolhas do humano valem como interpretação final
    (extensão compatível com o contrato; o backend sabe se o plano foi editado).
    """
    try:
        yield AgentEvent("plan_approved", {"run_id": plan.run_id, "edited": edited})

        tools = (await session.list_tools()).tools
        state = _State(
            session=session,
            llm=llm,
            max_steps=max_steps,
            declarations=mcp_tools_to_declarations(tools, exclude={VERIFY_TOOL}),
        )

        # 1. Passos do plano aprovado.
        results: list[dict[str, Any]] = []
        for step in plan.steps[: max(max_steps, 0)]:
            async for item in _run_tool(state, step.tool, step.args):
                if isinstance(item, _Outcome):
                    results.append({"tool": step.tool, "args": step.args, **item.response})
                else:
                    yield item
        skipped = len(plan.steps) - min(len(plan.steps), max(max_steps, 0))
        state.messages.append(
            Message(
                "user",
                text=prompts.execution_prompt(
                    plan.question,
                    plan.assumptions,
                    results,
                    skipped,
                    plan.missing_capabilities,
                    edited=edited,
                ),
            )
        )

        # 2. O modelo completa a resposta (e pode chamar mais tools).
        async for event in _converse(state):
            yield event
        if not state.answer:
            raise RuntimeError("O modelo não devolveu uma resposta.")

        # 3. Verificação obrigatória; no máximo 1 correção.
        verification = await _verify(state, state.answer)
        if not verification["all_verified"]:
            bad = [i for i in verification["items"] if i.get("status") != "verified"]
            if state.answer_message is not None:
                state.messages.append(state.answer_message)
            state.messages.append(Message("user", text=prompts.correction_prompt(bad)))
            async for event in _converse(state):
                yield event
            if not state.answer:
                raise RuntimeError("O modelo não devolveu a resposta corrigida.")
            verification = await _verify(state, state.answer)

        # 4. Descoberta opcional via Wellknown (somente sugestão; nunca executa tool externa).
        # ``None`` = Wellknown indisponível (sem seção); ``[]`` = nada passou nos filtros.
        discovered: list[DiscoveredServer] | None = None
        if plan.missing_capabilities:
            discover_fn = default_discover if discover is None else discover
            try:
                discovered = await discover_fn(plan.missing_capabilities)
            except BaseException as exc:  # noqa: BLE001
                if isinstance(exc, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
                    raise
                discovered = None
            for server in discovered or []:
                yield AgentEvent("tool_discovered", server.to_event_data())

        final_text = state.answer
        suggestions = format_suggestions(discovered)
        if suggestions:
            final_text = f"{final_text}\n\n{suggestions}"

        yield AgentEvent(
            "answer",
            {
                "text": final_text,
                "receipt_ids": _cited_receipts(state.answer),
                "receipt_base_url": os.environ.get("SPENDPROOF_PUBLIC_BASE_URL", "http://localhost:8000"),
            },
        )
        yield AgentEvent("verification", verification)
        yield AgentEvent("done", {"status": "ok"})
    except Exception as exc:
        # Desembrulha ExceptionGroup e troca cota/timeout por mensagem limpa.
        yield AgentEvent("error", {"message": friendly_message(exc)})
        yield AgentEvent("done", {"status": "error"})
