"""Ponte entre as tools MCP e o Gemini.

- converte ``Tool`` do MCP em ``types.FunctionDeclaration``;
- extrai ``receipt_ids`` e um resumo curto do resultado de uma tool.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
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
# Resultado de tool (contrato oficial: contracts/tools.md)
# ---------------------------------------------------------------------------
#
# Sucesso: {"result": {...}, "receipt_ids": [...]}
# Erro:    {"error": {"code": "...", "message": "..."}}
#
# O servidor pode devolver o erro como resultado normal ou com ``isError``;
# os dois caminhos acabam em ``ToolOutput(ok=False)``.

VERIFY_REASONS = frozenset({"no_receipt", "value_mismatch", "metric_mismatch", "period_mismatch"})


@dataclass
class ToolOutput:
    """Resultado de uma tool já desembrulhado."""

    ok: bool
    data: Any  # sucesso: o conteúdo de ``result``; erro: {"code", "message"}
    receipt_ids: list[str]
    payload: Any  # o que o servidor devolveu, sem mexer (é isso que o modelo lê)

    @property
    def error_text(self) -> str:
        """``<code>: <message>`` de um erro."""
        if isinstance(self.data, dict):
            return f"{self.data.get('code', 'error')}: {self.data.get('message', '')}".rstrip(": ")
        return str(self.data)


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


def _error_object(payload: Any) -> dict[str, Any] | None:
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        err = payload["error"]
        return {"code": str(err.get("code") or "error"), "message": str(err.get("message") or "")}
    return None


def extract_receipt_ids(result: Any) -> list[str]:
    """``receipt_ids`` do nível de cima do JSON.

    Só se o campo não existir (servidor fora do contrato) cai no regex
    ``rcpt_[0-9a-f]{8}`` sobre o resultado inteiro.
    """
    payload = result_payload(result) if hasattr(result, "content") else result
    if isinstance(payload, dict) and isinstance(payload.get("receipt_ids"), list):
        return list(dict.fromkeys(i for i in payload["receipt_ids"] if isinstance(i, str)))
    blob = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
    return list(dict.fromkeys(RECEIPT_RE.findall(blob)))


def parse_result(result: Any) -> ToolOutput:
    """Desembrulha o ``CallToolResult``: ``result``/``receipt_ids`` ou ``error``."""
    payload = result_payload(result)
    err = _error_object(payload)
    if err is not None:
        return ToolOutput(ok=False, data=err, receipt_ids=[], payload=payload)
    if bool(getattr(result, "isError", False)):  # erro do próprio MCP (args inválidos, exceção...)
        message = (payload if isinstance(payload, str) else result_text(result)) or "tool error"
        err = {"code": "tool_error", "message": message}
        return ToolOutput(ok=False, data=err, receipt_ids=[], payload={"error": err})
    if isinstance(payload, dict) and "result" in payload:
        return ToolOutput(ok=True, data=payload["result"], receipt_ids=extract_receipt_ids(payload), payload=payload)
    # Fora do contrato (sem "result"): usa o corpo todo, sem quebrar.
    return ToolOutput(ok=True, data=payload, receipt_ids=extract_receipt_ids(result), payload=payload)


def is_error(result: Any) -> bool:
    return not parse_result(result).ok


# ---------------------------------------------------------------------------
# verify_answer: claims (contrato) -> VerifyItem (seção 2 de agent-api.md)
# ---------------------------------------------------------------------------


def claim_to_item(claim: dict[str, Any]) -> dict[str, Any]:
    """Mapeia uma ``claim`` do ``verify_answer`` para o ``VerifyItem`` do evento ``verification``.

    ``metric`` e ``reason`` são opcionais na claim. Sem ``reason``, um item não
    verificado e sem recibo vira ``no_receipt``; os outros viram ``value_mismatch``.
    """
    status = "verified" if claim.get("status") == "verified" else "unverified"
    receipt_id = claim.get("receipt_id")
    reason: str | None = None
    if status != "verified":
        given = claim.get("reason")
        if given in VERIFY_REASONS:
            reason = given
        else:
            reason = "no_receipt" if receipt_id is None else "value_mismatch"
    return {
        "text_span": claim.get("text_span"),
        "value": claim.get("amount"),
        "currency": claim.get("unit"),
        "metric": claim.get("metric"),
        "status": status,
        "receipt_id": receipt_id,
        "reason": reason,
    }


def claims_to_items(claims: list[Any]) -> list[dict[str, Any]]:
    return [claim_to_item(c) for c in claims if isinstance(c, dict)]


# ---------------------------------------------------------------------------
# Resumo de uma linha (evento tool_result)
# ---------------------------------------------------------------------------

_METRIC_FIELD = re.compile(r"^(obligated|outlay|empenhado|liquidado|pago)_amount$")


def _fmt_amount(amount: Any, unit: Any) -> str:
    if isinstance(amount, (int, float)) and not isinstance(amount, bool):
        return f"{amount:,.2f} {unit or ''}".rstrip()
    return f"{amount} {unit or ''}".rstrip()


def _fmt_value(v: dict[str, Any]) -> str:
    extra = ", ".join(str(x) for x in (v.get("metric"), v.get("period")) if x)
    return f"{v.get('label', '?')}: {_fmt_amount(v.get('amount'), v.get('unit'))}" + (f" ({extra})" if extra else "")


def _describe(data: Any) -> str | None:
    """Resumo conforme o formato do ``result`` de cada tool; ``None`` se não reconhecer."""
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("receipt"), dict):  # get_receipt
        return _describe({"values": data["receipt"].get("values")})
    if isinstance(data.get("claims"), list):  # verify_answer
        n_ok = sum(1 for c in data["claims"] if isinstance(c, dict) and c.get("status") == "verified")
        return f"{n_ok}/{len(data['claims'])} números verificados"
    values = data.get("values")
    if isinstance(values, list) and values:  # compute
        parts = [_fmt_value(v) for v in values[:3] if isinstance(v, dict) and "amount" in v]
        if parts:
            return "; ".join(parts) + (f" (+{len(values) - 3})" if len(values) > 3 else "")
    meta = ", ".join(str(x) for x in (data.get("metric"), data.get("period")) if x)
    suffix = f" ({meta})" if meta else ""
    for key, val in data.items():  # agency_summary: <metrica>_amount
        m = _METRIC_FIELD.match(key)
        if m and isinstance(val, (int, float)):
            metric = data.get("metric") or m.group(1)
            who = data.get("agency_name") or "?"
            return f"{who}: {_fmt_amount(val, data.get('unit'))} ({metric}, {data.get('period')})"
    if "total_amount" in data:  # search_spending
        n = len(data.get("items") or [])
        return f"total: {_fmt_amount(data['total_amount'], data.get('unit'))}{suffix}, {n} itens"
    if isinstance(data.get("recipients"), list) and data["recipients"]:  # top_recipients
        top = [f"{r.get('name', '?')}: {_fmt_amount(r.get('amount'), data.get('unit'))}" for r in data["recipients"][:3]]
        return "; ".join(top) + (f" (+{len(data['recipients']) - 3})" if len(data["recipients"]) > 3 else "") + suffix
    if "amount" in data and "rate" in data:  # convert_currency
        return f"{_fmt_amount(data['amount'], data.get('unit'))} (câmbio {data['rate']}, {data.get('rate_period')})"
    return None


def summarize_output(out: ToolOutput, limit: int = 200) -> str:
    if not out.ok:
        return f"erro: {out.error_text}"[:limit]
    text = _describe(out.data)
    if text is None:
        text = out.data if isinstance(out.data, str) else json.dumps(out.data, ensure_ascii=False, default=str)
    return text[:limit]


def summarize(result: Any, limit: int = 200) -> str:
    """Resumo de uma linha, para o evento ``tool_result``."""
    return summarize_output(parse_result(result), limit)
