"""Portal da Transparência (Brasil) adapter: federal spending in BRL.

API: https://api.portaldatransparencia.gov.br/api-de-dados (OpenAPI at /v3/api-docs).
Auth: header `chave-api-dados`, read from PORTAL_TRANSPARENCIA_API_KEY.

Endpoints used:
- GET /orgaos-siafi?descricao=&codigo=&pagina=   name -> SIAFI code (lookup only)
- GET /despesas/por-orgao?ano=&orgaoSuperior=|orgao=&pagina=
      yearly empenhado/liquidado/pago per órgão
- GET /despesas/por-funcional-programatica?ano=&funcao=&pagina=
      yearly empenhado/liquidado/pago per função/subfunção/programa/ação

Rules (contracts/tools.md):
- `period` is the calendar year as a string ("2025"); amounts are always BRL and
  never converted here.
- Metrics (contracts/tools.md, "Metrics"): `pago` (default), `empenhado` and
  `liquidado`, read from the fields of the same names in both spending
  endpoints. Each call returns amounts of the requested metric only.
- Money fields come as Brazilian-formatted strings ("1.234.567,89"); see parse_brl.
- Every spending call (one page) produces one source receipt with the exact raw
  bytes. When a result spans several pages, a derived receipt (source
  "spendproof") sums them and is returned first.
- The órgão lookup (/orgaos-siafi) returns no amounts, and a receipt needs at
  least one value, so it produces no receipt. Pass a SIAFI code (e.g. "24000")
  or a known sigla (e.g. "MCTI") to skip it.

Rate limit: the portal documents 90 requests/min from 06:00 to 23:59 and
300/min from 00:00 to 05:59. We keep at least MIN_INTERVAL seconds between our
calls (about 85/min), which fits the stricter window.
"""
from __future__ import annotations

import os
import re
import threading
import time
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any

from server.adapters.base import AdapterError, BadParams, NotFound, UpstreamError, check_metric, http_request
from server.receipts.model import Receipt, Value, make_derived_receipt, make_source_receipt

BASE_URL = "https://api.portaldatransparencia.gov.br/api-de-dados"
PUBLIC_BASE = "https://portaldatransparencia.gov.br"
API_KEY_ENV = "PORTAL_TRANSPARENCIA_API_KEY"
API_KEY_HEADER = "chave-api-dados"

PAGE_SIZE = 15  # rows per page returned by the API
MAX_PAGES = 40
MIN_INTERVAL = 0.7  # seconds between calls

# Well-known siglas -> SIAFI code of the órgão superior (skips the lookup call).
ORGAO_ALIASES: dict[str, str] = {
    "MCTI": "24000",
    "MCTIC": "24000",
    "MEC": "26000",
    "MS": "36000",
    "MD": "52000",
    "MF": "25000",
    "MJSP": "30000",
}

# Funções de governo (Portaria MOG nº 42/1999). Fixed by law, so no lookup call.
FUNCOES: dict[str, str] = {
    "01": "Legislativa",
    "02": "Judiciária",
    "03": "Essencial à Justiça",
    "04": "Administração",
    "05": "Defesa Nacional",
    "06": "Segurança Pública",
    "07": "Relações Exteriores",
    "08": "Assistência Social",
    "09": "Previdência Social",
    "10": "Saúde",
    "11": "Trabalho",
    "12": "Educação",
    "13": "Cultura",
    "14": "Direitos da Cidadania",
    "15": "Urbanismo",
    "16": "Habitação",
    "17": "Saneamento",
    "18": "Gestão Ambiental",
    "19": "Ciência e Tecnologia",
    "20": "Agricultura",
    "21": "Organização Agrária",
    "22": "Indústria",
    "23": "Comércio e Serviços",
    "24": "Comunicações",
    "25": "Energia",
    "26": "Transporte",
    "27": "Desporto e Lazer",
    "28": "Encargos Especiais",
    "99": "Reserva de Contingência",
}

_THOUSANDS_ONLY = re.compile(r"^-?\d{1,3}(\.\d{3})+$")


def parse_brl(value: Any) -> float:
    """Parse a Brazilian-formatted amount: "1.234.567,89" -> 1234567.89.

    Accepts an optional "R$" prefix, a leading minus, a comma as the decimal
    separator and dots as thousands separators. Plain numbers pass through.
    A string with only dots is read as thousands ("1.234.567" -> 1234567) when
    it has that shape, else as a decimal point ("1234.5").
    """
    if isinstance(value, bool):
        raise UpstreamError(f"unexpected amount: {value!r}")
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        raise UpstreamError(f"unexpected amount: {value!r}")
    s = value.strip().replace("R$", "").replace("\xa0", "").replace(" ", "")
    if not s:
        raise UpstreamError("empty amount")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif _THOUSANDS_ONLY.match(s):
        s = s.replace(".", "")
    try:
        return float(Decimal(s))
    except InvalidOperation as e:
        raise UpstreamError(f"cannot parse amount: {value!r}") from e


def _norm(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(stripped.casefold().split())


class TransparenciaAdapter:
    """SpendingAdapter for Brazil's Portal da Transparência."""

    country = "BR"

    def __init__(self, min_interval: float = MIN_INTERVAL):
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._last_call = 0.0

    # ------------------------------------------------------------------ HTTP

    def _api_key(self) -> str:
        key = os.environ.get(API_KEY_ENV, "").strip()
        if not key:
            raise BadParams(
                f"{API_KEY_ENV} is not set. Get a free key at "
                "https://portaldatransparencia.gov.br/api-de-dados/cadastrar-email "
                "and put it in .env."
            )
        return key

    def _throttle(self) -> None:
        with self._lock:
            wait = self._last_call + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()

    def _get(self, path: str, params: dict[str, Any]):
        key = self._api_key()
        self._throttle()
        res = http_request(
            "GET", BASE_URL + path, params=params, headers={API_KEY_HEADER: key}
        )
        try:
            data = res.json()
        except ValueError as e:
            raise UpstreamError(f"{path} returned non-JSON content") from e
        if not isinstance(data, list):
            raise UpstreamError(f"{path} returned {type(data).__name__}, expected a list")
        return res, data

    def _paged(
        self, path: str, params: dict[str, Any], public_url: str | None, period: str, row_values
    ) -> tuple[list[dict], list[Receipt]]:
        """Fetch every page; one source receipt per non-empty page."""
        rows: list[dict] = []
        receipts: list[Receipt] = []
        for page in range(1, MAX_PAGES + 1):
            page_params = {**params, "pagina": page}
            res, data = self._get(path, page_params)
            if not data:
                break
            values = [v for row in data for v in row_values(row, period)]
            if not values:
                raise UpstreamError(f"{path} page {page} has rows but no amounts")
            receipts.append(
                make_source_receipt(
                    source="portal_transparencia",
                    method="GET",
                    endpoint="/api-de-dados" + path,
                    params=page_params,
                    request_url=res.url,
                    public_url=public_url,
                    raw=res.raw,
                    excerpt=data[:5],
                    values=values,
                )
            )
            rows.extend(data)
            if len(data) < PAGE_SIZE:
                break
        else:
            raise UpstreamError(f"{path} has more than {MAX_PAGES} pages; narrow the query")
        return rows, receipts

    # ----------------------------------------------------------- resolution

    @staticmethod
    def _check_year(fiscal_year: Any) -> str:
        if not isinstance(fiscal_year, int) or isinstance(fiscal_year, bool):
            raise BadParams(f"fiscal_year must be an integer year, got {fiscal_year!r}")
        if fiscal_year < 2000 or fiscal_year > 2100:
            raise BadParams(f"fiscal_year out of range: {fiscal_year}")
        return str(fiscal_year)

    def _resolve_orgao(self, agency: str) -> tuple[str, str | None]:
        """Return (SIAFI code, name or None). Name comes from the lookup when made."""
        agency = (agency or "").strip()
        if not agency:
            raise BadParams("agency is required")
        if agency.isdigit():
            return agency, None
        alias = ORGAO_ALIASES.get(agency.upper())
        if alias:
            return alias, None
        _, data = self._get("/orgaos-siafi", {"descricao": agency, "pagina": 1})
        if not data:
            raise NotFound(f"no órgão in SIAFI matches {agency!r}")
        wanted = _norm(agency)
        exact = [o for o in data if _norm(o.get("descricao", "")) == wanted]
        superior = [o for o in data if str(o.get("codigo", "")).endswith("000")]
        best = (exact or superior or data)[0]
        return str(best["codigo"]), best.get("descricao")

    @staticmethod
    def _orgao_filter(code: str) -> dict[str, str]:
        # Órgãos superiores (ministries) have codes ending in 000, e.g. 24000.
        return {"orgaoSuperior": code} if code.endswith("000") else {"orgao": code}

    @staticmethod
    def _match_funcao(query: str) -> str | None:
        q = _norm(query or "")
        if not q:
            return None
        if q.isdigit() and q.zfill(2) in FUNCOES:
            return q.zfill(2)
        for code, name in FUNCOES.items():
            if _norm(name) == q:
                return code
        for code, name in FUNCOES.items():
            if q in _norm(name) or _norm(name) in q:
                return code
        return None

    # ----------------------------------------------------------- fetchers

    def _orgao_rows(self, code: str, year: str, metric: str) -> tuple[list[dict], list[Receipt]]:
        def values(row: dict, period: str) -> list[Value]:
            return [
                Value(
                    label=f"{metric} {row.get('codigoOrgao')} {row.get('orgao')}",
                    amount=parse_brl(row.get(metric)),
                    unit="BRL",
                    period=period,
                    metric=metric,
                )
            ]

        rows, receipts = self._paged(
            "/despesas/por-orgao",
            {"ano": int(year), **self._orgao_filter(code)},
            f"{PUBLIC_BASE}/orgaos/{code}",
            year,
            values,
        )
        if not rows:
            raise NotFound(f"no spending for órgão {code} in {year}")
        return rows, receipts

    def _funcao_rows(self, funcao: str, year: str, metric: str) -> tuple[list[dict], list[Receipt]]:
        def values(row: dict, period: str) -> list[Value]:
            return [
                Value(
                    label=f"{metric} acao {row.get('codigoAcao')} {row.get('acao')}",
                    amount=parse_brl(row.get(metric)),
                    unit="BRL",
                    period=period,
                    metric=metric,
                )
            ]

        rows, receipts = self._paged(
            "/despesas/por-funcional-programatica",
            {"ano": int(year), "funcao": funcao},
            f"{PUBLIC_BASE}/funcoes/{funcao}",
            year,
            values,
        )
        if not rows:
            raise NotFound(f"no spending for função {funcao} ({FUNCOES[funcao]}) in {year}")
        return rows, receipts

    @staticmethod
    def _total(
        receipts: list[Receipt], amount: float, label: str, period: str, endpoint: str, params: dict, metric: str
    ) -> list[Receipt]:
        """Attach the total: in the only source receipt, or as a derived receipt."""
        total = Value(label=label, amount=amount, unit="BRL", period=period, metric=metric)
        if len(receipts) == 1:
            receipts[0].values.insert(0, total)
            return receipts
        result = {"label": label, "amount": amount, "unit": "BRL", "period": period, "metric": metric}
        derived = make_derived_receipt(
            source="spendproof",
            endpoint=endpoint,
            params=params,
            inputs=[r.id for r in receipts],
            code=f"sum of all '{metric}' values across the input receipts (one per API page)",
            result=result,
            stdout="",
            values=[total],
        )
        return [derived, *receipts]

    # ------------------------------------------------------ SpendingAdapter

    def agency_summary(
        self, *, agency: str, fiscal_year: int, metric: str | None = None
    ) -> tuple[dict, list[Receipt]]:
        """Total of one metric (pago by default) of one órgão in a calendar year.

        `agency` is a SIAFI code ("24000"), a sigla in ORGAO_ALIASES ("MCTI") or a
        name searched in /orgaos-siafi. A code ending in 000 is an órgão superior and
        sums all its entidades vinculadas.
        """
        metric = check_metric(self.country, metric, tool="agency_summary")
        year = self._check_year(fiscal_year)
        code, name = self._resolve_orgao(agency)
        rows, receipts = self._orgao_rows(code, year, metric)
        total = round(sum(parse_brl(r.get(metric)) for r in rows), 2)
        if name is None:
            first = rows[0]
            name = first.get("orgaoSuperior") if code.endswith("000") else first.get("orgao")
            name = name or code
        receipts = self._total(
            receipts, total, f"{metric}_amount", year, "agency_summary",
            {"agency": code, "ano": year, "metric": metric}, metric,
        )
        result = {
            "agency_name": name,
            "agency_code": code,
            "amount": total,
            "metric": metric,
            "unit": "BRL",
            "period": year,
            f"{metric}_amount": total,  # deprecated alias (contracts/tools.md)
        }
        return result, receipts

    def search_spending(
        self, *, query: str, fiscal_year: int, agency: str | None, limit: int, metric: str | None = None
    ) -> tuple[dict, list[Receipt]]:
        """Spending matching `query`, by função or by órgão.

        Limitation: the Portal da Transparência API has no keyword search over
        expenses. This method instead:
        - with `agency`: lists the órgão's entidades (por-orgao) and keeps the rows
          whose name contains `query` (all rows if none match);
        - without `agency`: matches `query` to one of the 28 funções de governo
          ("saúde", "ciência e tecnologia", "19") and lists its ações
          (por-funcional-programatica); if no função matches, treats `query` as an
          órgão name.
        Items have no recipient in these endpoints: `recipient` holds the órgão
        (por órgão) or the programa (por função). `total_amount` is the sum of all
        matching rows, not just the first `limit`.
        """
        metric = check_metric(self.country, metric, tool="search_spending")
        year = self._check_year(fiscal_year)
        limit = max(1, min(int(limit or 10), 50))
        funcao = None if agency else self._match_funcao(query)

        if funcao:
            rows, receipts = self._funcao_rows(funcao, year, metric)
            items = [
                {
                    "id": "/".join(
                        str(r.get(k, ""))
                        for k in ("codigoFuncao", "codigoSubfuncao", "codigoPrograma", "codigoAcao")
                    ),
                    "recipient": r.get("programa") or "",
                    "amount": parse_brl(r.get(metric)),
                    "description": f"{r.get('subfuncao')} | ação {r.get('codigoAcao')} {r.get('acao')}",
                    "url": f"{PUBLIC_BASE}/funcoes/{funcao}",
                }
                for r in rows
            ]
            params = {"query": query, "funcao": funcao, "ano": year, "metric": metric}
        else:
            code, _ = self._resolve_orgao(agency or query)
            rows, receipts = self._orgao_rows(code, year, metric)
            q = _norm(query or "") if agency else ""
            matching = [r for r in rows if q and q in _norm(r.get("orgao", ""))] or rows
            items = [
                {
                    "id": str(r.get("codigoOrgao")),
                    "recipient": r.get("orgao") or "",
                    "amount": parse_brl(r.get(metric)),
                    "description": f"{metric.capitalize()} por {r.get('orgao')} ({r.get('orgaoSuperior')})",
                    "url": f"{PUBLIC_BASE}/orgaos/{r.get('codigoOrgao')}",
                }
                for r in matching
            ]
            params = {"query": query, "agency": code, "ano": year, "metric": metric}

        items.sort(key=lambda i: i["amount"], reverse=True)
        total = round(sum(i["amount"] for i in items), 2)
        receipts = self._total(receipts, total, "total_amount", year, "search_spending", params, metric)
        result = {"total_amount": total, "metric": metric, "unit": "BRL", "period": year, "items": items[:limit]}
        return result, receipts

    def top_recipients(
        self, *, fiscal_year: int, agency: str | None, query: str | None, limit: int, metric: str | None = None
    ) -> tuple[dict, list[Receipt]]:
        """Entidades of an órgão ranked by one metric (pago by default).

        Limitation: the API has no yearly per-favorecido aggregate (recursos-recebidos
        is monthly rows per UG, too many to rank reliably), so "recipients" here are
        the órgãos/entidades vinculadas that receive the órgão's budget (por-orgao).
        `agency` is required. `query`, if given, keeps names containing it.
        """
        metric = check_metric(self.country, metric, tool="top_recipients")
        year = self._check_year(fiscal_year)
        if not agency:
            raise BadParams("top_recipients for BR needs `agency` (SIAFI code, sigla or name)")
        limit = max(1, min(int(limit or 10), 50))
        code, _ = self._resolve_orgao(agency)
        rows, receipts = self._orgao_rows(code, year, metric)
        q = _norm(query or "")
        if q:
            rows = [r for r in rows if q in _norm(r.get("orgao", ""))]
            if not rows:
                raise NotFound(f"no entidade of órgão {code} matches {query!r}")
        recipients = sorted(
            ({"name": r.get("orgao") or "", "amount": parse_brl(r.get(metric))} for r in rows),
            key=lambda x: x["amount"],
            reverse=True,
        )
        result = {"recipients": recipients[:limit], "metric": metric, "unit": "BRL", "period": year}
        return result, receipts


__all__ = ["TransparenciaAdapter", "parse_brl", "AdapterError"]
