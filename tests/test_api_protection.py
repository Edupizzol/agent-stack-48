"""A12 (#38 e #39): proteções da demo pública em agent/api.py.

Rate limit por IP, cota do Gemini esgotada (429 amigável), timeouts,
healthcheck profundo com cache e cache de respostas verificadas. Sem rede.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from google.genai import errors

import agent.api as api
from agent import llm as llm_mod
from agent.core import AgentEvent, Plan
from agent.errors import QUOTA_MESSAGE, TIMEOUT_MESSAGE
from agent.llm import GeminiLLM
from tests.test_api import FakeSession, make_sample_plan, parse_sse

QUESTION = "How much did NASA obligate in FY2025?"
# Desliga o teto global e o limite por navegador, para testar só o limite por IP.
NO_DEMO_LIMITS = {
    "SPENDPROOF_DEMO_LIMIT_PER_MINUTE": "0",
    "SPENDPROOF_DEMO_LIMIT_PER_HOUR": "0",
    "SPENDPROOF_BROWSER_RATE_LIMIT": "0",
}


def _quota_error() -> errors.APIError:
    return errors.APIError(
        429,
        {
            "error": {
                "code": 429,
                "message": "You exceeded your current quota. quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                "status": "RESOURCE_EXHAUSTED",
            }
        },
    )


def _events(all_verified: bool = True) -> list[AgentEvent]:
    return [
        AgentEvent("tool_call", {"step": 1, "tool": "search_spending", "args": {"agency": "NASA"}}),
        AgentEvent(
            "tool_result",
            {"step": 1, "tool": "search_spending", "receipt_ids": ["rcpt_a1b2c3d4"], "summary": "$25.38B"},
        ),
        AgentEvent(
            "answer",
            {
                "text": "NASA obligated $25.38B [rcpt_a1b2c3d4].",
                "receipt_ids": ["rcpt_a1b2c3d4"],
                "receipt_base_url": "http://localhost:8000",
            },
        ),
        AgentEvent(
            "verification",
            {
                "all_verified": all_verified,
                "items": [
                    {
                        "text_span": "$25.38B",
                        "value": 25.38e9,
                        "currency": "USD",
                        "metric": "obligated",
                        "status": "verified" if all_verified else "unverified",
                        "receipt_id": "rcpt_a1b2c3d4",
                        "reason": None if all_verified else "value_mismatch",
                    }
                ],
            },
        ),
    ]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    for name in (
        "SPENDPROOF_RATE_LIMIT", "SPENDPROOF_RATE_WINDOW_SECONDS", "SPENDPROOF_TRUSTED_PROXY_HOPS",
        "SPENDPROOF_ASK_TIMEOUT", "SPENDPROOF_RUN_TIMEOUT", "SPENDPROOF_ANSWER_CACHE",
        "SPENDPROOF_ANSWER_CACHE_TTL", "SPENDPROOF_HEALTH_CACHE_TTL", "SPENDPROOF_BROWSER_RATE_LIMIT",
        "SPENDPROOF_DEMO_LIMIT_PER_MINUTE", "SPENDPROOF_DEMO_LIMIT_PER_HOUR",
    ):
        monkeypatch.delenv(name, raising=False)

    state = SimpleNamespace(
        session=FakeSession(),
        plan_calls=0,
        llm_calls=0,
        connect_calls=0,
        executed=[],
        all_verified=True,
    )

    @asynccontextmanager
    async def fake_connect(url: str | None = None):
        state.connect_calls += 1
        yield state.session

    def fake_make_llm() -> Any:
        state.llm_calls += 1
        return object()

    async def fake_plan_question(question: str, *, session: Any, llm: Any) -> Plan:
        state.plan_calls += 1
        return make_sample_plan(run_id=f"run_{state.plan_calls:08x}", question=question)

    async def fake_execute_plan(plan: Plan, *, session: Any, llm: Any, max_steps: int = 8, edited: bool = False):
        state.executed.append(plan)
        yield AgentEvent("plan_approved", {"run_id": plan.run_id, "edited": edited})
        for event in _events(state.all_verified):
            yield event
        yield AgentEvent("done", {"status": "ok"})

    monkeypatch.setattr(api, "connect", fake_connect)
    monkeypatch.setattr(api, "make_llm", fake_make_llm)
    monkeypatch.setattr(api, "plan_question", fake_plan_question)
    monkeypatch.setattr(api, "execute_plan", fake_execute_plan)

    def build(**env_vars: str) -> TestClient:
        for key, value in env_vars.items():
            monkeypatch.setenv(key, value)
        state.app = api.create_app(cors_origins="off")
        return TestClient(state.app)

    state.build = build
    state.client = build()
    return state


# ---------------------------------------------------------------------------
# Rate limit
# ---------------------------------------------------------------------------


def test_rajada_de_30_pedidos_recebe_429_nos_excedentes(env: SimpleNamespace) -> None:
    client = env.build(SPENDPROOF_ANSWER_CACHE="0", **NO_DEMO_LIMITS)
    codes = [client.post("/ask", json={"question": f"NASA {i}?"}).status_code for i in range(30)]
    assert codes[:10] == [200] * 10
    assert codes[10:] == [429] * 20
    assert env.plan_calls == 10  # os excedentes não chegaram ao modelo

    resp = client.post("/ask", json={"question": "mais uma?"})
    assert resp.status_code == 429
    assert resp.headers["content-type"].startswith("application/json")
    assert "Tente de novo em" in resp.json()["detail"]
    assert 1 <= int(resp.headers["retry-after"]) <= 60
    # A API continua de pé para o resto.
    assert client.get("/health").json() == {"status": "ok"}


def test_rate_limit_configuravel_e_separado_por_rota(env: SimpleNamespace) -> None:
    client = env.build(SPENDPROOF_RATE_LIMIT="2")
    r1 = client.post("/ask", json={"question": "a?"}).json()["run_id"]
    r2 = client.post("/ask", json={"question": "b?"}).json()["run_id"]
    assert client.post("/ask", json={"question": "c?"}).status_code == 429
    # /approve tem o próprio limite.
    assert client.post(f"/approve/{r1}", json={}).status_code == 200
    assert client.post(f"/approve/{r2}", json={}).status_code == 200
    blocked = client.post(f"/approve/{r1}", json={})
    assert blocked.status_code == 429
    assert "/approve" in blocked.json()["detail"]


def test_rate_limit_zero_desliga(env: SimpleNamespace) -> None:
    client = env.build(SPENDPROOF_RATE_LIMIT="0", SPENDPROOF_ANSWER_CACHE="0", **NO_DEMO_LIMITS)
    assert all(client.post("/ask", json={"question": f"q{i}"}).status_code == 200 for i in range(25))


def test_rate_limiter_janela_deslizante() -> None:
    now = [0.0]
    limiter = api.RateLimiter(2, 60, clock=lambda: now[0])
    assert limiter.hit("ip") is None
    now[0] = 10
    assert limiter.hit("ip") is None
    assert limiter.hit("ip") == pytest.approx(50)
    assert limiter.hit("outro") is None
    now[0] = 61  # o primeiro saiu da janela
    assert limiter.hit("ip") is None


def test_sem_proxy_confiavel_ignora_x_forwarded_for(env: SimpleNamespace) -> None:
    client = env.build(SPENDPROOF_RATE_LIMIT="2", SPENDPROOF_ANSWER_CACHE="0")
    codes = [
        client.post("/ask", json={"question": "q"}, headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code
        for i in range(4)
    ]
    # Trocar o cabeçalho não burla o limite.
    assert codes == [200, 200, 429, 429]


def test_atras_do_proxy_usa_o_ip_que_o_proxy_acrescentou(env: SimpleNamespace) -> None:
    client = env.build(SPENDPROOF_RATE_LIMIT="2", SPENDPROOF_TRUSTED_PROXY_HOPS="1", SPENDPROOF_ANSWER_CACHE="0")

    def ask(xff: str) -> int:
        return client.post("/ask", json={"question": "q"}, headers={"X-Forwarded-For": xff}).status_code

    # Clientes diferentes atrás do mesmo proxy têm limites separados.
    assert [ask("203.0.113.1"), ask("203.0.113.1"), ask("203.0.113.1")] == [200, 200, 429]
    assert ask("203.0.113.2") == 200
    # Valor forjado à esquerda não muda o IP: o proxy acrescenta o real à direita.
    assert ask("1.2.3.4, 203.0.113.1") == 429
    assert ask("5.6.7.8, 203.0.113.1") == 429


def test_client_ip_com_varios_proxies() -> None:
    def req(xff: str | None, peer: str = "172.16.0.1") -> Any:
        headers = {"x-forwarded-for": xff} if xff is not None else {}
        return SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers)

    assert api.client_ip(req("9.9.9.9"), 0) == ("172.16.0.1", "peer")
    assert api.client_ip(req(None), 1) == ("172.16.0.1", "peer")
    assert api.client_ip(req("forjado, 9.9.9.9"), 1) == ("9.9.9.9", "x-forwarded-for")
    assert api.client_ip(req("forjado, 9.9.9.9, 10.0.0.2"), 2) == ("9.9.9.9", "x-forwarded-for")
    assert api.client_ip(req("9.9.9.9"), 3) == ("9.9.9.9", "x-forwarded-for")


# ---------------------------------------------------------------------------
# Cota do Gemini (#38, item 6)
# ---------------------------------------------------------------------------


class _McpSession(FakeSession):
    """Sessão com tools completas (descrição e schema), como o MCP de verdade."""

    def __init__(self) -> None:
        super().__init__()
        schema = {"type": "object", "properties": {"agency": {"type": "string"}}}
        self._tools = [
            SimpleNamespace(name=t.name, description=f"tool {t.name}", inputSchema=schema) for t in self._tools
        ]

    async def call_tool(self, name: str, args: dict[str, Any] | None = None) -> Any:
        self.called_tools.append(name)
        return SimpleNamespace(
            structuredContent={"result": {"total": 1}, "receipt_ids": ["rcpt_a1b2c3d4"]},
            content=[],
            isError=False,
        )


class _AlwaysQuota:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
        self.calls.append(model)
        raise _quota_error()


def _gemini_sem_cota(monkeypatch: pytest.MonkeyPatch) -> _AlwaysQuota:
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.setenv("GEMINI_MODEL", "m1")
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "m2")
    llm_mod._COOLDOWN_UNTIL.clear()
    fake = _AlwaysQuota()

    def make() -> GeminiLLM:
        llm = GeminiLLM()
        llm._client = SimpleNamespace(aio=SimpleNamespace(models=fake))
        return llm

    monkeypatch.setattr(api, "make_llm", make)
    return fake


def test_ask_com_gemini_sem_cota_devolve_429_amigavel(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.core import plan_question

    fake = _gemini_sem_cota(monkeypatch)
    env.session = _McpSession()
    monkeypatch.setattr(api, "plan_question", plan_question)  # o planejamento de verdade
    resp = env.client.post("/ask", json={"question": QUESTION})
    assert resp.status_code == 429
    assert resp.json() == {"detail": QUOTA_MESSAGE}
    assert "RESOURCE_EXHAUSTED" not in resp.text
    assert fake.calls == ["m1", "m2"]  # tentou os dois modelos antes de desistir
    llm_mod._COOLDOWN_UNTIL.clear()


def test_ask_cota_dentro_de_exception_group(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(question: str, *, session: Any, llm: Any) -> Plan:
        raise BaseExceptionGroup("unhandled errors in a TaskGroup", [ExceptionGroup("inner", [_quota_error()])])

    monkeypatch.setattr(api, "plan_question", boom)
    resp = env.client.post("/ask", json={"question": QUESTION})
    assert resp.status_code == 429
    assert resp.json()["detail"] == QUOTA_MESSAGE


def test_ask_outro_erro_continua_502_com_a_causa_real(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(question: str, *, session: Any, llm: Any) -> Plan:
        raise ExceptionGroup("tg", [ConnectionError("MCP fora do ar")])

    monkeypatch.setattr(api, "plan_question", boom)
    resp = env.client.post("/ask", json={"question": QUESTION})
    assert resp.status_code == 502
    assert "MCP fora do ar" in resp.json()["detail"]


def test_approve_com_gemini_sem_cota_manda_erro_limpo(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.core import execute_plan

    run_id = env.client.post("/ask", json={"question": QUESTION}).json()["run_id"]
    _gemini_sem_cota(monkeypatch)

    env.session = _McpSession()
    monkeypatch.setattr(api, "execute_plan", execute_plan)  # a execução de verdade
    events = parse_sse(env.client.post(f"/approve/{run_id}", json={}).text)
    types = [t for t, _ in events]
    assert types[-2:] == ["error", "done"]
    assert events[-2][1] == {"message": QUOTA_MESSAGE}
    assert events[-1][1] == {"status": "error"}
    assert env.session.called_tools == ["search_spending"]  # o plano rodou; o modelo é que falhou
    llm_mod._COOLDOWN_UNTIL.clear()


def test_approve_excecao_de_cota_em_group_vira_mensagem_limpa(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = env.client.post("/ask", json={"question": QUESTION}).json()["run_id"]

    async def boom(plan: Plan, **kwargs: Any):
        yield AgentEvent("plan_approved", {"run_id": plan.run_id, "edited": False})
        raise ExceptionGroup("tg", [_quota_error()])

    monkeypatch.setattr(api, "execute_plan", boom)
    events = parse_sse(env.client.post(f"/approve/{run_id}", json={}).text)
    assert events[1] == ("error", {"message": QUOTA_MESSAGE})


# ---------------------------------------------------------------------------
# Timeouts
# ---------------------------------------------------------------------------


def test_ask_que_demora_demais_devolve_504(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(question: str, *, session: Any, llm: Any) -> Plan:
        await asyncio.sleep(5)
        raise AssertionError("não deveria terminar")

    monkeypatch.setattr(api, "plan_question", slow)
    client = env.build(SPENDPROOF_ASK_TIMEOUT="0.05")
    resp = client.post("/ask", json={"question": QUESTION})
    assert resp.status_code == 504
    assert resp.json() == {"detail": TIMEOUT_MESSAGE}


def test_execucao_que_demora_demais_vira_erro_amigavel(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(plan: Plan, **kwargs: Any):
        yield AgentEvent("plan_approved", {"run_id": plan.run_id, "edited": False})
        await asyncio.sleep(5)
        yield AgentEvent("done", {"status": "ok"})

    monkeypatch.setattr(api, "execute_plan", slow)
    client = env.build(SPENDPROOF_RUN_TIMEOUT="0.05")
    run_id = client.post("/ask", json={"question": QUESTION}).json()["run_id"]
    events = parse_sse(client.post(f"/approve/{run_id}", json={}).text)
    assert [t for t, _ in events] == ["plan_approved", "error", "done"]
    assert events[1][1] == {"message": TIMEOUT_MESSAGE}


# ---------------------------------------------------------------------------
# Healthcheck profundo
# ---------------------------------------------------------------------------


class _PingLLM:
    def __init__(self, counter: list[int], exc: Exception | None = None) -> None:
        self.counter = counter
        self.exc = exc
        self.last_model = "m-ok"

    async def generate(self, messages: Any, tools: Any, system: str, **kwargs: Any) -> Any:
        self.counter[0] += 1
        if self.exc:
            raise self.exc
        return SimpleNamespace(text="ok")


def test_health_deep_ok_e_em_cache(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    pings = [0]
    monkeypatch.setattr(api, "make_llm", lambda: _PingLLM(pings))
    client = env.build()
    first = client.get("/health/deep")
    assert first.status_code == 200
    body = first.json()
    assert body["status"] == "ok"
    assert body["mcp"]["ok"] and body["mcp"]["tools"] == 4
    assert body["gemini"] == {"ok": True, "model": "m-ok", "latency_ms": body["gemini"]["latency_ms"]}
    assert body["cached"] is False
    assert body["client"] == {"ip": "testclient", "source": "peer"}

    for _ in range(5):
        again = client.get("/health/deep").json()
        assert again["cached"] is True
    assert pings[0] == 1  # só uma chamada ao Gemini
    assert env.connect_calls == 1


def test_health_deep_refaz_depois_do_ttl(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    pings = [0]
    monkeypatch.setattr(api, "make_llm", lambda: _PingLLM(pings))
    client = env.build(SPENDPROOF_HEALTH_CACHE_TTL="0")
    client.get("/health/deep")
    client.get("/health/deep")
    assert pings[0] == 2


def test_health_deep_comeca_pelo_primeiro_modelo_fora_do_descanso(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent import llm as llm_mod

    calls: list[str] = []

    async def generate_content(*, model: str, contents: Any, config: Any) -> Any:
        calls.append(model)
        part = SimpleNamespace(text="ok", thought=False, function_call=None)
        return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])

    def make() -> Any:
        llm = llm_mod.GeminiLLM()
        llm._client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
        return llm

    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.setenv("GEMINI_MODEL", "m1")
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "m2,m3")
    monkeypatch.setattr(llm_mod, "_COOLDOWN_UNTIL", {"m1": llm_mod.time.monotonic() + 600})
    monkeypatch.setattr(api, "make_llm", make)
    body = env.build().get("/health/deep").json()
    assert calls == ["m2"]  # não gasta chamada com o principal em descanso
    assert body["gemini"]["ok"] is True
    assert body["gemini"]["model"] == "m2"
    assert body["gemini"]["tried_first"] == "m2"
    assert body["gemini"]["cooling_down"] == ["m1"]


def test_health_deep_degradado(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    pings = [0]
    monkeypatch.setattr(api, "make_llm", lambda: _PingLLM(pings, _quota_error()))

    @asynccontextmanager
    async def broken_connect(url: str | None = None):
        raise ExceptionGroup("tg", [ConnectionError("connection refused")])
        yield  # pragma: no cover

    monkeypatch.setattr(api, "connect", broken_connect)
    client = env.build()
    resp = client.get("/health/deep")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["mcp"] == {"ok": False, "detail": "connection refused"}
    assert body["gemini"]["ok"] is False
    assert body["gemini"]["reason"] == "quota"
    assert body["gemini"]["detail"] == QUOTA_MESSAGE


def test_health_simples_nao_muda(env: SimpleNamespace) -> None:
    assert env.client.get("/health").json() == {"status": "ok"}
    assert env.connect_calls == 0


# ---------------------------------------------------------------------------
# Cache de respostas (#38, item 8)
# ---------------------------------------------------------------------------


def _ask_and_approve(client: TestClient, question: str, **body: Any) -> tuple[dict, list]:
    ask = client.post("/ask", json={"question": question})
    assert ask.status_code == 200, ask.text
    data = ask.json()
    events = parse_sse(client.post(f"/approve/{data['run_id']}", json=body).text)
    return data, events


def test_pergunta_repetida_nao_chama_o_gemini(env: SimpleNamespace) -> None:
    first_ask, first = _ask_and_approve(env.client, QUESTION)
    assert first_ask["cached"] is False
    answer = dict(first)["answer"]
    assert answer["cached"] is False
    calls = (env.plan_calls, env.llm_calls, env.connect_calls, len(env.executed))
    assert calls == (1, 2, 2, 1)

    # Mesma pergunta com outra caixa e espaços extras.
    second_ask, second = _ask_and_approve(env.client, "  how much DID nasa   obligate in fy2025? ")
    assert (env.plan_calls, env.llm_calls, env.connect_calls, len(env.executed)) == calls
    assert second_ask["cached"] is True
    assert second_ask["run_id"] != first_ask["run_id"]
    assert second_ask["plan"]["steps"] == first_ask["plan"]["steps"]
    assert second_ask["plan"]["assumptions"] == first_ask["plan"]["assumptions"]

    assert [t for t, _ in second] == [t for t, _ in first]
    assert second[0][1] == {"run_id": second_ask["run_id"], "edited": False, "cached": True}
    cached_answer = dict(second)["answer"]
    assert cached_answer["cached"] is True and cached_answer["cached_at"]
    assert cached_answer["receipt_ids"] == answer["receipt_ids"] == ["rcpt_a1b2c3d4"]
    assert cached_answer["text"] == answer["text"]
    assert dict(second)["verification"]["all_verified"] is True
    assert second[-1] == ("done", {"status": "ok"})


def test_resposta_nao_verificada_nao_entra_no_cache(env: SimpleNamespace) -> None:
    env.all_verified = False
    _ask_and_approve(env.client, QUESTION)
    second_ask, _ = _ask_and_approve(env.client, QUESTION)
    assert second_ask["cached"] is False
    assert env.plan_calls == 2


def test_plano_editado_nao_entra_no_cache_e_cache_editado_executa(env: SimpleNamespace) -> None:
    edited = {"plan": {"steps": [{"tool": "agency_summary", "args": {"agency": "NASA"}, "why": "x"}], "assumptions": []}}
    _ask_and_approve(env.client, QUESTION, **edited)
    assert env.client.post("/ask", json={"question": QUESTION}).json()["cached"] is False

    # Agora uma resposta cacheada; se o humano editar o plano, executa de verdade.
    _ask_and_approve(env.client, "outra pergunta")
    executed = len(env.executed)
    ask = env.client.post("/ask", json={"question": "outra pergunta"}).json()
    assert ask["cached"] is True
    events = parse_sse(env.client.post(f"/approve/{ask['run_id']}", json=edited).text)
    assert len(env.executed) == executed + 1
    assert events[0][1]["edited"] is True
    assert dict(events)["answer"]["cached"] is False


def test_cache_de_resposta_rejeitar_e_reaprovar(env: SimpleNamespace) -> None:
    _ask_and_approve(env.client, QUESTION)
    run_id = env.client.post("/ask", json={"question": QUESTION}).json()["run_id"]
    assert env.client.post(f"/reject/{run_id}").status_code == 200
    assert env.client.post(f"/approve/{run_id}", json={}).status_code == 409


def test_cache_de_resposta_desligado(env: SimpleNamespace) -> None:
    client = env.build(SPENDPROOF_ANSWER_CACHE="0")
    _ask_and_approve(client, QUESTION)
    assert client.post("/ask", json={"question": QUESTION}).json()["cached"] is False
    assert env.plan_calls == 2


def test_answer_cache_expira() -> None:
    now = [0.0]
    cache = api.AnswerCache(ttl=6 * 3600, clock=lambda: now[0])
    cache.put("Q?", {"steps": [], "assumptions": []}, [], None)
    now[0] = 6 * 3600 - 1
    assert cache.get("  q? ") is not None
    now[0] = 6 * 3600 + 1
    assert cache.get("q?") is None


def test_answer_cache_limita_tamanho() -> None:
    cache = api.AnswerCache(ttl=0, max_entries=2)
    for q in ("a", "b", "c"):
        cache.put(q, {"steps": [], "assumptions": []}, [], None)
    assert cache.get("a") is None
    assert cache.get("b") is not None and cache.get("c") is not None


# ---------------------------------------------------------------------------
# Teto global da demo e limite por navegador (#39)
# ---------------------------------------------------------------------------


def test_teto_global_barra_a_setima_pergunta_nova_no_minuto(env: SimpleNamespace) -> None:
    # Limite por IP e por navegador desligados: só o teto global vale.
    client = env.build(SPENDPROOF_RATE_LIMIT="0", SPENDPROOF_BROWSER_RATE_LIMIT="0")
    codes = [client.post("/ask", json={"question": f"pergunta nova {i}?"}).status_code for i in range(7)]
    assert codes == [200] * 6 + [429]
    assert env.plan_calls == 6  # a 7ª não chegou ao Gemini

    resp = client.post("/ask", json={"question": "mais uma nova?"})
    assert resp.status_code == 429
    assert resp.json()["detail"] == (
        "A demo está com muita procura agora; tente em 1 minuto. "
        "Perguntas de exemplo continuam respondendo na hora."
    )
    assert 1 <= int(resp.headers["retry-after"]) <= 60
    # Pessoas diferentes (outro navegador) dividem o mesmo teto.
    other = TestClient(env.app)
    assert other.post("/ask", json={"question": "de outro navegador?"}).status_code == 429


def test_cache_hit_passa_com_o_teto_estourado(env: SimpleNamespace) -> None:
    client = env.build(
        SPENDPROOF_RATE_LIMIT="0", SPENDPROOF_BROWSER_RATE_LIMIT="0", SPENDPROOF_DEMO_LIMIT_PER_MINUTE="1"
    )
    first = client.post("/ask", json={"question": QUESTION})
    assert first.status_code == 200 and first.json()["cached"] is False
    with client.stream("POST", f"/approve/{first.json()['run_id']}") as resp:
        assert resp.status_code == 200
        "".join(resp.iter_text())
    # O teto (1/min) já foi usado: pergunta nova é barrada...
    assert client.post("/ask", json={"question": "outra pergunta?"}).status_code == 429
    # ...mas a repetida vem do cache, sem Gemini, e responde.
    again = client.post("/ask", json={"question": QUESTION})
    assert again.status_code == 200 and again.json()["cached"] is True
    with client.stream("POST", f"/approve/{again.json()['run_id']}") as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())
    assert '"cached": true' in body
    assert env.plan_calls == 1


def test_health_deep_mostra_o_teto_global(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    client = env.build(SPENDPROOF_DEMO_LIMIT_PER_MINUTE="6", SPENDPROOF_DEMO_LIMIT_PER_HOUR="40")
    before = client.get("/health/deep").json()["demo_quota"]  # já põe o health em cache
    assert before["minute"] == {"limit": 6, "used": 0, "remaining": 6}
    for i in range(2):
        assert client.post("/ask", json={"question": f"q{i}"}).status_code == 200
    body = client.get("/health/deep").json()
    assert body["cached"] is True  # o teto é calculado por requisição, fora do cache
    assert body["demo_quota"] == {
        "minute": {"limit": 6, "used": 2, "remaining": 4},
        "hour": {"limit": 40, "used": 2, "remaining": 38},
    }


def test_cookie_limita_por_navegador(env: SimpleNamespace) -> None:
    client = env.build(
        SPENDPROOF_RATE_LIMIT="0",
        SPENDPROOF_BROWSER_RATE_LIMIT="2",
        SPENDPROOF_DEMO_LIMIT_PER_MINUTE="0",
        SPENDPROOF_DEMO_LIMIT_PER_HOUR="0",
    )
    first = client.post("/ask", json={"question": "a?"})
    assert first.status_code == 200
    assert api.BROWSER_COOKIE in first.cookies  # o primeiro pedido recebe o cookie
    assert client.post("/ask", json={"question": "b?"}).status_code == 200
    blocked = client.post("/ask", json={"question": "c?"})
    assert blocked.status_code == 429
    assert "navegador" in blocked.json()["detail"]
    # Outro navegador (sem o cookie) tem o próprio limite.
    other = TestClient(env.app)
    assert other.post("/ask", json={"question": "d?"}).status_code == 200


def test_demo_quota_janela_por_minuto_e_por_hora() -> None:
    now = [0.0]
    quota = api.DemoQuota([("minute", 2, 60), ("hour", 3, 3600)], clock=lambda: now[0])
    assert quota.acquire() is None and quota.acquire() is None
    assert quota.acquire() == pytest.approx(60)
    now[0] = 61
    assert quota.acquire() is None  # minuto liberou; hora agora cheia (3)
    now[0] = 200
    assert quota.acquire() == pytest.approx(3400)  # libera quando o 1º pedido sai da hora
    assert quota.status() == {
        "minute": {"limit": 2, "used": 0, "remaining": 2},
        "hour": {"limit": 3, "used": 3, "remaining": 0},
    }
