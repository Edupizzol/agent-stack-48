"""CLI do agente SpendProof.

    uv run spendproof-agent "How much did NASA obligate in FY2025?" [--yes] [--verbose]

Mostra o plano, pede aprovação (aprovar / editar / rejeitar) e só então executa.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable
from typing import Any

from agent.core import (
    AgentEvent,
    Plan,
    PlanError,
    execute_plan,
    plan_from_dict,
    plan_question,
    plan_to_dict,
)
from agent.llm import LLM

# Devolve o plano a executar (possivelmente editado) ou None para rejeitar.
Approver = Callable[[Plan], Awaitable[Plan | None]]
Output = Callable[[str], None]


def render_plan(plan: Plan) -> str:
    lines = [f"Plano {plan.run_id}", f"Pergunta: {plan.question}", ""]
    if not plan.steps:
        lines.append("  (nenhum passo: nenhuma tool será chamada antes da resposta)")
    for i, step in enumerate(plan.steps, start=1):
        lines.append(f"  {i}. {step.tool}({json.dumps(step.args, ensure_ascii=False)})")
        lines.append(f"     por quê: {step.why}")
    if plan.assumptions:
        lines += ["", "Suposições:"] + [f"  - {a}" for a in plan.assumptions]
    if plan.missing_capabilities:
        lines += ["", "Capacidades fora do SpendProof (busca Wellknown):"] + [
            f"  - {c}" for c in plan.missing_capabilities
        ]
    return "\n".join(lines)


def _editable(plan: Plan) -> dict[str, Any]:
    data = plan_to_dict(plan)
    out: dict[str, Any] = {"steps": data["steps"], "assumptions": data["assumptions"]}
    if data.get("missing_capabilities"):
        out["missing_capabilities"] = data["missing_capabilities"]
    return out


def _read_edit(plan: Plan, *, input_fn: Callable[[str], str], out: Output) -> Plan:
    """Edita o plano no $EDITOR ou, sem editor, pede o JSON numa linha."""
    editor = os.environ.get("EDITOR") or os.environ.get("VISUAL")
    if editor:
        with tempfile.NamedTemporaryFile("w+", suffix=".json", delete=False, encoding="utf-8") as tmp:
            json.dump(_editable(plan), tmp, indent=2, ensure_ascii=False)
            path = tmp.name
        try:
            subprocess.run([*shlex.split(editor), path], check=True)
            with open(path, encoding="utf-8") as fh:
                raw = fh.read()
        finally:
            os.unlink(path)
    else:
        out('Cole o JSON do plano em uma linha: {"steps": [{"tool", "args", "why"}], "assumptions": []}')
        raw = input_fn("json> ")
    parsed = json.loads(raw)
    if isinstance(parsed, dict) and "missing_capabilities" not in parsed and plan.missing_capabilities:
        parsed["missing_capabilities"] = list(plan.missing_capabilities)
    return plan_from_dict(parsed, run_id=plan.run_id, question=plan.question)


def make_interactive_approver(
    *, input_fn: Callable[[str], str] = input, out: Output = print
) -> Approver:
    async def approve(plan: Plan) -> Plan | None:
        current = plan
        while True:
            out(render_plan(current))
            answer = input_fn("\n[a]provar / [e]ditar / [r]ejeitar? ").strip().lower()
            if answer in {"a", "aprovar", "y", "s"}:
                return current
            if answer in {"r", "rejeitar", "n"}:
                return None
            if answer in {"e", "editar"}:
                try:
                    current = _read_edit(current, input_fn=input_fn, out=out)
                except (ValueError, PlanError, subprocess.CalledProcessError) as exc:
                    out(f"Edição inválida ({exc}). Mantendo o plano anterior.")
                continue
            out("Responda a, e ou r.")

    return approve


async def approve_all(plan: Plan) -> Plan | None:
    return plan


def render_event(event: AgentEvent) -> str:
    return f"[evento] {event.type} {json.dumps(event.data, ensure_ascii=False, default=str)}"


async def run(
    question: str,
    *,
    session: Any,
    llm: LLM,
    approve: Approver,
    out: Output = print,
    verbose: bool = False,
    max_steps: int = 8,
) -> int:
    """Planeja, pede aprovação e executa. Devolve o código de saída (0 ok, 1 erro)."""
    plan = await plan_question(question, session=session, llm=llm)
    approved = await approve(plan)
    if approved is None:
        out("Plano rejeitado. Nenhuma tool foi chamada.")
        return 0

    edited = plan_to_dict(approved) != plan_to_dict(plan)
    code = 0
    answer: dict[str, Any] | None = None
    verification: dict[str, Any] | None = None
    async for event in execute_plan(approved, session=session, llm=llm, max_steps=max_steps, edited=edited):
        if verbose:
            out(render_event(event))
        if event.type == "answer":
            answer = event.data
        elif event.type == "verification":
            verification = event.data
        elif event.type == "error":
            out(f"Erro: {event.data.get('message')}")
            code = 1

    if answer is not None:
        out("\nResposta:\n" + answer["text"])
        base = answer.get("receipt_base_url", "").rstrip("/")
        if answer["receipt_ids"]:
            out("\nRecibos:")
            for rid in answer["receipt_ids"]:
                out(f"  {rid}  {base}/r/{rid}" if base else f"  {rid}")
    if verification is not None:
        mark = "todos os números verificados" if verification["all_verified"] else "HÁ NÚMEROS NÃO VERIFICADOS"
        out(f"\nVerificação: {mark}")
        for item in verification["items"]:
            ok = item["status"] == "verified"
            reason = f" ({item['reason']})" if item.get("reason") else ""
            out(
                f"  {'✓' if ok else '✗'} {item['text_span']}  métrica={item.get('metric')}  "
                f"recibo={item.get('receipt_id')}{reason}"
            )
    return code


async def _amain(args: argparse.Namespace) -> int:
    from agent.llm import GeminiLLM
    from agent.mcp_client import connect, default_url

    try:
        llm = GeminiLLM()
    except RuntimeError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 1

    url = default_url()
    try:
        async with connect(url) as session:
            approve = approve_all if args.yes else make_interactive_approver()
            return await run(
                args.question, session=session, llm=llm, approve=approve,
                verbose=args.verbose, max_steps=args.max_steps,
            )
    except (PlanError, RuntimeError) as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # conexão com o MCP, API do Gemini...
        # O cliente MCP roda num TaskGroup do anyio, que embrulha a causa real
        # num ExceptionGroup; desembrulha para mostrar o erro de verdade.
        while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
            exc = exc.exceptions[0]
        print(f"Erro: {type(exc).__name__}: {exc} (MCP em {url})", file=sys.stderr)
        return 1


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("precisa ser >= 1")
    return value


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    load_dotenv()
    parser = argparse.ArgumentParser(
        prog="spendproof-agent",
        description="Responde perguntas sobre gasto público usando só as tools do SpendProof (MCP).",
    )
    parser.add_argument("question", help="a pergunta")
    parser.add_argument("--yes", "-y", action="store_true", help="aprova o plano sem perguntar")
    parser.add_argument("--verbose", "-v", action="store_true", help="imprime também os eventos")
    parser.add_argument("--max-steps", type=_positive_int, default=8, help="máximo de chamadas de tool (padrão: 8)")
    return asyncio.run(_amain(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
