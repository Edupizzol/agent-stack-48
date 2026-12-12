"""Testes do backend HTTP + SSE (agent/api.py).

Sem rede: usa FastAPI TestClient com plan_question, execute_plan, connect e LLM
substituídos por fakes.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import agent.api as api
from agent.core import AgentEvent, Plan, PlanStep

NASA_ARGS = {
    "source": "usaspending",
    "agency": "NASA",
    "metric": "obligated",
    "period": {"type": "fiscal_year", "value": 2025},
}


class FakeSession:
    """Sessão MCP mínima que expõe apenas ``list_tools``."""

    def __init__(self, tool_names: list[str] | None = None) -> None:
        names = tool_names if tool_names is not None else [
            "search_spending",
            "agency_summary",
            "top_recipients",
            "verify_answer",
        ]
        self._tools = [SimpleNamespace(name=n) for n in names]
        self.called_tools: list[str] = []

    async def list_tools(self) -> Any:
        return SimpleNamespace(tools=self._tools)

    async def call_tool(self, name: str, args: dict[str, Any] | None = None) -> Any:
        self.called_tools.append(name)
        raise AssertionError("FakeSession.call_tool não deveria ser chamada diretamente.")


def parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    """Parseia um payload SSE em lista de ``(event_type, data_dict)``."""
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw.strip().split("\n\n"):
        if not block.strip():
            continue
        event_type = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_type = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        events.append((event_type, json.loads("\n".join(data_lines))))
    return events


def make_sample_plan(run_id: str = "run_deadbeef", question: str = "How much did NASA obligate in FY2025?") -> Plan:
    return Plan(
        run_id=run_id,
        question=question,
        steps=[
            PlanStep(
                tool="search_spending",
                args=dict(NASA_ARGS),
                why="Buscar total obligated da NASA no FY2025.",
            )
        ],
        assumptions=["Interpretei 'obligate' como obligated, FY2025."],
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Monta um app isolado com fakes de connect, LLM, plan_question e execute_plan."""
    session = FakeSession()
    executed: list[dict[str, Any]] = []
    connect_calls = 0

    @asynccontextmanager
    async def fake_connect(url: str | None = None):
        nonlocal connect_calls
        connect_calls += 1
        yield session

    async def fake_plan_question(question: str, *, session: Any, llm: Any) -> Plan:
        return make_sample_plan(question=question)

    async def fake_execute_plan(plan: Plan, *, session: Any, llm: Any, max_steps: int = 8, edited: bool = False):
        executed.append({"plan": plan, "edited": edited})
        yield AgentEvent("plan_approved", {"run_id": plan.run_id, "edited": edited})
        for idx, step in enumerate(plan.steps, start=1):
            yield AgentEvent("tool_call", {"step": idx, "tool": step.tool, "args": step.args})
            yield AgentEvent(
                "tool_result",
                {
                    "step": idx,
                    "tool": step.tool,
                    "receipt_ids": ["rcpt_a1b2c3d4"],
                    "summary": "NASA FY2025 obligated: $25.38B",
                },
            )
        yield AgentEvent(
            "answer",
            {
                "text": "NASA obligated $25.38B in FY2025 [rcpt_a1b2c3d4].",
                "receipt_ids": ["rcpt_a1b2c3d4"],
                "receipt_base_url": "http://localhost:8000",
            },
        )
        yield AgentEvent(
            "verification",
            {
                "all_verified": True,
                "items": [
                    {
                        "text_span": "$25.38B",
                        "value": 25380000000.0,
                        "currency": "USD",
                        "metric": "obligated",
                        "status": "verified",
                        "receipt_id": "rcpt_a1b2c3d4",
                        "reason": None,
                    }
                ],
            },
        )
        yield AgentEvent("done", {"status": "ok"})
        # Evento após done nunca deve aparecer no stream.
        yield AgentEvent("error", {"message": "should not be emitted"})

    monkeypatch.setattr(api, "connect", fake_connect)
    monkeypatch.setattr(api, "make_llm", lambda: object())
    monkeypatch.setattr(api, "plan_question", fake_plan_question)
    monkeypatch.setattr(api, "execute_plan", fake_execute_plan)

    application = api.create_app()
    client = TestClient(application)
    return SimpleNamespace(
        client=client,
        app=application,
        session=session,
        executed=executed,
        get_connect_calls=lambda: connect_calls,
    )


def test_health_and_static_ui(env: SimpleNamespace) -> None:
    resp = env.client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}

    index = env.client.get("/")
    assert index.status_code == 200
    assert "text/html" in index.headers["content-type"]
    assert "SpendProof" in index.text

    js = env.client.get("/app.js")
    assert js.status_code == 200


def test_ask_returns_plan_without_executing_tools(env: SimpleNamespace) -> None:
    resp = env.client.post("/ask", json={"question": "How much did NASA obligate in FY2025?"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == "run_deadbeef"
    assert body["plan"]["run_id"] == "run_deadbeef"
    assert body["plan"]["question"] == "How much did NASA obligate in FY2025?"
    assert len(body["plan"]["steps"]) == 1
    assert body["plan"]["steps"][0]["tool"] == "search_spending"
    assert body["plan"]["steps"][0]["args"] == NASA_ARGS
    assert env.executed == []
    assert env.session.called_tools == []


def test_ask_rejects_blank_question(env: SimpleNamespace) -> None:
    resp = env.client.post("/ask", json={"question": "   "})
    assert resp.status_code == 422


def test_approve_streams_sse_events_in_order_and_closes_after_done(env: SimpleNamespace) -> None:
    ask_resp = env.client.post("/ask", json={"question": "How much did NASA obligate in FY2025?"})
    run_id = ask_resp.json()["run_id"]

    resp = env.client.post(f"/approve/{run_id}", json={})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")

    events = parse_sse(resp.text)
    event_types = [ev_type for ev_type, _ in events]
    assert event_types == [
        "plan_approved",
        "tool_call",
        "tool_result",
        "answer",
        "verification",
        "done",
    ]
    assert events[0][1] == {"run_id": run_id, "edited": False}
    assert events[1][1] == {"step": 1, "tool": "search_spending", "args": NASA_ARGS}
    assert events[2][1]["receipt_ids"] == ["rcpt_a1b2c3d4"]
    assert events[3][1]["receipt_ids"] == ["rcpt_a1b2c3d4"]
    assert events[4][1]["all_verified"] is True
    assert events[5][1] == {"status": "ok"}
    # Uma sessão MCP aberta em /ask e outra em /approve.
    assert env.get_connect_calls() == 2


def test_approve_with_edited_plan_and_validation(env: SimpleNamespace) -> None:
    ask_resp = env.client.post("/ask", json={"question": "How much did NASA obligate in FY2025?"})
    run_id = ask_resp.json()["run_id"]

    # Tool inexistente -> 422 e o run continua pendente.
    bad_tool = env.client.post(
        f"/approve/{run_id}",
        json={
            "plan": {
                "steps": [{"tool": "nonexistent_tool", "args": {}, "why": "teste"}],
                "assumptions": [],
            }
        },
    )
    assert bad_tool.status_code == 422
    assert "nonexistent_tool" in bad_tool.json()["detail"]

    # verify_answer não pode ser usada no plano -> 422.
    verify_in_plan = env.client.post(
        f"/approve/{run_id}",
        json={
            "plan": {
                "steps": [{"tool": "verify_answer", "args": {"text": "x"}, "why": "teste"}],
                "assumptions": [],
            }
        },
    )
    assert verify_in_plan.status_code == 422

    # args que não é objeto JSON -> 422.
    bad_args = env.client.post(
        f"/approve/{run_id}",
        json={
            "plan": {
                "steps": [{"tool": "search_spending", "args": "not-an-object", "why": "teste"}],
                "assumptions": [],
            }
        },
    )
    assert bad_args.status_code == 422

    # Agora aprova com plano editado válido -> 200 SSE com edited=True.
    edited_args = {**NASA_ARGS, "metric": "outlay"}
    ok = env.client.post(
        f"/approve/{run_id}",
        json={
            "plan": {
                "steps": [{"tool": "agency_summary", "args": edited_args, "why": "Troquei para outlay"}],
                "assumptions": ["Usando outlay"],
            }
        },
    )
    assert ok.status_code == 200
    events = parse_sse(ok.text)
    assert events[0] == ("plan_approved", {"run_id": run_id, "edited": True})
    assert events[1] == ("tool_call", {"step": 1, "tool": "agency_summary", "args": edited_args})
    assert env.executed[0]["edited"] is True
    assert env.executed[0]["plan"].steps[0].tool == "agency_summary"


def test_approve_exception_becomes_error_and_done_error(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom_execute_plan(plan: Plan, *, session: Any, llm: Any, max_steps: int = 8, edited: bool = False):
        yield AgentEvent("plan_approved", {"run_id": plan.run_id, "edited": edited})
        raise RuntimeError("falha simulada no MCP")

    monkeypatch.setattr(api, "execute_plan", boom_execute_plan)

    run_id = env.client.post("/ask", json={"question": "NASA?"}).json()["run_id"]
    resp = env.client.post(f"/approve/{run_id}", json={})
    assert resp.status_code == 200
    events = parse_sse(resp.text)
    assert [t for t, _ in events] == ["plan_approved", "error", "done"]
    assert "falha simulada no MCP" in events[1][1]["message"]
    assert events[2][1] == {"status": "error"}


def test_reject_cancels_run_without_calling_tools(env: SimpleNamespace) -> None:
    run_id = env.client.post("/ask", json={"question": "NASA?"}).json()["run_id"]

    resp = env.client.post(f"/reject/{run_id}")
    assert resp.status_code == 200
    assert resp.json() == {"run_id": run_id, "status": "rejected"}
    assert env.executed == []
    assert env.session.called_tools == []


def test_unknown_run_returns_404(env: SimpleNamespace) -> None:
    assert env.client.post("/approve/run_00000000", json={}).status_code == 404
    assert env.client.post("/reject/run_00000000").status_code == 404


def test_double_approve_or_reject_returns_409(env: SimpleNamespace) -> None:
    # Aprovar duas vezes -> 409; rejeitar após aprovar -> 409.
    run_id = env.client.post("/ask", json={"question": "NASA?"}).json()["run_id"]
    assert env.client.post(f"/approve/{run_id}", json={}).status_code == 200
    assert env.client.post(f"/approve/{run_id}", json={}).status_code == 409
    assert env.client.post(f"/reject/{run_id}").status_code == 409

    # Rejeitar duas vezes -> 409; aprovar após rejeitar -> 409.
    run_id_2 = env.client.post("/ask", json={"question": "NASA 2?"}).json()["run_id"]
    assert env.client.post(f"/reject/{run_id_2}").status_code == 200
    assert env.client.post(f"/reject/{run_id_2}").status_code == 409
    assert env.client.post(f"/approve/{run_id_2}", json={}).status_code == 409
    assert len(env.executed) == 1


def test_cors_preflight_default_and_configured() -> None:
    # Padrão: '*'
    default_client = TestClient(api.create_app(cors_origins="*"))
    preflight = default_client.options(
        "/ask",
        headers={
            "Origin": "https://app.native.builder",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers.get("access-control-allow-origin") == "*"

    # Lista restrita via SPENDPROOF_CORS_ORIGINS
    restricted_client = TestClient(
        api.create_app(cors_origins="https://app.native.builder, https://demo.spendproof.dev")
    )
    allowed = restricted_client.options(
        "/approve/run_deadbeef",
        headers={
            "Origin": "https://app.native.builder",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert allowed.status_code == 200
    assert allowed.headers.get("access-control-allow-origin") == "https://app.native.builder"

    disallowed = restricted_client.options(
        "/ask",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert disallowed.headers.get("access-control-allow-origin") is None


def test_cors_off_nao_adiciona_cabecalho():
    """Atrás de um proxy que já responde CORS, a app não pode duplicar o cabeçalho."""
    from fastapi.testclient import TestClient

    from agent.api import create_app

    client = TestClient(create_app(cors_origins="off"))
    r = client.get("/health", headers={"Origin": "https://exemplo.nativelyai.app"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}
