"""Fallback de modelos do GeminiLLM: cota estourada (429) troca de modelo na hora."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import errors

from agent import llm as llm_mod
from agent.llm import GeminiLLM, Message


def _err(code: int) -> errors.APIError:
    return errors.APIError(code, {"error": {"code": code, "message": f"erro {code}", "status": "X"}})


class FakeModels:
    def __init__(self, script: dict[str, list[Any]]) -> None:
        self.script = script  # modelo -> lista de exceções/respostas, consumida em ordem
        self.calls: list[tuple[str, bool]] = []  # (modelo, usou conteúdo bruto?)

    async def generate_content(self, *, model: str, contents: list[Any], config: Any) -> Any:
        self.calls.append((model, any(c == "RAW" for c in contents)))
        outcome = self.script[model].pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _ok(text: str = "ok") -> Any:
    part = SimpleNamespace(text=text, thought=False, function_call=None)
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])


def _llm(monkeypatch: pytest.MonkeyPatch, script: dict[str, list[Any]]) -> tuple[GeminiLLM, FakeModels]:
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.setenv("GEMINI_MODEL", "m1")
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "m2,m3")
    llm_mod._COOLDOWN_UNTIL.clear()
    llm = GeminiLLM()
    fake = FakeModels(script)
    llm._client = SimpleNamespace(aio=SimpleNamespace(models=fake))
    return llm, fake


def _run(llm: GeminiLLM, messages: list[Message] | None = None) -> Any:
    return asyncio.run(llm.generate(messages or [Message(role="user", text="oi")], None, "sys"))


def test_429_pula_para_o_proximo_modelo_sem_esperar(monkeypatch: pytest.MonkeyPatch) -> None:
    llm, fake = _llm(monkeypatch, {"m1": [_err(429)], "m2": [_ok("do m2")]})
    resp = _run(llm)
    assert resp.text == "do m2"
    assert [c[0] for c in fake.calls] == ["m1", "m2"]
    assert llm.last_model == "m2"


def test_modelo_sem_cota_fica_em_descanso_entre_chamadas(monkeypatch: pytest.MonkeyPatch) -> None:
    llm, fake = _llm(monkeypatch, {"m1": [_err(429)], "m2": [_ok(), _ok()]})
    _run(llm)
    _run(llm)  # m1 está em descanso: vai direto para o m2
    assert [c[0] for c in fake.calls] == ["m1", "m2", "m2"]


def test_todos_sem_cota_propaga_o_erro(monkeypatch: pytest.MonkeyPatch) -> None:
    llm, _ = _llm(monkeypatch, {"m1": [_err(429)], "m2": [_err(429)], "m3": [_err(429)]})
    with pytest.raises(errors.APIError):
        _run(llm)


def test_5xx_tenta_de_novo_no_mesmo_modelo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    llm, fake = _llm(monkeypatch, {"m1": [_err(503), _ok("segunda")]})
    assert _run(llm).text == "segunda"
    assert [c[0] for c in fake.calls] == ["m1", "m1"]


def test_400_no_fallback_reenvia_historico_neutro(monkeypatch: pytest.MonkeyPatch) -> None:
    llm, fake = _llm(monkeypatch, {"m1": [_err(429)], "m2": [_err(400), _ok("neutro")]})
    historico = [Message(role="user", text="oi"), Message(role="model", text="x", raw="RAW")]
    assert _run(llm, historico).text == "neutro"
    # m2 recebeu primeiro o bruto (com assinaturas do m1) e depois o neutro
    assert fake.calls == [("m1", True), ("m2", True), ("m2", False)]


def test_400_no_modelo_principal_e_erro_de_verdade(monkeypatch: pytest.MonkeyPatch) -> None:
    llm, _ = _llm(monkeypatch, {"m1": [_err(400)]})
    with pytest.raises(errors.APIError):
        _run(llm)


async def _no_sleep(_: float) -> None:
    return None


# --- A12 (#38, item 7): descanso conforme o tipo de limite --------------------


def _err_msg(code: int, message: str) -> errors.APIError:
    return errors.APIError(code, {"error": {"code": code, "message": message, "status": "RESOURCE_EXHAUSTED"}})


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_err_msg(429, "Quota exceeded: requests per minute per model"), 60),
        (_err_msg(429, "quotaId: GenerateRequestsPerMinutePerProjectPerModel-FreeTier"), 60),
        (_err_msg(429, "Quota exceeded: requests per day per model"), 600),
        (_err_msg(429, "quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier"), 600),
        (_err_msg(429, "Resource exhausted"), 60),  # sem detalhe: volta logo
        (_err(404), 600),
    ],
)
def test_descanso_depende_do_tipo_de_limite(monkeypatch: pytest.MonkeyPatch, exc: Exception, expected: int) -> None:
    monkeypatch.setattr(llm_mod.time, "monotonic", lambda: 1000.0)
    llm, _ = _llm(monkeypatch, {"m1": [exc], "m2": [_ok()]})
    _run(llm)
    assert llm_mod._COOLDOWN_UNTIL["m1"] == 1000.0 + expected


def test_limite_por_minuto_volta_depois_de_60s(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(llm_mod.time, "monotonic", lambda: now[0])
    llm, fake = _llm(
        monkeypatch,
        {"m1": [_err_msg(429, "limit per minute"), _ok("m1 de volta")], "m2": [_ok("m2"), _ok("m2 de novo")]},
    )
    assert _run(llm).text == "m2"
    now[0] += 30
    assert _run(llm).text == "m2 de novo"  # ainda em descanso
    now[0] += 31
    assert _run(llm).text == "m1 de volta"
    assert [c[0] for c in fake.calls] == ["m1", "m2", "m2", "m1"]


def test_cooldown_por_minuto_configuravel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_MINUTE_COOLDOWN_SECONDS", "15")
    monkeypatch.setattr(llm_mod.time, "monotonic", lambda: 0.0)
    llm, _ = _llm(monkeypatch, {"m1": [_err_msg(429, "per minute")], "m2": [_ok()]})
    _run(llm)
    assert llm_mod._COOLDOWN_UNTIL["m1"] == 15.0


def test_fallback_padrao_termina_nos_modelos_leves(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_FALLBACK_MODELS", raising=False)
    llm = GeminiLLM()
    assert llm.models[0] == "gemini-3.8-flash"  # o principal não muda
    assert llm.models[-3:] == ["gemini-3.1-flash-lite", "gemma-4-31b-it", "gemma-4-26b-a4b-it"]
    assert llm.models.index("gemini-3.5-flash-lite") < llm.models.index("gemini-3.1-flash-lite")


def test_next_model_pula_os_que_estao_em_descanso(monkeypatch: pytest.MonkeyPatch) -> None:
    llm, _ = _llm(monkeypatch, {})
    assert llm.next_model() == "m1" and llm.cooling_down() == []
    llm_mod._COOLDOWN_UNTIL["m1"] = llm_mod.time.monotonic() + 600
    assert llm.next_model() == "m2"
    assert llm.cooling_down() == ["m1"]
