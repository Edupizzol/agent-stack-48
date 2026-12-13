"""A12 (#39): cache das APIs públicas com TTL e timeout com mensagem amigável."""
from __future__ import annotations

import os
import time

import httpx
import pytest

from server.adapters import base
from server.adapters.base import UpstreamError, http_request
from server.adapters.usaspending import USAspendingAdapter


@pytest.fixture
def cached_http(fake_http, monkeypatch, tmp_path):
    """fake_http com o cache em disco ligado num diretório temporário."""
    monkeypatch.setenv("SPENDPROOF_HTTP_CACHE", "1")
    monkeypatch.setenv("SPENDPROOF_CACHE_DIR", str(tmp_path / "http-cache"))
    monkeypatch.delenv("SPENDPROOF_HTTP_CACHE_TTL", raising=False)
    return fake_http


def _age_all(cache_dir, seconds: float) -> None:
    for path in cache_dir.glob("*.bin"):
        old = time.time() - seconds
        os.utime(path, (old, old))


def test_resposta_em_cache_gera_recibo_com_os_mesmos_bytes(cached_http):
    first_result, first_receipts = USAspendingAdapter().agency_summary(agency="NASA", fiscal_year=2025)
    calls_after_first = len(cached_http.calls)
    second_result, second_receipts = USAspendingAdapter().agency_summary(agency="NASA", fiscal_year=2025)

    assert len(cached_http.calls) == calls_after_first  # nada foi à rede na segunda vez
    assert second_result == first_result
    assert [r.response_sha256 for r in second_receipts] == [r.response_sha256 for r in first_receipts]
    assert [r.request_url for r in second_receipts] == [r.request_url for r in first_receipts]
    assert [r.id for r in second_receipts] != [r.id for r in first_receipts]  # recibo novo, mesmo hash


def test_post_tambem_vai_para_o_cache(cached_http):
    body = {"filters": {"keywords": ["satellite"]}}
    url = "https://api.usaspending.gov/api/v2/search/spending_by_award/"
    first = http_request("POST", url, json_body=body)
    second = http_request("POST", url, json_body=body)
    assert len(cached_http.calls) == 1
    assert second.from_cache and not first.from_cache
    assert second.raw == first.raw


def test_cache_expira_depois_do_ttl(cached_http, monkeypatch, tmp_path):
    monkeypatch.setenv("SPENDPROOF_HTTP_CACHE_TTL", "60")
    url = "https://api.usaspending.gov/api/v2/references/toptier_agencies/"
    http_request("GET", url)
    _age_all(tmp_path / "http-cache", 30)
    assert http_request("GET", url).from_cache
    _age_all(tmp_path / "http-cache", 61)
    assert not http_request("GET", url).from_cache
    assert len(cached_http.calls) == 2


def test_ttl_padrao_e_6h_e_zero_nao_expira(cached_http, monkeypatch, tmp_path):
    url = "https://api.usaspending.gov/api/v2/references/toptier_agencies/"
    http_request("GET", url)
    _age_all(tmp_path / "http-cache", 5 * 3600)
    assert http_request("GET", url).from_cache
    _age_all(tmp_path / "http-cache", 7 * 3600)
    assert not http_request("GET", url).from_cache

    monkeypatch.setenv("SPENDPROOF_HTTP_CACHE_TTL", "0")
    _age_all(tmp_path / "http-cache", 30 * 24 * 3600)
    assert http_request("GET", url).from_cache


def test_cache_desligado_nao_grava(fake_http, monkeypatch, tmp_path):
    monkeypatch.setenv("SPENDPROOF_CACHE_DIR", str(tmp_path / "http-cache"))
    url = "https://api.usaspending.gov/api/v2/references/toptier_agencies/"
    http_request("GET", url)
    http_request("GET", url)
    assert len(fake_http.calls) == 2
    assert not (tmp_path / "http-cache").exists()


def test_timeout_vira_mensagem_amigavel_sem_tres_esperas(monkeypatch):
    calls = []

    def slow(method, url, **kwargs):
        calls.append(url)
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(base.httpx, "request", slow)
    monkeypatch.setattr(base.time, "sleep", lambda s: None)
    monkeypatch.setenv("SPENDPROOF_HTTP_CACHE", "0")
    with pytest.raises(UpstreamError) as info:
        http_request("GET", "https://olinda.bcb.gov.br/olinda/x", timeout=12)
    assert len(calls) == 2  # uma nova tentativa, não três
    message = str(info.value)
    assert "olinda.bcb.gov.br" in message and "12 s" in message and "tente de novo" in message
    assert info.value.code == "upstream_error"
