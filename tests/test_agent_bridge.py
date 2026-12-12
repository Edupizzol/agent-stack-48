"""Testes de agent/tools_bridge.py: schema MCP -> Gemini e extração de recibos."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from google.genai import types
from mcp.shared.memory import create_connected_server_and_client_session

from agent.dev.fake_server import create_server
from agent.tools_bridge import (
    clean_schema,
    extract_receipt_ids,
    mcp_tools_to_declarations,
    summarize,
)


def _fake_tools():
    async def go():
        async with create_connected_server_and_client_session(create_server()) as session:
            return (await session.list_tools()).tools

    return asyncio.run(go())


def _text_result(text: str, *, structured=None, is_error=False):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        structuredContent=structured,
        isError=is_error,
    )


# 1. conversão de schema ----------------------------------------------------


def test_converte_todas_as_tools_do_mcp_em_function_declarations():
    tools = _fake_tools()
    decls = mcp_tools_to_declarations(tools)
    assert {d.name for d in decls} == {t.name for t in tools}
    assert {"search_spending", "verify_answer", "convert_currency"} <= {d.name for d in decls}
    assert all(isinstance(d, types.FunctionDeclaration) for d in decls)
    assert all(d.parameters_json_schema["type"] == "object" for d in decls)


def test_schema_nao_tem_ref_nem_defs_e_mantem_period_e_required():
    decls = {d.name: d for d in mcp_tools_to_declarations(_fake_tools())}
    schema = decls["search_spending"].parameters_json_schema
    blob = json.dumps(schema)
    assert "$ref" not in blob and "$defs" not in blob
    period = schema["properties"]["period"]
    assert period["properties"]["type"]["enum"] == ["fiscal_year", "calendar_year"]
    assert "value" in period["properties"]
    assert set(schema["required"]) == {"source", "agency", "metric", "period"}
    assert decls["search_spending"].description


def test_convert_currency_expoe_o_argumento_from_do_contrato():
    decls = {d.name: d for d in mcp_tools_to_declarations(_fake_tools())}
    assert "from" in decls["convert_currency"].parameters_json_schema["properties"]


def test_exclude_tira_a_tool_da_lista():
    decls = mcp_tools_to_declarations(_fake_tools(), exclude={"verify_answer"})
    assert "verify_answer" not in {d.name for d in decls}


def test_clean_schema_resolve_ref_e_remove_title():
    schema = {
        "title": "X",
        "type": "object",
        "properties": {"p": {"$ref": "#/$defs/P"}, "title": {"type": "string", "title": "Title"}},
        "$defs": {"P": {"title": "P", "type": "object", "properties": {"v": {"type": "integer"}}}},
    }
    out = clean_schema(schema)
    assert out["properties"]["p"] == {"type": "object", "properties": {"v": {"type": "integer"}}}
    assert "title" in out["properties"]  # propriedade chamada "title" é preservada
    assert "title" not in out and "$defs" not in out


# 2. extração de recibos ----------------------------------------------------


def test_extrai_receipt_ids_do_structured_content():
    result = _text_result("ignorado rcpt_00000000", structured={"values": [], "receipt_ids": ["rcpt_a1b2c3d4", "rcpt_b2c3d4e5"]})
    assert extract_receipt_ids(result) == ["rcpt_a1b2c3d4", "rcpt_b2c3d4e5"]


def test_extrai_receipt_ids_do_json_no_texto():
    result = _text_result(json.dumps({"receipt_ids": ["rcpt_a1b2c3d4"], "note": "rcpt_deadbeef"}))
    assert extract_receipt_ids(result) == ["rcpt_a1b2c3d4"]


def test_sem_campo_receipt_ids_usa_regex_e_remove_duplicados():
    result = _text_result("veja rcpt_a1b2c3d4 e rcpt_b2c3d4e5, de novo rcpt_a1b2c3d4; RCPT_FFFFFFFF e rcpt_xyz não contam")
    assert extract_receipt_ids(result) == ["rcpt_a1b2c3d4", "rcpt_b2c3d4e5"]


def test_regex_tambem_olha_dentro_do_json_sem_o_campo():
    result = _text_result("{}", structured={"result": {"id": "rcpt_a1b2c3d4"}})
    assert extract_receipt_ids(result) == ["rcpt_a1b2c3d4"]


def test_sem_recibo_devolve_lista_vazia():
    assert extract_receipt_ids(_text_result("sem nada")) == []


def test_resumo_de_resultado_com_valores_e_de_erro():
    ok = _text_result(
        "",
        structured={
            "values": [{"label": "NASA total obligations", "amount": 25384000000.0, "currency": "USD", "metric": "obligated", "period": {"type": "fiscal_year", "value": 2025}}],
            "receipt_ids": ["rcpt_a1b2c3d4"],
        },
    )
    assert "NASA total obligations" in summarize(ok) and "obligated" in summarize(ok)
    err = _text_result("metric 'pago' is not available", is_error=True)
    assert summarize(err).startswith("erro:")
