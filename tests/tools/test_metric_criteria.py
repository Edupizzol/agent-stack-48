"""Done criteria of issues #36 (metric) and #40 (period), end to end through the tools.

spending tool -> receipt store -> verify_answer tool, the path the agent uses.
Offline with tests/fixtures/transparencia/despesas_por_orgao_36000_2025.json
(illustrative amounts). test_live_* runs against the real Portal da Transparência
when PORTAL_TRANSPARENCIA_API_KEY is set, and is skipped otherwise.
"""
from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest

from server.adapters import transparencia
from server.tools import spending
from server.tools.receipt_tools import verify_answer
from server.tools.spending import agency_summary

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "transparencia" / "despesas_por_orgao_36000_2025.json"


def _brl(amount: float) -> str:
    """R$ amount in billions, Brazilian style, 1 decimal: 241456789012.33 -> 'R$ 241,5 bilhões'."""
    return f"R$ {amount / 1e9:.1f} bilhões".replace(".", ",")


def _check_ms_2025():
    empenhado = agency_summary("BR", "MS", 2025, metric="empenhado")
    pago = agency_summary("BR", "MS", 2025, metric="pago")
    assert "error" not in empenhado, empenhado
    assert "error" not in pago, pago
    e, p = empenhado["result"], pago["result"]
    assert (e["metric"], p["metric"]) == ("empenhado", "pago")
    assert e["period"] == p["period"] == "2025"
    assert e["amount"] != p["amount"]
    re_, rp = empenhado["receipt_ids"][0], pago["receipt_ids"][0]

    # Both values, each with its own metric and receipt: verified.
    text = (
        f"Em 2025 o Ministério da Saúde empenhou {_brl(e['amount'])} [{re_}] "
        f"e pagou {_brl(p['amount'])} [{rp}]."
    )
    out = verify_answer(text)
    assert out["receipt_ids"] == []
    claims = out["result"]["claims"]
    assert [(c["status"], c["metric"], c["reason"]) for c in claims] == [
        ("verified", "empenhado", None),
        ("verified", "pago", None),
    ], claims
    assert out["result"]["all_verified"] is True

    # Calling the empenhado amount "pago": metric_mismatch.
    wrong = f"Em 2025 o Ministério da Saúde pagou {_brl(e['amount'])} [{re_}]."
    [claim] = verify_answer(wrong)["result"]["claims"]
    assert (claim["status"], claim["reason"], claim["receipt_id"]) == ("unverified", "metric_mismatch", re_)

    # Right metric, wrong year: period_mismatch.
    old = f"Em 2024 o Ministério da Saúde pagou {_brl(p['amount'])} [{rp}]."
    [claim] = verify_answer(old)["result"]["claims"]
    assert (claim["status"], claim["reason"]) == ("unverified", "period_mismatch")
    return e, p


def test_ms_2025_empenhado_vs_pago_offline(monkeypatch, tmp_store):
    monkeypatch.setenv("PORTAL_TRANSPARENCIA_API_KEY", "test-key")
    monkeypatch.setenv("SPENDPROOF_HTTP_CACHE", "0")
    monkeypatch.setattr(spending, "_adapters", {"BR": transparencia.TransparenciaAdapter(min_interval=0)})

    def fake(method, url, *, params=None, **kwargs):
        request = httpx.Request(method, url, params=params)
        assert url.endswith("/despesas/por-orgao") and params["orgaoSuperior"] == "36000"
        body = FIXTURE.read_bytes() if params.get("pagina") == 1 else b"[]"
        return httpx.Response(200, content=body, request=request)

    monkeypatch.setattr(httpx, "request", fake)
    e, p = _check_ms_2025()
    assert e["amount"] == 241456789012.33


def test_us_fiscal_year_period_criterion(fake_http, tmp_store):
    # Issue #40: a FY2025 receipt does not back "em 2024", even with the same number.
    out = agency_summary("US", "NASA", 2025)
    rid = out["receipt_ids"][0]
    amount = out["result"]["amount"]
    text = f"A NASA teve US$ {amount / 1e9:.1f} bi em 2024 [{rid}]."
    [claim] = verify_answer(text)["result"]["claims"]
    assert (claim["status"], claim["reason"]) == ("unverified", "period_mismatch")
    text = f"A NASA teve US$ {amount / 1e9:.1f} bi no FY2025 [{rid}]."
    assert verify_answer(text)["result"]["all_verified"] is True


@pytest.mark.skipif(
    not os.environ.get("PORTAL_TRANSPARENCIA_API_KEY", "").strip(),
    reason="PORTAL_TRANSPARENCIA_API_KEY not set: live Portal da Transparência check skipped",
)
def test_live_ms_2025_empenhado_vs_pago(monkeypatch, tmp_store):
    monkeypatch.setenv("SPENDPROOF_HTTP_CACHE", "0")
    monkeypatch.setattr(spending, "_adapters", {})
    _check_ms_2025()
