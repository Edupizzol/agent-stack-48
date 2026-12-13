"""A12 (#38): classificação de erros em mensagens amigáveis (agent/errors.py)."""

from __future__ import annotations

import asyncio

import httpx
from google.genai import errors

from agent.errors import QUOTA_MESSAGE, TIMEOUT_MESSAGE, classify, friendly_message, unwrap


def _api_error(code: int, message: str = "x") -> errors.APIError:
    return errors.APIError(code, {"error": {"code": code, "message": message, "status": "X"}})


def test_cota_direta_e_aninhada_em_exception_group() -> None:
    assert classify(_api_error(429)) == "quota"
    nested = BaseExceptionGroup("tg", [ExceptionGroup("inner", [ValueError("a"), _api_error(429)])])
    assert classify(nested) == "quota"
    assert friendly_message(nested) == QUOTA_MESSAGE


def test_cota_pela_causa_encadeada_e_pelo_texto() -> None:
    try:
        try:
            raise _api_error(429)
        except errors.APIError as exc:
            raise RuntimeError("falhou") from exc
    except RuntimeError as wrapped:
        assert classify(wrapped) == "quota"
    assert classify(RuntimeError("429 RESOURCE_EXHAUSTED")) == "quota"


def test_timeout() -> None:
    assert classify(TimeoutError()) == "timeout"
    assert classify(asyncio.TimeoutError()) == "timeout"
    assert classify(ExceptionGroup("tg", [httpx.ReadTimeout("slow")])) == "timeout"
    assert friendly_message(TimeoutError()) == TIMEOUT_MESSAGE


def test_erro_comum_mostra_a_causa_real() -> None:
    group = ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError("MCP recusou")])
    assert classify(group) is None
    assert isinstance(unwrap(group), ConnectionError)
    assert friendly_message(group) == "MCP recusou"
    assert friendly_message(ValueError()) == "ValueError"
    assert classify(_api_error(400, "bad request")) is None
