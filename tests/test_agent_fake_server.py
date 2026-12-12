"""Testes do MCP fake (agent/dev/fake_server.py), em processo e sem rede."""

from __future__ import annotations

import asyncio

from mcp.shared.memory import create_connected_server_and_client_session

from agent.dev.fake_server import FakeData, create_server, verify_text

NASA_FY25 = {"source": "usaspending", "agency": "NASA", "period": {"type": "fiscal_year", "value": 2025}}
MS_2025 = {"source": "portal_transparencia", "agency": "Ministério da Saúde", "period": {"type": "calendar_year", "value": 2025}}


def _call(tool: str, args: dict):
    async def go():
        async with create_connected_server_and_client_session(create_server()) as session:
            return await session.call_tool(tool, args)

    return asyncio.run(go())


def test_nasa_obligated_e_outlay_dao_valores_diferentes():
    ob = _call("search_spending", {**NASA_FY25, "metric": "obligated"}).structuredContent
    ou = _call("search_spending", {**NASA_FY25, "metric": "outlay"}).structuredContent
    assert ob["values"][0]["amount"] != ou["values"][0]["amount"]
    assert ob["receipt_ids"] != ou["receipt_ids"]
    assert ob["values"][0]["metric"] == "obligated" and ou["values"][0]["metric"] == "outlay"


def test_saude_2025_empenhado_e_pago():
    emp = _call("agency_summary", {**MS_2025, "metric": "empenhado"}).structuredContent
    pago = _call("agency_summary", {**MS_2025, "metric": "pago"}).structuredContent
    assert emp["values"][0]["currency"] == "BRL"
    assert emp["values"][0]["amount"] > pago["values"][0]["amount"]
    assert emp["values"][0]["period"] == {"type": "calendar_year", "value": 2025}


def test_metrica_que_nao_existe_na_fonte_da_erro_claro():
    result = _call("search_spending", {**NASA_FY25, "metric": "pago"})
    assert result.isError
    assert "not available for source 'usaspending'" in result.content[0].text


def test_sem_dado_devolve_vazio_com_nota_e_sem_recibo():
    data = _call(
        "search_spending",
        {**NASA_FY25, "metric": "obligated", "period": {"type": "calendar_year", "value": 2025}},
    ).structuredContent
    assert data["values"] == [] and data["receipt_ids"] == []
    assert "fiscal_year 2025" in data["note"]


def test_get_receipt_e_receipt_inexistente():
    rec = _call("get_receipt", {"id": "rcpt_a1b2c3d4"}).structuredContent
    assert rec["kind"] == "source" and rec["response_sha256"] and rec["values"][0]["metric"] == "obligated"
    assert _call("get_receipt", {"id": "rcpt_00000000"}).isError


def test_convert_currency_devolve_recibo_derivado_e_o_ptax():
    res = _call("convert_currency", {"amount": 100, "from": "USD", "to": "BRL", "date": "2025-12-01"}).structuredContent
    assert res["value"] == 540.0
    assert "rcpt_f6a7b8c9" in res["receipt_ids"] and len(res["receipt_ids"]) == 2


def test_top_recipients_respeita_limit():
    res = _call("top_recipients", {**NASA_FY25, "metric": "obligated", "limit": 2}).structuredContent
    assert len(res["values"]) == 2


# verify_answer -------------------------------------------------------------

RECEIPTS = FakeData().receipts


def _verify(text: str, allowed=None):
    return verify_text(text, RECEIPTS, allowed)


def test_verify_aceita_numero_com_mesma_metrica_e_algarismos_significativos():
    out = _verify("NASA obligated $25.38 billion in FY2025 [rcpt_a1b2c3d4].")
    assert out["all_verified"] and out["items"][0]["status"] == "verified"
    assert out["items"][0]["metric"] == "obligated" and out["items"][0]["reason"] is None


def test_verify_numero_inventado_e_value_mismatch():
    out = _verify("NASA obligated $30 billion in FY2025 [rcpt_a1b2c3d4].")
    assert not out["all_verified"]
    assert out["items"][0]["reason"] == "value_mismatch"


def test_verify_mesma_quantia_com_outra_metrica_e_metric_mismatch():
    # 25.38 bi é o obligated; dizer que é outlay (recibo de outlay citado) não vale.
    out = _verify("NASA outlays were $25.38 billion in FY2025 [rcpt_b2c3d4e5].")
    assert out["items"][0]["reason"] == "value_mismatch"
    out = _verify("NASA outlays were $25.38 billion in FY2025 [rcpt_a1b2c3d4].")
    assert out["items"][0]["status"] == "unverified"
    assert out["items"][0]["reason"] == "metric_mismatch"


def test_verify_sem_recibo_ou_recibo_desconhecido():
    assert _verify("NASA obligated $25.38 billion in FY2025.")["items"][0]["reason"] == "no_receipt"
    assert _verify("NASA obligated $25.38 billion [rcpt_00000000].")["items"][0]["reason"] == "no_receipt"


def test_verify_respeita_receipt_ids_permitidos():
    out = _verify("NASA obligated $25.38 billion [rcpt_a1b2c3d4].", allowed=["rcpt_b2c3d4e5"])
    assert out["items"][0]["reason"] == "no_receipt"


def test_verify_ignora_anos_e_ids_e_entende_formato_brasileiro():
    out = _verify("O Ministério da Saúde pagou R$ 198,74 bilhões em 2025 (ano civil) [rcpt_d4e5f6a7].")
    assert len(out["items"]) == 1 and out["all_verified"]
    assert out["items"][0]["currency"] == "BRL"


def test_verify_numero_completo_com_separador_de_milhar():
    out = _verify("NASA obligated $25,384,000,000 [rcpt_a1b2c3d4].")
    assert out["all_verified"]


def test_verify_moeda_errada_nao_confere():
    out = _verify("O Ministério da Saúde pagou US$ 198,74 bilhões [rcpt_d4e5f6a7].")
    assert not out["all_verified"]


def test_verify_texto_sem_numeros_e_verdadeiro():
    out = _verify("I did not find data for that agency.")
    assert out == {"items": [], "all_verified": True}
