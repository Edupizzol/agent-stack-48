"""Camada fina sobre o ``google-genai``.

O núcleo (``agent/core.py``) só conhece a interface ``LLM`` e os tipos neutros
daqui (``Message``, ``FunctionCall``...). Nos testes, troca-se o ``GeminiLLM``
por um fake roteirizado. O loop de tool calling é **manual** (D1): o
``automatic_function_calling`` do SDK fica desligado.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

log = logging.getLogger("spendproof.llm")

DEFAULT_MODEL = "gemini-3.5-flash-lite"
# Modelos tentados, em ordem, quando o anterior estoura a cota (429) ou falha.
# No Free Tier a cota é por modelo, então cada um tem o seu limite diário.
# Os três últimos (3.1 Flash-Lite e Gemma 4) são mais leves, mas passaram no fluxo
# completo (plano JSON, tool calls, recibo, verify_answer) e cada um tem cota própria.
DEFAULT_FALLBACK_MODELS = (
    "gemini-3.8-flash,gemini-3.7-flash,gemini-3.6-flash,gemini-3.5-flash,"
    "gemini-3.1-flash-lite,gemma-4-31b-it,gemma-4-26b-a4b-it"
)
# Tempo que um modelo fica de fora antes de ser tentado de novo: 600 s quando
# estourou a cota diária (ou está indisponível, 404); 60 s quando o 429 é do
# limite por minuto (ou não diz qual é), que volta logo.
DEFAULT_COOLDOWN_SECONDS = 600
DEFAULT_MINUTE_COOLDOWN_SECONDS = 60
# Tempo máximo de uma chamada ao Gemini, em segundos.
DEFAULT_TIMEOUT_SECONDS = 60

_PER_DAY_RE = re.compile(r"per[\s_-]*day", re.IGNORECASE)

# Compartilhado entre instâncias: no backend cada requisição cria um GeminiLLM,
# e não faz sentido redescobrir a cada pergunta que um modelo está sem cota.
_COOLDOWN_UNTIL: dict[str, float] = {}


@dataclass
class FunctionCall:
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    id: str | None = None


@dataclass
class FunctionResponse:
    name: str
    response: dict[str, Any]
    id: str | None = None


@dataclass
class Message:
    role: Literal["user", "model"]
    text: str = ""
    function_calls: list[FunctionCall] = field(default_factory=list)
    function_responses: list[FunctionResponse] = field(default_factory=list)
    # Conteúdo original do provedor. Quando existe, é reenviado como veio: os
    # modelos novos do Gemini exigem de volta as "thought signatures".
    raw: Any = None


@dataclass
class LLMResponse:
    text: str = ""
    function_calls: list[FunctionCall] = field(default_factory=list)
    raw: Any = None

    def as_message(self) -> Message:
        return Message(
            role="model", text=self.text, function_calls=list(self.function_calls), raw=self.raw
        )


class LLM(Protocol):
    async def generate(
        self,
        messages: list[Message],
        tools: list[Any] | None,
        system: str,
        *,
        json_mode: bool = False,
    ) -> LLMResponse:
        """Uma volta do modelo. ``tools`` são ``types.FunctionDeclaration`` (ou None).

        Com ``json_mode=True`` o texto devolvido é um JSON.
        """
        ...


class GeminiLLM:
    """Implementação com ``google-genai``. Lê ``GEMINI_API_KEY`` e ``GEMINI_MODEL``."""

    def __init__(self, api_key: str | None = None, model: str | None = None) -> None:
        from google import genai

        self.model = model or os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL
        fallbacks = os.environ.get("GEMINI_FALLBACK_MODELS", DEFAULT_FALLBACK_MODELS)
        self.models = list(dict.fromkeys([self.model, *(m.strip() for m in fallbacks.split(",") if m.strip())]))
        self.cooldown_seconds = int(os.environ.get("GEMINI_COOLDOWN_SECONDS", DEFAULT_COOLDOWN_SECONDS))
        self.minute_cooldown_seconds = int(
            os.environ.get("GEMINI_MINUTE_COOLDOWN_SECONDS", DEFAULT_MINUTE_COOLDOWN_SECONDS)
        )
        timeout_s = float(os.environ.get("GEMINI_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS))
        # O SDK recebe o timeout em milissegundos.
        http_options = genai.types.HttpOptions(timeout=int(timeout_s * 1000)) if timeout_s > 0 else None
        self.last_model: str | None = None
        # Vertex AI (GOOGLE_GENAI_USE_VERTEXAI=true): usa as credenciais do gcloud
        # (ADC) e o projeto em GOOGLE_CLOUD_PROJECT, sem o limite diário do Free Tier
        # do AI Studio. Sem isso, usa a API key do AI Studio.
        if os.environ.get("GOOGLE_GENAI_USE_VERTEXAI", "").strip().lower() in {"1", "true", "yes"}:
            project = os.environ.get("GOOGLE_CLOUD_PROJECT")
            if not project:
                raise RuntimeError("GOOGLE_CLOUD_PROJECT não definido (necessário para o Vertex AI).")
            location = os.environ.get("GOOGLE_CLOUD_LOCATION") or "global"
            self._client = genai.Client(
                vertexai=True, project=project, location=location, http_options=http_options
            )
            return
        key = api_key or os.environ.get("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY não definida (coloque no .env ou no ambiente).")
        self._client = genai.Client(api_key=key, http_options=http_options)

    @staticmethod
    def _to_content(message: Message, *, use_raw: bool = True) -> Any:
        from google.genai import types

        if use_raw and message.raw is not None:
            return message.raw
        parts: list[Any] = []
        # Respostas de tool vêm antes do texto: o Gemini quer elas logo após as chamadas.
        for resp in message.function_responses:
            parts.append(
                types.Part(function_response=types.FunctionResponse(name=resp.name, response=resp.response, id=resp.id))
            )
        if message.text:
            parts.append(types.Part.from_text(text=message.text))
        for call in message.function_calls:
            parts.append(types.Part(function_call=types.FunctionCall(name=call.name, args=call.args, id=call.id)))
        return types.Content(role=message.role, parts=parts)

    async def generate(
        self,
        messages: list[Message],
        tools: list[Any] | None,
        system: str,
        *,
        json_mode: bool = False,
    ) -> LLMResponse:
        from google.genai import types

        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=0.0,
            # D1: loop manual. Sem AFC, o SDK nunca executa tool por conta própria.
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        if tools:
            config.tools = [types.Tool(function_declarations=tools)]
            config.tool_config = types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(mode=types.FunctionCallingConfigMode.AUTO)
            )
        if json_mode:
            config.response_mime_type = "application/json"

        response = await self._generate_with_fallback(messages, config)

        content = response.candidates[0].content if response.candidates else None
        parts = (content.parts if content else None) or []
        text = "".join(p.text for p in parts if p.text and not p.thought)
        calls = [
            FunctionCall(name=p.function_call.name, args=dict(p.function_call.args or {}), id=p.function_call.id)
            for p in parts
            if p.function_call
        ]
        return LLMResponse(text=text, function_calls=calls, raw=content)

    def _cooldown_for(self, exc: Exception) -> int:
        """Descanso de um modelo após 429/404.

        Só o limite diário ("per day", ex.: ``GenerateRequestsPerDayPerProjectPerModel``)
        e o 404 mantêm ``cooldown_seconds``; o 429 por minuto (ou sem detalhe) tira o
        modelo por ``minute_cooldown_seconds``.
        """
        if getattr(exc, "code", None) != 429:
            return self.cooldown_seconds
        if _PER_DAY_RE.search(str(exc)):
            return self.cooldown_seconds
        return self.minute_cooldown_seconds

    def cooling_down(self) -> list[str]:
        """Modelos da fila que estão em descanso agora."""
        now = time.monotonic()
        return [m for m in self.models if _COOLDOWN_UNTIL.get(m, 0) > now]

    def _candidate_models(self) -> list[str]:
        """Modelos fora do descanso, na ordem. Se todos estão de fora, tenta todos."""
        resting = set(self.cooling_down())
        available = [m for m in self.models if m not in resting]
        return available or list(self.models)

    def next_model(self) -> str:
        """O primeiro modelo que a próxima chamada vai tentar."""
        return self._candidate_models()[0]

    async def _generate_with_fallback(self, messages: list[Message], config: Any) -> Any:
        """Chama o Gemini trocando de modelo quando um estoura a cota.

        - 429 (cota): o modelo fica em descanso (ver ``_cooldown_for``) e passa
          na hora para o próximo, sem esperar (esperar não adianta com cota diária).
        - 404 (modelo indisponível): mesmo tratamento.
        - 5xx: uma nova tentativa rápida no mesmo modelo, depois o próximo.
        - 400 num modelo diferente do que gerou o histórico: reenvia o histórico em
          formato neutro (sem as thought signatures, que são do outro modelo).
        """
        import asyncio

        from google.genai import errors

        raw_contents = [self._to_content(m) for m in messages]
        neutral_contents: list[Any] | None = None
        last_exc: Exception | None = None

        for index, model in enumerate(self._candidate_models()):
            contents = raw_contents
            for attempt in range(3):
                try:
                    response = await self._client.aio.models.generate_content(
                        model=model, contents=contents, config=config,
                    )
                    if model != self.models[0]:
                        log.warning("Gemini: respondeu com o fallback %s", model)
                    self.last_model = model
                    return response
                except errors.APIError as exc:
                    last_exc = exc
                    code = exc.code or 0
                    if code in (429, 404):
                        pause = self._cooldown_for(exc)
                        _COOLDOWN_UNTIL[model] = time.monotonic() + pause
                        log.warning(
                            "Gemini: %s sem cota/indisponível (%s); fora por %ss; tentando o próximo",
                            model, code, pause,
                        )
                        break
                    if code >= 500 and attempt == 0:
                        await asyncio.sleep(1)
                        continue
                    if code == 400 and index > 0 and contents is raw_contents:
                        if neutral_contents is None:
                            neutral_contents = [self._to_content(m, use_raw=False) for m in messages]
                        contents = neutral_contents
                        continue
                    if code >= 500:
                        break
                    raise
        assert last_exc is not None
        raise last_exc
