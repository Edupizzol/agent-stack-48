"""Testes offline (com fakes, sem rede) da descoberta via Wellknown (B6, issue #14)."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp.shared.memory import create_connected_server_and_client_session

import agent.api as api
from agent import cli
from agent.core import AgentEvent, Plan, PlanStep, execute_plan, plan_from_dict, plan_question, plan_to_dict
from agent.dev.fake_server import create_server
from agent.llm import LLMResponse
from agent.wellknown import DiscoveredServer, WellknownClient, auth_headers, format_suggestions

NASA_ARGS = {"country": "US", "agency": "NASA", "fiscal_year": 2025, "metric": "obligated"}
GOOD_ANSWER = (
    "NASA obligated $25.38 billion in FY2025 (fiscal year) [rcpt_a1b2c3d4]. "
    "SpendProof does not have US inflation/CPI data."
)


def _mcp_json(payload: dict[str, Any], *, is_error: bool = False) -> Any:
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=json.dumps(payload))],
        structuredContent=None,
        isError=is_error,
    )


class ScriptedLLM:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def generate(self, messages, tools, system, *, json_mode=False):
        i = len(self.calls)
        self.calls.append({"messages": list(messages), "tools": tools, "system": system, "json_mode": json_mode})
        return LLMResponse(text=self._responses[i])


class FakeWellknownSession:
    """Sessão MCP fake do Wellknown: responde ``resolve_agent`` e ``check_status``."""

    def __init__(
        self,
        *,
        candidates: list[dict[str, Any]],
        statuses: dict[str, dict[str, Any]],
        delay: float = 0.0,
    ) -> None:
        self.candidates = candidates
        self.statuses = statuses
        self.delay = delay
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, args: dict[str, Any] | None = None) -> Any:
        args = dict(args or {})
        self.calls.append((name, args))
        if self.delay:
            await asyncio.sleep(self.delay)
        if name == "resolve_agent":
            return _mcp_json({"candidates": self.candidates})
        if name == "check_status":
            handle = args["idOrHandle"]
            return _mcp_json(self.statuses[handle])
        raise AssertionError(f"Tool inesperada no Wellknown fake: {name}")


def _make_client(
    *,
    candidates: list[dict[str, Any]],
    statuses: dict[str, dict[str, Any]],
    tools_by_handle: dict[str, dict[str, Any]],
    api_key: str = "wk_live_fake_key",
    timeout: float = 5.0,
    delay: float = 0.0,
) -> tuple[WellknownClient, dict[str, Any]]:
    trace: dict[str, Any] = {"mcp_urls": [], "mcp_headers": [], "http_urls": [], "http_headers": []}
    fake_session = FakeWellknownSession(candidates=candidates, statuses=statuses, delay=delay)

    @asynccontextmanager
    async def fake_session_factory(url: str, headers: dict[str, str], _timeout: float):
        trace["mcp_urls"].append(url)
        trace["mcp_headers"].append(dict(headers))
        yield fake_session

    async def fake_http_get(url: str, headers: dict[str, str], _timeout: float) -> dict[str, Any] | None:
        trace["http_urls"].append(url)
        trace["http_headers"].append(dict(headers))
        if delay:
            await asyncio.sleep(delay)
        for handle, doc in tools_by_handle.items():
            if url.endswith(f"/agents/{handle}/tools"):
                return doc
        return None

    client = WellknownClient(
        api_key=api_key,
        timeout=timeout,
        session_factory=fake_session_factory,
        http_get=fake_http_get,
    )
    trace["session"] = fake_session
    return client, trace


def _tools_doc(handle: str, tools: list[dict[str, Any]], *, hidden_level: str = "none") -> dict[str, Any]:
    return {
        "handle": handle,
        "current": {
            "hiddenText": {"level": hidden_level, "total": 0 if hidden_level == "none" else 1},
            "tools": tools,
        },
    }


def _status_doc(handle: str, *, status: str = "live", rate: float = 1.0, ok: int = 60, probes: int = 60) -> dict[str, Any]:
    return {
        "handle": handle,
        "status": status,
        "reliability": {"windowDays": 30, "probes": probes, "okCount": ok, "successRate": rate},
    }


# ---------------------------------------------------------------------------
# Segurança de chave e filtros do WellknownClient
# ---------------------------------------------------------------------------


def test_auth_headers_so_envia_chave_para_wellknown_network():
    assert auth_headers("https://wellknown.network/mcp", "wk_live_secret") == {
        "Authorization": "Bearer wk_live_secret"
    }
    assert auth_headers("https://api.wellknown.network/api/v1/agents/x/tools", "wk_live_secret") == {
        "Authorization": "Bearer wk_live_secret"
    }
    assert auth_headers("https://third-party.example.com/mcp", "wk_live_secret") == {}
    assert auth_headers("http://wellknown.network/mcp", "wk_live_secret") == {}
    assert auth_headers("https://wellknown.network/mcp", "") == {}


def test_wellknown_filtra_pagos_spendproof_e_hidden_text():
    candidates = [
        # Pago via x402 na descrição da tool -> descartado
        {"handle": "inflation-signal", "score": 0.8, "name": "inflation-signal", "status": "live", "summary": "Macro thermometer"},
        # Pago via palavra "price" na tool -> descartado
        {"handle": "priced-cpi", "score": 0.8, "name": "priced-cpi", "status": "live", "summary": "CPI feed"},
        # Pago via palavra "paid" no resumo -> descartado
        {"handle": "paid-macro", "score": 0.8, "name": "paid-macro", "status": "live", "summary": "Paid macro API"},
        # Próprio SpendProof -> descartado
        {"handle": "spendproof-mcp", "score": 0.8, "name": "SpendProof", "status": "live", "summary": "Public spending"},
        # hiddenText diferente de "none" -> descartado
        {"handle": "sneaky-cpi", "score": 0.8, "name": "sneaky-cpi", "status": "live", "summary": "Free CPI data"},
        # Candidato válido, grátis, live e hiddenText == "none" -> aceito
        {
            "handle": "open-bls-cpi",
            "score": 0.8,
            "name": "Open BLS CPI",
            "status": "live",
            "summary": "Official US CPI series",
            "primaryEndpointUrl": "https://third-party.example.com/mcp",
        },
    ]
    tools_by_handle = {
        "inflation-signal": _tools_doc(
            "inflation-signal", [{"name": "evaluate", "description": "Pay $0.01 per call via x402."}]
        ),
        "priced-cpi": _tools_doc(
            "priced-cpi", [{"name": "get_cpi", "description": "Requires subscription price tier."}]
        ),
        "paid-macro": _tools_doc(
            "paid-macro", [{"name": "get_series", "description": "Fetch macro series."}]
        ),
        "spendproof-mcp": _tools_doc(
            "spendproof-mcp", [{"name": "agency_summary", "description": "SpendProof tool"}]
        ),
        "sneaky-cpi": _tools_doc(
            "sneaky-cpi", [{"name": "get_cpi", "description": "Free CPI"}], hidden_level="medium"
        ),
        "open-bls-cpi": _tools_doc(
            "open-bls-cpi",
            [
                {"name": "get_cpi", "description": "Fetch US CPI series"},
                {"name": "list_series", "description": "List available series"},
            ],
            hidden_level="none",
        ),
    }
    statuses = {c["handle"]: _status_doc(c["handle"], rate=0.983, ok=59, probes=60) for c in candidates}

    client, trace = _make_client(candidates=candidates, statuses=statuses, tools_by_handle=tools_by_handle)
    found = asyncio.run(client.discover(["US inflation CPI data"]))

    assert len(found) == 1
    srv = found[0]
    assert srv.handle == "open-bls-cpi"
    assert srv.status == "live"
    assert srv.wellknown_url == "https://wellknown.network/agents/open-bls-cpi"
    assert srv.tools == ["get_cpi", "list_series"]
    assert srv.availability_30d == "98.3% (59/60 probes in 30d)"

    # Confere parâmetros exatos do resolve_agent e que nenhuma URL terceira foi chamada.
    resolve_calls = [args for name, args in trace["session"].calls if name == "resolve_agent"]
    assert resolve_calls == [
        {"need": "US inflation CPI data", "protocols": ["mcp"], "requireLive": True, "remoteOnly": True, "limit": 3}
    ]
    assert all(u.startswith("https://wellknown.network/") for u in trace["mcp_urls"] + trace["http_urls"])
    assert all("third-party.example.com" not in u for u in trace["mcp_urls"] + trace["http_urls"])
    assert trace["mcp_headers"] == [{"Authorization": "Bearer wk_live_fake_key"}]


def test_wellknown_descarta_hidden_text_ausente_ou_nao_live():
    candidates = [
        {"handle": "no-hidden", "score": 0.8, "name": "no-hidden", "status": "live", "summary": "Free"},
        {"handle": "offline-cpi", "score": 0.8, "name": "offline-cpi", "status": "live", "summary": "Free"},
    ]
    tools_by_handle = {
        "no-hidden": {"handle": "no-hidden", "score": 0.8, "current": {"tools": [{"name": "a", "description": "b"}]}},
        "offline-cpi": _tools_doc("offline-cpi", [{"name": "get_cpi", "description": "Free"}]),
    }
    statuses = {
        "no-hidden": _status_doc("no-hidden", status="live"),
        "offline-cpi": _status_doc("offline-cpi", status="unavailable"),
    }
    client, _ = _make_client(candidates=candidates, statuses=statuses, tools_by_handle=tools_by_handle)
    assert asyncio.run(client.discover(["US inflation CPI data"])) == []


def test_wellknown_fora_do_ar_ou_timeout_retorna_vazio_sem_erro():
    # Erro de conexão / ExceptionGroup
    @asynccontextmanager
    async def broken_session(_url: str, _headers: dict[str, str], _timeout: float):
        raise BaseExceptionGroup("mcp down", [ConnectionError("refused")])
        yield  # pragma: no cover

    broken = WellknownClient(session_factory=broken_session)
    assert asyncio.run(broken.discover(["US inflation CPI data"])) is None

    # Timeout curto
    slow, _ = _make_client(
        candidates=[{"handle": "open-bls-cpi", "score": 0.8, "status": "live"}],
        statuses={"open-bls-cpi": _status_doc("open-bls-cpi")},
        tools_by_handle={"open-bls-cpi": _tools_doc("open-bls-cpi", [{"name": "get_cpi", "description": "ok"}])},
        timeout=0.05,
        delay=0.3,
    )
    assert asyncio.run(slow.discover(["US inflation CPI data"])) is None


def test_wellknown_descarta_candidato_abaixo_do_piso_de_relevancia(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SPENDPROOF_WELLKNOWN_MIN_SCORE", raising=False)
    candidates = [
        # Caso real do teste ao vivo: irrelevante, score 0.2445 -> descartado
        {"handle": "pet-data-station", "score": 0.2445, "name": "pet-data-station", "summary": "Pet data"},
        # Sem score -> descartado
        {"handle": "no-score-cpi", "name": "no-score-cpi", "summary": "CPI"},
        # No piso exato -> aceito
        {"handle": "open-bls-cpi", "score": 0.30, "name": "Open BLS CPI", "summary": "US CPI"},
    ]
    tools_by_handle = {
        c["handle"]: _tools_doc(c["handle"], [{"name": "get", "description": "Fetch data"}]) for c in candidates
    }
    statuses = {c["handle"]: _status_doc(c["handle"]) for c in candidates}
    client, trace = _make_client(candidates=candidates, statuses=statuses, tools_by_handle=tools_by_handle)
    found = asyncio.run(client.discover(["US inflation CPI data"]))

    assert [srv.handle for srv in found] == ["open-bls-cpi"]
    # Candidatos abaixo do piso nem chegam a ser inspecionados.
    assert all("pet-data-station" not in u and "no-score-cpi" not in u for u in trace["http_urls"])

    # O piso vem de SPENDPROOF_WELLKNOWN_MIN_SCORE.
    monkeypatch.setenv("SPENDPROOF_WELLKNOWN_MIN_SCORE", "0.2")
    client, _ = _make_client(candidates=candidates, statuses=statuses, tools_by_handle=tools_by_handle)
    assert [srv.handle for srv in asyncio.run(client.discover(["x"]))] == ["pet-data-station", "open-bls-cpi"]


def test_wellknown_sem_candidato_relevante_diz_que_nada_foi_encontrado():
    candidates = [{"handle": "pet-data-station", "score": 0.2445, "name": "pet-data-station", "summary": "Pets"}]
    client, _ = _make_client(
        candidates=candidates,
        statuses={"pet-data-station": _status_doc("pet-data-station")},
        tools_by_handle={"pet-data-station": _tools_doc("pet-data-station", [{"name": "get", "description": "x"}])},
    )
    found = asyncio.run(client.discover(["US inflation CPI data"]))
    assert found == []
    assert format_suggestions(found) == "No free, live tool for this was found in the Wellknown index."
    # Wellknown fora do ar não gera seção nenhuma.
    assert format_suggestions(None) == ""

    plan = Plan(
        run_id="run_deadbeef",
        question="How did US inflation affect NASA's FY2025 budget?",
        steps=[PlanStep(tool="agency_summary", args=NASA_ARGS, why="Fetch NASA FY2025")],
        assumptions=[],
        missing_capabilities=["US inflation CPI data"],
    )
    llm = ScriptedLLM([GOOD_ANSWER])
    events = _run_with_fake_mcp(lambda s: _collect(execute_plan(plan, session=s, llm=llm, discover=client.discover)))
    assert [e.type for e in events] == ["plan_approved", "tool_call", "tool_result", "answer", "verification", "done"]
    text = next(e for e in events if e.type == "answer").data["text"]
    assert text == f"{GOOD_ANSWER}\n\nNo free, live tool for this was found in the Wellknown index."
    assert "pet-data-station" not in text
    assert next(e for e in events if e.type == "verification").data["all_verified"] is True


# ---------------------------------------------------------------------------
# Integração com plan_question e execute_plan (sem rede)
# ---------------------------------------------------------------------------


def _run_with_fake_mcp(coro_fn):
    async def go():
        async with create_connected_server_and_client_session(create_server()) as session:
            return await coro_fn(session)

    return asyncio.run(go())


def test_plan_question_le_missing_capabilities_sem_segunda_passada():
    plan_json = {
        "steps": [{"tool": "agency_summary", "args": NASA_ARGS, "why": "Fetch NASA FY2025 obligated total."}],
        "assumptions": ["Interpreted budget as obligated, FY2025."],
        "missing_capabilities": ["US inflation CPI data", "US inflation CPI data"],
    }
    llm = ScriptedLLM([json.dumps(plan_json)])
    plan = _run_with_fake_mcp(lambda s: plan_question("How did US inflation affect NASA's FY2025 budget?", session=s, llm=llm))

    assert len(llm.calls) == 1  # sem segunda passada de planejamento
    assert plan.missing_capabilities == ["US inflation CPI data"]
    assert plan_to_dict(plan)["missing_capabilities"] == ["US inflation CPI data"]

    # Sem missing_capabilities -> lista vazia e chave omitida em plan_to_dict
    plain = plan_from_dict({"steps": [], "assumptions": []}, run_id="run_12345678", question="q")
    assert plain.missing_capabilities == []
    assert "missing_capabilities" not in plan_to_dict(plain)


def test_execute_plan_com_missing_capabilities_emite_tool_discovered_e_anexa_sugestao():
    plan = Plan(
        run_id="run_deadbeef",
        question="How did US inflation affect NASA's FY2025 budget?",
        steps=[PlanStep(tool="agency_summary", args=NASA_ARGS, why="Fetch NASA FY2025")],
        assumptions=["Interpreted budget as obligated, FY2025."],
        missing_capabilities=["US inflation CPI data"],
    )
    llm = ScriptedLLM([GOOD_ANSWER])
    discovered_calls: list[list[str]] = []

    async def fake_discover(caps: list[str]) -> list[DiscoveredServer]:
        discovered_calls.append(list(caps))
        return [
            DiscoveredServer(
                handle="open-bls-cpi",
                status="live",
                wellknown_url="https://wellknown.network/agents/open-bls-cpi",
                tools=["get_cpi", "list_series"],
                availability_30d="100% (60/60 probes in 30d)",
            )
        ]

    events = _run_with_fake_mcp(
        lambda s: _collect(execute_plan(plan, session=s, llm=llm, discover=fake_discover))
    )

    assert discovered_calls == [["US inflation CPI data"]]
    assert [e.type for e in events] == [
        "plan_approved",
        "tool_call",
        "tool_result",
        "tool_discovered",
        "answer",
        "verification",
        "done",
    ]
    disc_ev = next(e for e in events if e.type == "tool_discovered").data
    assert disc_ev == {
        "handle": "open-bls-cpi",
        "status": "live",
        "wellknown_url": "https://wellknown.network/agents/open-bls-cpi",
        "tools": ["get_cpi", "list_series"],
    }
    answer_ev = next(e for e in events if e.type == "answer").data
    assert "Suggested external tools (not called, no SpendProof receipt):" in answer_ev["text"]
    assert "open-bls-cpi" in answer_ev["text"]
    assert "100% (60/60 probes in 30d)" in answer_ev["text"]
    assert "https://wellknown.network/agents/open-bls-cpi" in answer_ev["text"]
    assert answer_ev["receipt_ids"] == ["rcpt_a1b2c3d4"]

    # Verificação continua 100% verde porque a seção sugerida entra depois do verify_answer
    # e nenhum número externo foi usado na resposta.
    ver_ev = next(e for e in events if e.type == "verification").data
    assert ver_ev["all_verified"] is True


def test_execute_plan_sem_missing_capabilities_nao_consulta_wellknown():
    plan = Plan(
        run_id="run_deadbeef",
        question="How much did NASA obligate in FY2025?",
        steps=[PlanStep(tool="agency_summary", args=NASA_ARGS, why="Fetch NASA FY2025")],
        assumptions=[],
    )
    llm = ScriptedLLM(["NASA obligated $25.38 billion in FY2025 (fiscal year) [rcpt_a1b2c3d4]."])

    async def boom_discover(_caps: list[str]) -> list[DiscoveredServer]:
        raise AssertionError("Wellknown não deve ser consultado sem missing_capabilities")

    events = _run_with_fake_mcp(
        lambda s: _collect(execute_plan(plan, session=s, llm=llm, discover=boom_discover))
    )
    assert [e.type for e in events] == ["plan_approved", "tool_call", "tool_result", "answer", "verification", "done"]
    answer_text = next(e for e in events if e.type == "answer").data["text"]
    assert "Suggested external tools" not in answer_text


def test_execute_plan_segue_sem_sugestao_quando_wellknown_falha():
    plan = Plan(
        run_id="run_deadbeef",
        question="How did US inflation affect NASA's FY2025 budget?",
        steps=[PlanStep(tool="agency_summary", args=NASA_ARGS, why="Fetch NASA FY2025")],
        assumptions=[],
        missing_capabilities=["US inflation CPI data"],
    )
    llm = ScriptedLLM([GOOD_ANSWER])

    async def failing_discover(_caps: list[str]) -> list[DiscoveredServer]:
        raise TimeoutError("wellknown timed out")

    events = _run_with_fake_mcp(
        lambda s: _collect(execute_plan(plan, session=s, llm=llm, discover=failing_discover))
    )
    assert [e.type for e in events] == ["plan_approved", "tool_call", "tool_result", "answer", "verification", "done"]
    assert next(e for e in events if e.type == "answer").data["text"] == GOOD_ANSWER
    assert next(e for e in events if e.type == "verification").data["all_verified"] is True


def test_api_sse_emite_e_reemite_tool_discovered_no_cache(monkeypatch: pytest.MonkeyPatch):
    session = SimpleNamespace(
        list_tools=lambda: _async_val(SimpleNamespace(tools=[SimpleNamespace(name="agency_summary")]))
    )

    @asynccontextmanager
    async def fake_connect(_url: str | None = None):
        yield session

    async def fake_plan(question: str, *, session: Any, llm: Any) -> Plan:
        return Plan(
            run_id="run_b6000001",
            question=question,
            steps=[PlanStep(tool="agency_summary", args=NASA_ARGS, why="Fetch NASA")],
            assumptions=[],
            missing_capabilities=["US inflation CPI data"],
        )

    async def fake_execute(plan: Plan, *, session: Any, llm: Any, max_steps: int = 8, edited: bool = False):
        yield AgentEvent("plan_approved", {"run_id": plan.run_id, "edited": edited})
        yield AgentEvent("tool_call", {"step": 1, "tool": "agency_summary", "args": NASA_ARGS})
        yield AgentEvent("tool_result", {"step": 1, "tool": "agency_summary", "receipt_ids": ["rcpt_a1b2c3d4"], "summary": "ok"})
        yield AgentEvent(
            "tool_discovered",
            {
                "handle": "open-bls-cpi",
                "status": "live",
                "wellknown_url": "https://wellknown.network/agents/open-bls-cpi",
                "tools": ["get_cpi"],
            },
        )
        srv = DiscoveredServer(
            handle="open-bls-cpi",
            status="live",
            wellknown_url="https://wellknown.network/agents/open-bls-cpi",
            tools=["get_cpi"],
            availability_30d="100% (60/60 probes in 30d)",
        )
        yield AgentEvent(
            "answer",
            {
                "text": f"{GOOD_ANSWER}\n\n{format_suggestions([srv])}",
                "receipt_ids": ["rcpt_a1b2c3d4"],
                "receipt_base_url": "http://localhost:8000",
            },
        )
        yield AgentEvent("verification", {"all_verified": True, "items": []})
        yield AgentEvent("done", {"status": "ok"})

    monkeypatch.setattr(api, "connect", fake_connect)
    monkeypatch.setattr(api, "make_llm", lambda: object())
    monkeypatch.setattr(api, "plan_question", fake_plan)
    monkeypatch.setattr(api, "execute_plan", fake_execute)

    client = TestClient(api.create_app())
    ask1 = client.post("/ask", json={"question": "How did US inflation affect NASA's FY2025 budget?"}).json()
    assert ask1["plan"]["missing_capabilities"] == ["US inflation CPI data"]

    r1 = client.post(f"/approve/{ask1['run_id']}", json={})
    assert r1.status_code == 200
    assert "event: tool_discovered" in r1.text
    assert "Suggested external tools (not called, no SpendProof receipt):" in r1.text

    # Segunda chamada vem do cache e também reemite tool_discovered e preserva missing_capabilities.
    ask2 = client.post("/ask", json={"question": "How did US inflation affect NASA's FY2025 budget?"}).json()
    assert ask2["cached"] is True
    assert ask2["plan"]["missing_capabilities"] == ["US inflation CPI data"]
    r2 = client.post(f"/approve/{ask2['run_id']}", json={})
    assert "event: tool_discovered" in r2.text


def test_cli_render_plan_mostra_missing_capabilities():
    plan = Plan(
        run_id="run_b6000002",
        question="q",
        steps=[],
        assumptions=[],
        missing_capabilities=["US inflation CPI data"],
    )
    rendered = cli.render_plan(plan)
    assert "US inflation CPI data" in rendered


async def _collect(ait):
    return [item async for item in ait]


async def _async_val(v):
    return v
