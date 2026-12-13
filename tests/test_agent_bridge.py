"""Testes de agent/tools_bridge.py: schema MCP -> Gemini e extração de recibos."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from google.genai import types
from mcp.shared.memory import create_connected_server_and_client_session

from agent.dev.fake_server import create_server
from agent.tools_bridge import (
    claim_to_item,
    claims_to_items,
    clean_schema,
    extract_receipt_ids,
    is_error,
    mcp_tools_to_declarations,
    parse_result,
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


def test_schema_nao_tem_ref_nem_defs_e_usa_country_e_fiscal_year():
    decls = {d.name: d for d in mcp_tools_to_declarations(_fake_tools())}
    schema = decls["search_spending"].parameters_json_schema
    blob = json.dumps(schema)
    assert "$ref" not in blob and "$defs" not in blob
    assert schema["properties"]["country"]["enum"] == ["US", "BR"]
    assert schema["properties"]["fiscal_year"]["type"] == "integer"
    assert set(schema["required"]) == {"country", "query", "fiscal_year"}  # metric é opcional
    assert "metric" in schema["properties"] and decls["search_spending"].description


def test_convert_currency_expoe_os_argumentos_do_contrato_oficial():
    decls = {d.name: d for d in mcp_tools_to_declarations(_fake_tools())}
    schema = decls["convert_currency"].parameters_json_schema
    assert {"receipt_id", "value_label", "to_unit", "rate", "date"} <= set(schema["properties"])
    assert set(schema["required"]) == {"receipt_id", "value_label", "to_unit", "rate"}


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
    result = _text_result("ignorado rcpt_00000000", structured={"result": {}, "receipt_ids": ["rcpt_a1b2c3d4", "rcpt_b2c3d4e5"]})
    assert extract_receipt_ids(result) == ["rcpt_a1b2c3d4", "rcpt_b2c3d4e5"]


def test_extrai_receipt_ids_do_json_no_texto():
    result = _text_result(json.dumps({"result": {"note": "rcpt_deadbeef"}, "receipt_ids": ["rcpt_a1b2c3d4"]}))
    assert extract_receipt_ids(result) == ["rcpt_a1b2c3d4"]


def test_sem_campo_receipt_ids_usa_regex_e_remove_duplicados():
    result = _text_result("veja rcpt_a1b2c3d4 e rcpt_b2c3d4e5, de novo rcpt_a1b2c3d4; RCPT_FFFFFFFF e rcpt_xyz não contam")
    assert extract_receipt_ids(result) == ["rcpt_a1b2c3d4", "rcpt_b2c3d4e5"]


def test_regex_tambem_olha_dentro_do_json_sem_o_campo():
    result = _text_result("{}", structured={"result": {"id": "rcpt_a1b2c3d4"}})
    assert extract_receipt_ids(result) == ["rcpt_a1b2c3d4"]


def test_sem_recibo_devolve_lista_vazia():
    assert extract_receipt_ids(_text_result("sem nada")) == []


def test_campo_receipt_ids_vazio_nao_cai_no_regex():
    """Com o campo presente (mesmo vazio) vale o campo: o resultado pode citar ids que não são dele."""
    result = _text_result("", structured={"result": {"note": "rcpt_a1b2c3d4"}, "receipt_ids": []})
    assert extract_receipt_ids(result) == []


# 3. desembrulho de result / error -------------------------------------------


def test_parse_result_desembrulha_result_e_pega_receipt_ids_do_nivel_de_cima():
    payload = {
        "result": {"agency_name": "NASA", "obligated_amount": 25384000000.0, "unit": "USD", "period": "FY2025"},
        "receipt_ids": ["rcpt_a1b2c3d4"],
    }
    out = parse_result(_text_result(json.dumps(payload), structured=payload))
    assert out.ok and out.data == payload["result"] and out.receipt_ids == ["rcpt_a1b2c3d4"]
    assert out.payload == payload  # é isto que o modelo lê: recibos incluídos
    assert not is_error(_text_result("", structured=payload))


def test_parse_result_le_o_json_do_texto_quando_nao_ha_structured_content():
    payload = {"result": {"x": 1}, "receipt_ids": ["rcpt_a1b2c3d4"]}
    out = parse_result(_text_result(json.dumps(payload)))
    assert out.ok and out.data == {"x": 1} and out.receipt_ids == ["rcpt_a1b2c3d4"]


@pytest.mark.parametrize("is_error_flag", [False, True])
def test_parse_result_trata_error_do_contrato_como_erro_de_tool(is_error_flag):
    payload = {"error": {"code": "not_found", "message": "no data for NASA"}}
    res = _text_result(json.dumps(payload), structured=payload, is_error=is_error_flag)
    out = parse_result(res)
    assert not out.ok and out.receipt_ids == [] and is_error(res)
    assert out.data == {"code": "not_found", "message": "no data for NASA"}
    assert out.error_text == "not_found: no data for NASA"
    assert summarize(res) == "erro: not_found: no data for NASA"


def test_parse_result_erro_do_proprio_mcp_sem_json_vira_tool_error():
    out = parse_result(_text_result("Input validation error: 'country' is required", is_error=True))
    assert not out.ok and out.data["code"] == "tool_error" and "country" in out.data["message"]
    assert out.payload == {"error": out.data}


def test_parse_result_sem_result_usa_o_corpo_inteiro():
    out = parse_result(_text_result("{}", structured={"values": [], "receipt_ids": ["rcpt_a1b2c3d4"]}))
    assert out.ok and out.data == {"values": [], "receipt_ids": ["rcpt_a1b2c3d4"]}


# 4. resumo de uma linha por tool ---------------------------------------------


def _structured(result, ids=("rcpt_a1b2c3d4",)):
    payload = {"result": result, "receipt_ids": list(ids)}
    return _text_result(json.dumps(payload), structured=payload)


def test_resumo_de_cada_tool_oficial():
    s = summarize(_structured({"agency_name": "NASA", "obligated_amount": 25384000000.0, "unit": "USD", "period": "FY2025"}))
    assert "NASA" in s and "obligated" in s and "FY2025" in s and "25,384,000,000.00 USD" in s
    s = summarize(_structured({"agency_name": "MS", "pago_amount": 198.0, "metric": "pago", "unit": "BRL", "period": "2025"}))
    assert "pago" in s and "BRL" in s and "2025" in s
    s = summarize(_structured({"total_amount": 10.0, "unit": "USD", "period": "FY2025", "items": [{}, {}]}))
    assert "total" in s and "FY2025" in s and "2 itens" in s
    s = summarize(_structured({"recipients": [{"name": "A", "amount": 3.0}], "unit": "USD", "period": "FY2025"}))
    assert "A: 3.00 USD" in s
    s = summarize(_structured({"amount": 5.0, "unit": "BRL", "rate": 5.4, "rate_period": "FY2025"}))
    assert "5.00 BRL" in s and "5.4" in s
    s = summarize(_structured({"values": [{"label": "Sum", "amount": 150.0, "unit": "USD", "period": "FY2025"}], "stdout": ""}))
    assert "Sum" in s and "150.00 USD" in s and "FY2025" in s
    s = summarize(_structured({"receipt": {"values": [{"label": "L", "amount": 1.0, "unit": "USD", "period": "FY2025"}]}, "page_url": "x"}))
    assert "L: 1.00 USD" in s
    s = summarize(_structured({"claims": [{"status": "verified"}, {"status": "unverified"}], "all_verified": False}, ids=()))
    assert "1/2" in s


def test_resumo_cai_no_json_quando_nao_reconhece_o_formato():
    assert summarize(_structured({"coisa": 1})) == '{"coisa": 1}'


# 5. claims -> VerifyItem -----------------------------------------------------


def test_claim_verificada_com_metric_vira_item_sem_reason():
    item = claim_to_item(
        {"text_span": "$25.38 billion", "amount": 25380000000.0, "unit": "USD", "metric": "obligated", "status": "verified", "receipt_id": "rcpt_a1b2c3d4"}
    )
    assert item == {
        "text_span": "$25.38 billion", "value": 25380000000.0, "currency": "USD", "metric": "obligated",
        "status": "verified", "receipt_id": "rcpt_a1b2c3d4", "reason": None,
    }


def test_claim_sem_metric_nem_reason_vira_metric_null():
    claim = {"text_span": "$1 bi", "amount": 1e9, "unit": "BRL", "status": "verified", "receipt_id": "rcpt_a1b2c3d4"}
    item = claim_to_item(claim)
    assert item["metric"] is None and item["reason"] is None and item["currency"] == "BRL"


def test_claim_unverified_sem_recibo_e_sem_reason_vira_no_receipt():
    item = claim_to_item({"text_span": "$1 bi", "amount": 1e9, "unit": "USD", "status": "unverified", "receipt_id": None})
    assert item["status"] == "unverified" and item["reason"] == "no_receipt" and item["receipt_id"] is None


def test_claim_unverified_com_recibo_e_sem_reason_vira_value_mismatch():
    item = claim_to_item({"text_span": "$1 bi", "amount": 1e9, "unit": "USD", "status": "unverified", "receipt_id": "rcpt_a1b2c3d4"})
    assert item["reason"] == "value_mismatch" and item["receipt_id"] == "rcpt_a1b2c3d4"


def test_claim_com_reason_do_servidor_usa_o_reason_dele():
    base = {"text_span": "$1 bi", "amount": 1e9, "unit": "USD", "status": "unverified", "receipt_id": "rcpt_a1b2c3d4"}
    assert claim_to_item({**base, "reason": "metric_mismatch", "metric": "outlay"})["reason"] == "metric_mismatch"
    assert claim_to_item({**base, "reason": "no_receipt"})["reason"] == "no_receipt"
    assert claim_to_item({**base, "reason": "period_mismatch"})["reason"] == "period_mismatch"  # A13 (#51)
    assert claim_to_item({**base, "reason": "algo_novo"})["reason"] == "value_mismatch"  # fora do contrato do evento


def test_claim_verificada_ignora_reason_e_status_estranho_vira_unverified():
    assert claim_to_item({"status": "verified", "receipt_id": "rcpt_a1b2c3d4", "reason": "value_mismatch"})["reason"] is None
    assert claim_to_item({"status": "???", "receipt_id": None})["status"] == "unverified"


def test_claims_to_items_ignora_o_que_nao_e_dict():
    assert claims_to_items([{"status": "verified", "receipt_id": "rcpt_a1b2c3d4"}, "lixo", None])[0]["status"] == "verified"
    assert len(claims_to_items([{"status": "verified"}, "lixo"])) == 1
