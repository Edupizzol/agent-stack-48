"""Classificação de erros do agente em mensagens amigáveis (A12, #38 e #39).

O cliente MCP roda num TaskGroup do anyio, que embrulha a causa real num
``ExceptionGroup``; aqui ela é desembrulhada antes de decidir o que dizer ao
usuário. Cota do Gemini vira HTTP 429; demora demais vira HTTP 504.
"""

from __future__ import annotations

import asyncio
import re

QUOTA_MESSAGE = "A demo atingiu o limite de uso do modelo; tente em alguns minutos."
TIMEOUT_MESSAGE = (
    "Um serviço externo (modelo ou fonte de dados) demorou demais para responder; "
    "tente de novo em instantes."
)

_QUOTA_RE = re.compile(r"\b429\b|RESOURCE_EXHAUSTED|quota", re.IGNORECASE)


def leaf_exceptions(exc: BaseException) -> list[BaseException]:
    """Todas as exceções "folha", abrindo ``ExceptionGroup`` aninhados e ``__cause__``."""
    if isinstance(exc, BaseExceptionGroup):
        leaves: list[BaseException] = []
        for sub in exc.exceptions:
            leaves.extend(leaf_exceptions(sub))
        return leaves
    return [exc]


def unwrap(exc: BaseException) -> BaseException:
    """A primeira causa real (o que o ``agent/cli.py`` mostra)."""
    return leaf_exceptions(exc)[0]


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and cur not in seen:
        seen.append(cur)
        cur = cur.__cause__ or cur.__context__
    return seen


def _is_quota(exc: BaseException) -> bool:
    code = getattr(exc, "code", None)
    if code == 429 or getattr(exc, "status_code", None) == 429:
        return True
    if isinstance(code, str) and code == "rate_limited":
        return False  # 429 de uma fonte pública (adaptador), não do modelo
    return bool(_QUOTA_RE.search(str(exc)))


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    try:
        import httpx

        if isinstance(exc, httpx.TimeoutException):
            return True
    except ImportError:  # pragma: no cover
        pass
    return False


def classify(exc: BaseException) -> str | None:
    """``"quota"``, ``"timeout"`` ou ``None`` (erro comum)."""
    for leaf in leaf_exceptions(exc):
        for item in _chain(leaf):
            if _is_quota(item):
                return "quota"
    for leaf in leaf_exceptions(exc):
        for item in _chain(leaf):
            if _is_timeout(item):
                return "timeout"
    return None


def is_quota_text(message: str) -> bool:
    return bool(_QUOTA_RE.search(message or ""))


def friendly_message(exc: BaseException) -> str:
    """Mensagem para o usuário: limpa para cota/timeout, a causa real nos demais casos."""
    kind = classify(exc)
    if kind == "quota":
        return QUOTA_MESSAGE
    if kind == "timeout":
        return TIMEOUT_MESSAGE
    real = unwrap(exc)
    return str(real) or type(real).__name__
