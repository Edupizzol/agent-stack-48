"""Testes do MCP fake (agent/dev/fake_server.py), em processo e sem rede.

O fake segue o contrato oficial (contracts/tools.md) mais o ``metric`` opcional.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from mcp.shared.memory import create_connected_server_and_client_session

from agent.dev.fake_server import FIXTURES_PATH, FakeData, create_server, verify_text
from tests.schema_check import format_checker

ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = Draft202012Validator(
    json.loads((ROOT / "contracts" / "receipt.schema.json").read_text()), format_checker=format_checker()
)

NASA = {"country": "US", "agency": "NASA", "fiscal_year": 2025}
SAUDE = {"country": "BR", "agency": "Ministério da Saúde", "fiscal_year": 2025}


def _call(tool: str, args: dict):
    async def go():
        async with create_connected_server_and_client_session(create_server()) as session:
            return await session.call_tool(tool, args)

    return asyncio.run(go())


def _ok(tool: str, args: dict) -> dict:
    out = _call(tool, args).structuredContent
    assert "error" not in out, out
    assert set(out) == {"result", "receipt_ids"}
    return out


def _err(tool: str, args: dict) -> dict:
    out = _call(tool, args).structuredContent
    assert set(out) == {"error"} and set(out["error"]) == {"code", "message"}
    return out["error"]


# fixtures -------------------------------------------------------------------

DATA = FakeData()


@pytest.mark.parametrize("receipt_id", sorted(DATA.receipts))
def test_receipts_das_fixtures_validam_no_schema_oficial(receipt_id):
    VALIDATOR.validate(DATA.receipts[receipt_id])


def test_fixtures_so_tem_ids_unicos_e_o_indice_aponta_para_recibos_existentes():
    raw = json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))
    ids = [r["id"] for r in raw["receipts"]]
    assert len(ids) == len(set(ids))
    assert {row["receipt"] for row in raw["index"]} <= set(ids)


def test_recibo_derivado_do_convert_currency_valida_no_schema():
    out = _ok(
        "convert_currency",
        {"receipt_id": "rcpt_a1b2c3d4", "value_label": "NASA total obligations", "to_unit": "BRL", "rate": "ptax_period_average"},
    )
    derived_id = out["receipt_ids"][0]

    async def go():
        async with create_connected_server_and_client_session(create_server()) as session:
            await session.call_tool(
                "convert_currency",
                {"receipt_id": "rcpt_a1b2c3d4", "value_label": "NASA total obligations", "to_unit": "BRL", "rate": "ptax_period_average"},
            )
            return (await session.call_tool("get_receipt", {"receipt_id": derived_id})).structuredContent

    receipt = asyncio.run(go())["result"]["receipt"]
    VALIDATOR.validate(receipt)
    assert receipt["kind"] == "derived" and receipt["derived"]["inputs"] == ["rcpt_a1b2c3d4", "rcpt_f6a7b8c9"]


# formato oficial das tools --------------------------------------------------


def test_agency_summary_nasa_usa_o_padrao_obligated_e_period_em_string():
    out = _ok("agency_summary", NASA)
    res = out["result"]
    assert res["obligated_amount"] == 25384000000.0 and res["metric"] == "obligated"
    assert res["unit"] == "USD" and res["period"] == "FY2025" and res["agency_code"] == "080"
    assert out["receipt_ids"] == ["rcpt_a1b2c3d4"]


def test_agency_summary_brasil_usa_o_padrao_pago_e_ano_civil():
    res = _ok("agency_summary", SAUDE)["result"]
    assert res["metric"] == "pago" and res["pago_amount"] == 198740000000.0
    assert res["unit"] == "BRL" and res["period"] == "2025"


def test_nasa_obligated_e_outlay_dao_valores_e_recibos_diferentes():
    ob = _ok("agency_summary", {**NASA, "metric": "obligated"})
    ou = _ok("agency_summary", {**NASA, "metric": "outlay"})
    assert ob["result"]["obligated_amount"] != ou["result"]["outlay_amount"]
    assert ob["receipt_ids"] != ou["receipt_ids"] and ou["result"]["metric"] == "outlay"


def test_saude_2025_empenhado_liquidado_e_pago_sao_diferentes():
    emp, liq, pago = (_ok("agency_summary", {**SAUDE, "metric": m}) for m in ("empenhado", "liquidado", "pago"))
    amounts = [emp["result"]["empenhado_amount"], liq["result"]["liquidado_amount"], pago["result"]["pago_amount"]]
    assert len(set(amounts)) == 3 and emp["result"]["empenhado_amount"] > pago["result"]["pago_amount"]
    assert len({emp["receipt_ids"][0], liq["receipt_ids"][0], pago["receipt_ids"][0]}) == 3


def test_search_spending_devolve_total_e_itens_com_um_recibo():
    out = _ok("search_spending", {"country": "US", "query": "NASA", "fiscal_year": 2025, "limit": 2})
    res = out["result"]
    assert res["total_amount"] == 25384000000.0 and res["unit"] == "USD" and res["period"] == "FY2025"
    assert len(res["items"]) == 2 and set(res["items"][0]) == {"id", "recipient", "amount", "description", "url"}
    assert len(out["receipt_ids"]) == 1


def test_search_spending_sem_itens_nas_fixtures_devolve_so_o_total():
    res = _ok("search_spending", {"country": "BR", "query": "saúde", "fiscal_year": 2025})["result"]
    assert res["items"] == [] and res["total_amount"] == 198740000000.0 and res["metric"] == "pago"


def test_top_recipients_respeita_limit_e_devolve_period_string():
    out = _ok("top_recipients", {"country": "US", "agency": "NASA", "fiscal_year": 2025, "limit": 2})
    assert len(out["result"]["recipients"]) == 2 and out["result"]["period"] == "FY2025"
    assert out["result"]["recipients"][0] == {"name": "Recipient A (fixture)", "amount": 3100000000.0}


def test_get_receipt_devolve_receipt_e_page_url(monkeypatch):
    monkeypatch.setenv("SPENDPROOF_PUBLIC_BASE_URL", "http://exemplo.test/")
    out = _ok("get_receipt", {"receipt_id": "rcpt_a1b2c3d4"})
    assert out["receipt_ids"] == ["rcpt_a1b2c3d4"]
    assert out["result"]["receipt"]["kind"] == "source" and out["result"]["page_url"] == "http://exemplo.test/r/rcpt_a1b2c3d4"
    assert _err("get_receipt", {"receipt_id": "rcpt_00000000"})["code"] == "not_found"


def test_convert_currency_oficial_devolve_derivado_primeiro_e_o_ptax():
    out = _ok(
        "convert_currency",
        {"receipt_id": "rcpt_d4e5f6a7", "value_label": "Ministério da Saúde, despesas pagas", "to_unit": "USD", "rate": "ptax_on_date", "date": "2025-12-01"},
    )
    assert out["result"] == {"amount": round(198740000000.0 / 5.4, 2), "unit": "USD", "rate": 5.4, "rate_period": "2025-12-01"}
    assert len(out["receipt_ids"]) == 2 and out["receipt_ids"][1] == "rcpt_f6a7b8c9"


def test_convert_currency_erros_do_contrato():
    base = {"receipt_id": "rcpt_a1b2c3d4", "value_label": "NASA total obligations", "rate": "ptax_period_average"}
    assert _err("convert_currency", {**base, "to_unit": "USD"})["code"] == "bad_params"  # já está em USD
    assert _err("convert_currency", {**base, "to_unit": "BRL", "rate": "ptax_on_date"})["code"] == "bad_params"  # sem date
    assert _err("convert_currency", {**base, "to_unit": "BRL", "value_label": "nope"})["code"] == "not_found"
    assert _err("convert_currency", {**base, "to_unit": "BRL", "receipt_id": "rcpt_00000000"})["code"] == "not_found"


def test_metrica_que_nao_existe_no_pais_da_bad_params_sem_trocar_em_silencio():
    err = _err("agency_summary", {**NASA, "metric": "pago"})
    assert err["code"] == "bad_params" and "not available for country 'US'" in err["message"]
    assert _err("search_spending", {"country": "BR", "query": "saúde", "fiscal_year": 2025, "metric": "outlay"})["code"] == "bad_params"


def test_sem_dado_devolve_not_found_com_os_anos_disponiveis():
    err = _err("agency_summary", {**NASA, "fiscal_year": 2019})
    assert err["code"] == "not_found" and "[2025]" in err["message"]
    assert _err("agency_summary", {"country": "US", "agency": "ACME", "fiscal_year": 2025})["code"] == "not_found"
    assert _err("agency_summary", {"country": "BR", "agency": "NASA", "fiscal_year": 2025})["code"] == "not_found"


def test_limit_fora_do_intervalo_e_bad_params():
    assert _err("top_recipients", {**NASA, "limit": 51})["code"] == "bad_params"


def test_compute_nao_existe_no_fake_e_devolve_erro_do_contrato():
    assert _err("compute", {"receipt_ids": ["rcpt_a1b2c3d4"], "code": "result = 1"})["code"] == "upstream_error"


def test_metric_e_opcional_em_todas_as_tools_e_nao_e_obrigatorio_no_schema():
    async def go():
        async with create_connected_server_and_client_session(create_server()) as session:
            return {t.name: t.inputSchema for t in (await session.list_tools()).tools}

    schemas = asyncio.run(go())
    for name in ("search_spending", "agency_summary", "top_recipients"):
        assert "metric" in schemas[name]["properties"] and "metric" not in schemas[name]["required"]
        assert {"country", "fiscal_year"} <= set(schemas[name]["properties"])
        assert "source" not in schemas[name]["properties"] and "period" not in schemas[name]["properties"]


# verify_answer -------------------------------------------------------------

RECEIPTS = DATA.receipts


def _verify(text: str, allowed=None):
    return verify_text(text, RECEIPTS, allowed, DATA.receipt_metrics)


def test_verify_answer_pela_tool_segue_o_contrato_e_extrai_ids_do_texto():
    out = _ok("verify_answer", {"text": "NASA obligated $25.38 billion in FY2025 [rcpt_a1b2c3d4]."})
    assert out["receipt_ids"] == []
    claim = out["result"]["claims"][0]
    assert out["result"]["all_verified"] is True
    assert {"text_span", "amount", "unit", "status", "receipt_id"} <= set(claim)
    assert claim["status"] == "verified" and claim["receipt_id"] == "rcpt_a1b2c3d4" and claim["unit"] == "USD"


def test_verify_aceita_numero_com_mesma_metrica_e_algarismos_significativos():
    out = _verify("NASA obligated $25.38 billion in FY2025 [rcpt_a1b2c3d4].")
    assert out["all_verified"] and out["claims"][0]["status"] == "verified"
    assert out["claims"][0]["metric"] == "obligated" and "reason" not in out["claims"][0]


def test_verify_numero_inventado_fica_unverified_sem_reason():
    out = _verify("NASA obligated $30 billion in FY2025 [rcpt_a1b2c3d4].")
    assert not out["all_verified"]
    claim = out["claims"][0]
    assert claim["status"] == "unverified" and claim["receipt_id"] == "rcpt_a1b2c3d4" and "reason" not in claim


def test_verify_mesma_quantia_com_outra_metrica_e_metric_mismatch():
    # 25.38 bi é o obligated; dizer que é outlay (recibo de outlay citado) não vale.
    claim = _verify("NASA outlays were $25.38 billion in FY2025 [rcpt_b2c3d4e5].")["claims"][0]
    assert claim["status"] == "unverified" and "reason" not in claim
    claim = _verify("NASA outlays were $25.38 billion in FY2025 [rcpt_a1b2c3d4].")["claims"][0]
    assert claim["status"] == "unverified" and claim["reason"] == "metric_mismatch"
    assert claim["metric"] == "outlay" and claim["receipt_id"] == "rcpt_a1b2c3d4"


def test_verify_sem_recibo_ou_recibo_desconhecido_fica_sem_receipt_id():
    for text in ("NASA obligated $25.38 billion in FY2025.", "NASA obligated $25.38 billion [rcpt_00000000]."):
        claim = _verify(text)["claims"][0]
        assert claim["status"] == "unverified" and claim["receipt_id"] is None


def test_verify_respeita_receipt_ids_permitidos():
    out = _verify("NASA obligated $25.38 billion [rcpt_a1b2c3d4].", allowed=["rcpt_b2c3d4e5"])
    assert out["claims"][0]["receipt_id"] is None and not out["all_verified"]


def test_verify_ignora_anos_e_ids_e_entende_formato_brasileiro():
    out = _verify("O Ministério da Saúde pagou R$ 198,74 bilhões em 2025 (ano civil) [rcpt_d4e5f6a7].")
    assert len(out["claims"]) == 1 and out["all_verified"]
    assert out["claims"][0]["unit"] == "BRL" and out["claims"][0]["metric"] == "pago"


def test_verify_empenhado_e_pago_do_mesmo_orgao_nao_se_confundem():
    ok = _verify("O Ministério da Saúde empenhou R$ 245,31 bilhões [rcpt_c3d4e5f6] e pagou R$ 198,74 bilhões [rcpt_d4e5f6a7].")
    assert ok["all_verified"] and [c["metric"] for c in ok["claims"]] == ["empenhado", "pago"]
    swapped = _verify("O Ministério da Saúde pagou R$ 245,31 bilhões [rcpt_c3d4e5f6].")
    assert swapped["claims"][0]["reason"] == "metric_mismatch"


def test_verify_numero_completo_com_separador_de_milhar():
    assert _verify("NASA obligated $25,384,000,000 [rcpt_a1b2c3d4].")["all_verified"]


def test_verify_moeda_errada_nao_confere():
    assert not _verify("O Ministério da Saúde pagou US$ 198,74 bilhões [rcpt_d4e5f6a7].")["all_verified"]


def test_verify_texto_sem_numeros_e_verdadeiro():
    assert _verify("I did not find data for that agency.") == {"claims": [], "all_verified": True}
