"""Ponte entre as tools MCP e o Gemini.

- converte ``Tool`` do MCP em ``types.FunctionDeclaration``;
- extrai ``receipt_ids`` e um resumo curto do resultado de uma tool.
"""

from __future__ import annotations

import json
import re
from typing import Any

from google.genai import types

RECEIPT_RE = re.compile(r"rcpt_[0-9a-f]{8}")


# ---------------------------------------------------------------------------
# Schema MCP -> Gemini
# ---------------------------------------------------------------------------


def _inline_refs(node: Any, defs: dict[str, Any], seen: tuple[str, ...] = ()) -> Any:
    """Troca ``$ref`` locais pelo conteúdo e remove ``title``/``$defs``."""
    if isinstance(node, list):
        return [_inline_refs(n, defs, seen) for n in node]
    if not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        name = ref.removeprefix("#/$defs/")
        if name in defs and name not in seen:
            merged = {**_inline_refs(defs[name], defs, seen + (name,))}
            merged.update({k: _inline_refs(v, defs, seen) for k, v in node.items() if k != "$ref"})
            return merged
    return {
        k: _inline_refs(v, defs, seen)
        for k, v in node.items()
        if k not in {"title", "$defs"} or (k == "title" and not isinstance(v, str))
    }


def clean_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    schema = schema or {"type": "object", "properties": {}}
    return _inline_refs(schema, schema.get("$defs", {}))


def mcp_tools_to_declarations(
    tools: list[Any], *, exclude: set[str] | frozenset[str] = frozenset()
) -> list[types.FunctionDeclaration]:
    """``tools`` vem de ``(await session.list_tools()).tools``."""
    return [
        types.FunctionDeclaration(
            name=t.name,
            description=t.description or "",
            parameters_json_schema=clean_schema(t.inputSchema),
        )
        for t in tools
        if t.name not in exclude
    ]


# ---------------------------------------------------------------------------
# Resultado de tool
# ---------------------------------------------------------------------------


def result_text(result: Any) -> str:
    """Junta os blocos de texto de um ``CallToolResult``."""
    return "\n".join(
        getattr(block, "text", "") for block in (getattr(result, "content", None) or []) if getattr(block, "text", None)
    )


def result_payload(result: Any) -> Any:
    """Dado estruturado do resultado: ``structuredContent``, ou o JSON do texto, ou o texto."""
    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        return structured
    text = result_text(result)
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


def extract_receipt_ids(result: Any) -> list[str]:
    """Campo ``receipt_ids`` do JSON; sem ele, regex ``rcpt_[0-9a-f]{8}`` no resultado inteiro."""
    payload = result_payload(result) if hasattr(result, "content") else result
    ids: list[str] = []
    if isinstance(payload, dict) and isinstance(payload.get("receipt_ids"), list):
        ids = [i for i in payload["receipt_ids"] if isinstance(i, str)]
    if not ids:
        blob = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
        ids = RECEIPT_RE.findall(blob)
    return list(dict.fromkeys(ids))


def is_error(result: Any) -> bool:
    return bool(getattr(result, "isError", False))


def summarize(result: Any, limit: int = 200) -> str:
    """Resumo de uma linha, para o evento ``tool_result``."""
    payload = result_payload(result)
    if is_error(result):
        return f"erro: {payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)}"[:limit]
    if isinstance(payload, dict):
        if payload.get("note") and not payload.get("values"):
            return str(payload["note"])[:limit]
        values = payload.get("values")
        if isinstance(values, list) and values:
            parts = []
            for v in values[:3]:
                if isinstance(v, dict) and "amount" in v:
                    per = v.get("period") or {}
                    parts.append(
                        f"{v.get('label', '?')}: {v['amount']:,.2f} {v.get('currency', '')} "
                        f"({v.get('metric')}, {per.get('type')} {per.get('value')})"
                    )
            if parts:
                extra = f" (+{len(values) - 3})" if len(values) > 3 else ""
                return ("; ".join(parts) + extra)[:limit]
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
    return text[:limit]
