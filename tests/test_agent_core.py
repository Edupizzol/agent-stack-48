"""Testes do núcleo (agent/core.py) e da CLI (agent/cli.py).

Sem rede: Gemini roteirizado + o MCP fake rodando em processo.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from agent import cli
from agent.core import Plan, PlanError, PlanStep, execute_plan, plan_question
from agent.dev.fake_server import create_server
from agent.llm import FunctionCall, LLMResponse, Message

NASA_ARGS = {
    "source": "usaspending",
    "agency": "NASA",
    "metric": "obligated",
    "period": {"type": "fiscal_year", "value": 2025},
}
PLAN_JSON = {
    "steps": [{"tool": "search_spending", "args": NASA_ARGS, "why": "Buscar o total obligated da NASA no FY2025"}],
    "assumptions": ["Interpretei 'spent' como obligated, FY2025"],
}
GOOD_ANSWER = "NASA obligated $25.38 billion in FY2025 (fiscal year) [rcpt_a1b2c3d4]."
BAD_ANSWER = "NASA obligated $30 billion in FY2025 (fiscal year) [rcpt_a1b2c3d4]."


class ScriptedLLM:
    """Gemini fake: devolve respostas de uma lista ou de uma função (índice, mensagens, tools)."""

    def __init__(self, script: list[LLMResponse] | Callable[[int, list[Message], Any], LLMResponse]):
        self.script = script
        self.calls: list[dict[str, Any]] = []

    async def generate(self, messages, tools, system, *, json_mode=False):
        i = len(self.calls)
        self.calls.append({"messages": list(messages), "tools": tools, "system": system, "json_mode": json_mode})
        if callable(self.script):
            return self.script(i, messages, tools)
        return self.script[i]


class SpySession:
    """Embrulha a sessão MCP e registra as chamadas de tool."""

    def __init__(self, session):
        self._s = session
        self.calls: list[str] = []

    async def list_tools(self):
        return await self._s.list_tools()

    async def call_tool(self, name, args=None, *a, **kw):
        self.calls.append(name)
        return await self._s.call_tool(name, args, *a, **kw)

    @property
    def non_verify_calls(self) -> list[str]:
        return [c for c in self.calls if c != "verify_answer"]


def with_session(scenario):
    """Roda ``scenario(spy)`` com o fake server em processo."""

    async def go():
        async with create_connected_server_and_client_session(create_server()) as session:
            return await scenario(SpySession(session))

    return asyncio.run(go())


def text(t: str) -> LLMResponse:
    return LLMResponse(text=t)


def call(name: str, args: dict[str, Any]) -> LLMResponse:
    return LLMResponse(function_calls=[FunctionCall(name=name, args=args)])


def make_plan(n_steps: int = 1) -> Plan:
    step = PlanStep(tool="search_spending", args=NASA_ARGS, why="x")
    return Plan(run_id="run_deadbeef", question="How much did NASA obligate in FY2025?", steps=[step] * n_steps, assumptions=[])


async def collect(plan: Plan, spy: SpySession, llm: ScriptedLLM, **kw):
    return [e async for e in execute_plan(plan, session=spy, llm=llm, **kw)]


# 3. plan_question não chama tools --------------------------------------------


def test_plan_question_nao_chama_nenhuma_tool():
    llm = ScriptedLLM([text(json.dumps(PLAN_JSON))])

    async def scenario(spy):
        plan = await plan_question("How much did NASA obligate in FY2025?", session=spy, llm=llm)
        assert spy.calls == []
        return plan

    plan = with_session(scenario)
    assert plan.run_id.startswith("run_") and len(plan.run_id) == 12
    assert plan.steps[0].tool == "search_spending" and plan.steps[0].args == NASA_ARGS
    assert plan.assumptions == ["Interpretei 'spent' como obligated, FY2025"]
    call_ = llm.calls[0]
    assert call_["json_mode"] is True and call_["tools"] is None
    assert "search_spending" in call_["messages"][0].text  # o modelo vê as tools disponíveis
    assert "verify_answer" not in call_["messages"][0].text


def test_plan_question_aceita_json_em_bloco_markdown_e_rejeita_tool_desconhecida():
    fenced = "```json\n" + json.dumps(PLAN_JSON) + "\n```"
    plan = with_session(lambda spy: plan_question("q", session=spy, llm=ScriptedLLM([text(fenced)])))
    assert len(plan.steps) == 1

    bad = {"steps": [{"tool": "hack_the_planet", "args": {}, "why": "x"}], "assumptions": []}
    for raw in (json.dumps(bad), "não é json"):

        async def scenario(spy, raw=raw):
            with pytest.raises(PlanError):
                await plan_question("q", session=spy, llm=ScriptedLLM([text(raw)]))

        with_session(scenario)


# 4. rejeitar -> zero chamadas de tool ----------------------------------------


def test_rejeitar_o_plano_nao_chama_nenhuma_tool_nem_execute_plan(monkeypatch):
    llm = ScriptedLLM([text(json.dumps(PLAN_JSON))])
    out: list[str] = []

    async def reject(plan):
        return None

    def boom(*a, **k):
        raise AssertionError("execute_plan não pode rodar depois de rejeitar")

    monkeypatch.setattr(cli, "execute_plan", boom)

    async def scenario(spy):
        code = await cli.run("q", session=spy, llm=llm, approve=reject, out=out.append)
        return code, spy.calls

    code, calls = with_session(scenario)
    assert code == 0 and calls == []
    assert len(llm.calls) == 1  # só o planejamento
    assert "rejeitado" in out[-1]


# 5. aprovar -> eventos na ordem certa ---------------------------------------


def test_aprovar_emite_eventos_na_ordem_e_verifica():
    llm = ScriptedLLM([text(GOOD_ANSWER)])

    async def scenario(spy):
        return await collect(make_plan(), spy, llm), spy

    events, spy = with_session(scenario)
    assert [e.type for e in events] == ["plan_approved", "tool_call", "tool_result", "answer", "verification", "done"]
    by = {e.type: e.data for e in events}
    assert by["plan_approved"] == {"run_id": "run_deadbeef", "edited": False}
    assert by["tool_call"] == {"step": 1, "tool": "search_spending", "args": NASA_ARGS}
    assert by["tool_result"]["receipt_ids"] == ["rcpt_a1b2c3d4"] and by["tool_result"]["step"] == 1
    assert "obligat" in by["tool_result"]["summary"].lower()
    assert by["answer"]["receipt_ids"] == ["rcpt_a1b2c3d4"] and by["answer"]["text"] == GOOD_ANSWER
    assert by["answer"]["receipt_base_url"]
    assert by["verification"]["all_verified"] is True
    assert by["verification"]["items"][0]["status"] == "verified"
    assert by["done"] == {"status": "ok"}
    assert spy.calls == ["search_spending", "verify_answer"]
    # o modelo recebe o resultado do passo e NÃO recebe verify_answer como tool
    first = llm.calls[0]
    assert "rcpt_a1b2c3d4" in first["messages"][0].text
    assert "verify_answer" not in {d.name for d in first["tools"]}
    assert "search_spending" in {d.name for d in first["tools"]}


def test_plan_approved_reflete_edited():
    events = with_session(lambda spy: collect(make_plan(), spy, ScriptedLLM([text(GOOD_ANSWER)]), edited=True))
    assert events[0].data["edited"] is True


def test_modelo_pode_chamar_tool_extra_para_completar_a_resposta():
    ou = {**NASA_ARGS, "metric": "outlay"}
    llm = ScriptedLLM([
        call("search_spending", ou),
        text("NASA obligated $25.38 billion [rcpt_a1b2c3d4] and outlays were $24.05 billion [rcpt_b2c3d4e5] in FY2025."),
    ])
    events = with_session(lambda spy: collect(make_plan(), spy, llm))
    assert [e.type for e in events] == [
        "plan_approved", "tool_call", "tool_result", "tool_call", "tool_result", "answer", "verification", "done",
    ]
    assert [e.data["step"] for e in events if e.type == "tool_call"] == [1, 2]
    assert events[-2].data["all_verified"] is True
    # a resposta da tool volta para o modelo como function response
    assert llm.calls[1]["messages"][-1].function_responses[0].name == "search_spending"


def test_erro_de_tool_vai_para_o_modelo_e_o_agente_diz_que_nao_achou():
    bad_metric = {**NASA_ARGS, "metric": "pago"}
    plan = Plan("run_deadbeef", "q", [PlanStep("search_spending", bad_metric, "x")], [])
    llm = ScriptedLLM([text("I did not find that metric for NASA.")])
    events = with_session(lambda spy: collect(plan, spy, llm))
    result = next(e for e in events if e.type == "tool_result")
    assert result.data["receipt_ids"] == [] and result.data["summary"].startswith("erro:")
    assert '"error"' in llm.calls[0]["messages"][0].text
    assert events[-1].data == {"status": "ok"} and events[-2].data["all_verified"] is True


# 6. max_steps -----------------------------------------------------------------


def test_max_steps_limita_as_chamadas_de_tool_do_modelo():
    def always_call(i, messages, tools):
        return call("search_spending", NASA_ARGS) if tools else text("I did not find more data.")

    llm = ScriptedLLM(always_call)

    async def scenario(spy):
        return await collect(make_plan(2), spy, llm, max_steps=3), spy

    events, spy = with_session(scenario)
    assert len(spy.non_verify_calls) == 3
    assert len([e for e in events if e.type == "tool_call"]) == 3
    assert events[-1].data == {"status": "ok"}
    # no limite, o modelo deixa de receber tools e é avisado
    assert llm.calls[-1]["tools"] is None
    assert "limit" in llm.calls[-1]["messages"][-1].text


def test_max_steps_corta_tambem_os_passos_do_plano():
    llm = ScriptedLLM([text("I did not find more data.")])

    async def scenario(spy):
        return await collect(make_plan(5), spy, llm, max_steps=2), spy

    events, spy = with_session(scenario)
    assert len(spy.non_verify_calls) == 2
    assert "3 plan step(s) were skipped" in llm.calls[0]["messages"][0].text


def test_chamadas_em_lote_acima_do_limite_recebem_erro_sem_executar():
    batch = LLMResponse(function_calls=[FunctionCall("search_spending", NASA_ARGS) for _ in range(3)])
    llm = ScriptedLLM([batch, text("I did not find more data.")])
    events, spy = with_session(lambda spy: _both(spy, llm))
    assert len(spy.non_verify_calls) == 2
    responses = llm.calls[1]["messages"][-1].function_responses
    assert len(responses) == 3 and "step limit" in responses[-1].response["error"]


async def _both(spy, llm):
    return await collect(make_plan(1), spy, llm, max_steps=2), spy


# 7. número inventado -> o agente corrige -------------------------------------


def test_numero_inventado_e_corrigido_numa_segunda_tentativa():
    llm = ScriptedLLM([text(BAD_ANSWER), text(GOOD_ANSWER)])

    async def scenario(spy):
        return await collect(make_plan(), spy, llm), spy

    events, spy = with_session(scenario)
    assert spy.calls.count("verify_answer") == 2
    assert [e.type for e in events].count("answer") == 1
    answer = next(e for e in events if e.type == "answer").data
    verification = next(e for e in events if e.type == "verification").data
    assert answer["text"] == GOOD_ANSWER
    assert verification["all_verified"] is True
    # o pedido de correção cita o número rejeitado e o motivo
    correction = llm.calls[1]["messages"][-1].text
    assert "$30 billion" in correction and "value_mismatch" in correction
    assert llm.calls[1]["messages"][-2].text == BAD_ANSWER  # o rascunho vai no histórico


def test_correcao_so_tenta_uma_vez_e_reporta_nao_verificado():
    llm = ScriptedLLM([text(BAD_ANSWER), text(BAD_ANSWER), text(GOOD_ANSWER)])
    events, spy = with_session(lambda spy: _run_and_spy(spy, llm))
    verification = next(e for e in events if e.type == "verification").data
    assert verification["all_verified"] is False
    assert verification["items"][0]["reason"] == "value_mismatch"
    assert spy.calls.count("verify_answer") == 2 and len(llm.calls) == 2
    assert events[-1].data == {"status": "ok"}


async def _run_and_spy(spy, llm):
    return await collect(make_plan(), spy, llm), spy


def test_erro_emite_error_e_depois_done():
    class Boom:
        async def generate(self, *a, **k):
            raise RuntimeError("API fora do ar")

    events = with_session(lambda spy: collect(make_plan(), spy, Boom()))
    assert events[-2].type == "error" and "API fora do ar" in events[-2].data["message"]
    assert events[-1].type == "done" and events[-1].data == {"status": "error"}
    assert "answer" not in [e.type for e in events]


# CLI ----------------------------------------------------------------------------


def test_cli_run_com_aprovacao_imprime_resposta_recibos_e_verificacao():
    out: list[str] = []
    llm = ScriptedLLM([text(json.dumps(PLAN_JSON)), text(GOOD_ANSWER)])

    async def scenario(spy):
        return await cli.run("q", session=spy, llm=llm, approve=cli.approve_all, out=out.append, verbose=True)

    assert with_session(scenario) == 0
    blob = "\n".join(out)
    assert "Resposta:" in blob and "[rcpt_a1b2c3d4]" in blob and "obligated" in blob and "FY2025" in blob
    assert "/r/rcpt_a1b2c3d4" in blob and "todos os números verificados" in blob
    assert "[evento] tool_call" in blob and "[evento] done" in blob


def test_cli_run_devolve_1_em_erro():
    out: list[str] = []

    class Boom:
        calls = 0

        async def generate(self, *a, **k):
            Boom.calls += 1
            if Boom.calls == 1:
                return text(json.dumps(PLAN_JSON))
            raise RuntimeError("falhou")

    code = with_session(lambda spy: cli.run("q", session=spy, llm=Boom(), approve=cli.approve_all, out=out.append))
    assert code == 1 and any("Erro: falhou" in line for line in out)


def _approver(monkeypatch, inputs: list[str]):
    monkeypatch.delenv("EDITOR", raising=False)
    monkeypatch.delenv("VISUAL", raising=False)
    feed = iter(inputs)
    return cli.make_interactive_approver(input_fn=lambda prompt: next(feed), out=lambda s: None)


def test_aprovador_interativo_aprovar_rejeitar_e_editar_inline(monkeypatch):
    plan = make_plan()
    assert asyncio.run(_approver(monkeypatch, ["a"])(plan)) is plan
    assert asyncio.run(_approver(monkeypatch, ["r"])(plan)) is None

    edited = {"steps": [{"tool": "agency_summary", "args": {**NASA_ARGS, "metric": "outlay"}, "why": "editado"}], "assumptions": ["x"]}
    result = asyncio.run(_approver(monkeypatch, ["e", json.dumps(edited), "a"])(plan))
    assert result.run_id == plan.run_id and result.steps[0].tool == "agency_summary"
    assert result.assumptions == ["x"]


def test_aprovador_edicao_invalida_mantem_o_plano_anterior(monkeypatch):
    plan = make_plan()
    result = asyncio.run(_approver(monkeypatch, ["e", "{não é json", "a"])(plan))
    assert result is plan


def test_main_sem_gemini_api_key_falha_com_mensagem(monkeypatch, capsys):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    assert cli.main(["pergunta", "--yes"]) == 1
    assert "GEMINI_API_KEY" in capsys.readouterr().err
