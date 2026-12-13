"""Camada fina sobre o ``google-genai``.

O núcleo (``agent/core.py``) só conhece a interface ``LLM`` e os tipos neutros
daqui (``Message``, ``FunctionCall``...). Nos testes, troca-se o ``GeminiLLM``
por um fake roteirizado. O loop de tool calling é **manual** (D1): o
``automatic_function_calling`` do SDK fica desligado.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

DEFAULT_MODEL = "gemini-3.8-flash"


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
        # Vertex AI (GOOGLE_GENAI_USE_VERTEXAI=true): usa as credenciais do gcloud
        # (ADC) e o projeto em GOOGLE_CLOUD_PROJECT, sem o limite diário do Free Tier
        # do AI Studio. Sem isso, usa a API key do AI Studio.
        if os.environ.get("GOOGLE_GENAI_USE_VERTEXAI", "").strip().lower() in {"1", "true", "yes"}:
            project = os.environ.get("GOOGLE_CLOUD_PROJECT")
            if not project:
                raise RuntimeError("GOOGLE_CLOUD_PROJECT não definido (necessário para o Vertex AI).")
            location = os.environ.get("GOOGLE_CLOUD_LOCATION") or "global"
            self._client = genai.Client(vertexai=True, project=project, location=location)
            return
        key = api_key or os.environ.get("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY não definida (coloque no .env ou no ambiente).")
        self._client = genai.Client(api_key=key)

    @staticmethod
    def _to_content(message: Message) -> Any:
        from google.genai import types

        if message.raw is not None:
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

        response = await self._generate_with_retry([self._to_content(m) for m in messages], config)

        content = response.candidates[0].content if response.candidates else None
        parts = (content.parts if content else None) or []
        text = "".join(p.text for p in parts if p.text and not p.thought)
        calls = [
            FunctionCall(name=p.function_call.name, args=dict(p.function_call.args or {}), id=p.function_call.id)
            for p in parts
            if p.function_call
        ]
        return LLMResponse(text=text, function_calls=calls, raw=content)

    async def _generate_with_retry(self, contents: list[Any], config: Any, *, attempts: int = 4) -> Any:
        """Chama o Gemini com backoff exponencial em erros transitórios (429 e 5xx)."""
        import asyncio

        from google.genai import errors

        for attempt in range(attempts):
            try:
                return await self._client.aio.models.generate_content(
                    model=self.model, contents=contents, config=config,
                )
            except errors.APIError as exc:
                transient = exc.code == 429 or (exc.code or 0) >= 500
                if not transient or attempt == attempts - 1:
                    raise
                await asyncio.sleep(2 ** attempt)
        raise RuntimeError("inalcançável")
