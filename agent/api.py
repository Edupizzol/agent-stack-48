"""Backend HTTP + SSE do agente SpendProof.

Implementa a seção 2 de ``contracts/agent-api.md``:
- ``GET /health``
- ``POST /ask`` -> devolve ``{run_id, plan}`` sem chamar tools MCP
- ``POST /approve/{run_id}`` -> valida plano editado (se houver) e transmite ``AgentEvent`` via SSE
- ``POST /reject/{run_id}`` -> cancela o run sem chamar tools
- ``GET /`` -> serve a UI fallback (``web/``)
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fastapi import Body, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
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
from agent.llm import LLM, GeminiLLM
from agent.mcp_client import connect

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

RunStatus = Literal["pending", "approved", "rejected"]


@dataclass
class RunRecord:
    plan: Plan
    status: RunStatus = "pending"
    valid_tools: set[str] | None = None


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


def _validate_edited_plan(payload: PlanPayload, run: RunRecord) -> Plan:
    raw = payload.model_dump()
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

    @application.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.post("/ask")
    async def ask(body: AskRequest) -> dict[str, Any]:
        question = body.question.strip()
        if not question:
            raise HTTPException(status_code=422, detail="Pergunta vazia.")

        try:
            llm = make_llm()
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        try:
            async with connect() as session:
                valid_tools = await _fetch_valid_tools(session)
                plan = await plan_question(question, session=session, llm=llm)
        except PlanError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Falha ao planejar pergunta: {exc or type(exc).__name__}",
            ) from exc

        runs[plan.run_id] = RunRecord(plan=plan, status="pending", valid_tools=valid_tools)
        return {"run_id": plan.run_id, "plan": plan_to_dict(plan)}

    @application.post("/approve/{run_id}")
    async def approve(
        run_id: str,
        body: ApproveRequest | None = Body(default=None),
    ) -> StreamingResponse:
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

        run.status = "approved"

        async def event_stream() -> AsyncIterator[str]:
            saw_done = False
            try:
                llm = make_llm()
                async with connect() as session:
                    async for event in execute_plan(
                        plan_to_run, session=session, llm=llm, edited=edited
                    ):
                        yield _format_sse(event)
                        if event.type == "done":
                            saw_done = True
                            break
            except Exception as exc:
                if not saw_done:
                    yield _format_sse(
                        AgentEvent("error", {"message": str(exc) or type(exc).__name__})
                    )
                    yield _format_sse(AgentEvent("done", {"status": "error"}))

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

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
