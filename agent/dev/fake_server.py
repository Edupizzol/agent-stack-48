"""MCP fake do SpendProof, para desenvolver o agente sem o servidor real.

Sobe em ``http://localhost:8001/mcp`` (Streamable HTTP):

    uv run python -m agent.dev.fake_server

Implementa o contrato oficial (``contracts/tools.md`` e ``contracts/receipt.schema.json``,
do Eduardo): respostas ``{"result", "receipt_ids"}`` e erros ``{"error": {"code", "message"}}``,
com ``country``/``fiscal_year`` e ``period`` em string.

**Extensão do fake (ainda não está no servidor real):** o parâmetro opcional ``metric``
(``obligated``/``outlay``/``empenhado``/``liquidado``/``pago``; padrão ``obligated`` nos EUA e
``pago`` no Brasil), ``metric`` nos resultados e nas claims do ``verify_answer`` e
``reason: "metric_mismatch"``. O schema do recibo ainda não aceita ``metric`` nos values, então a
métrica de cada recibo fica no índice de ``fixtures.json`` e não dentro do recibo.

O ``verify_answer`` daqui é simples de propósito: casa os números do texto com
``values[].amount`` dos recibos citados, exigindo a mesma métrica. Basta para a demo e para os testes.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

FIXTURES_PATH = Path(__file__).with_name("fixtures.json")

Metric = Literal["obligated", "outlay", "empenhado", "liquidado", "pago"]
Country = Literal["US", "BR"]

RECEIPT_RE = re.compile(r"rcpt_[0-9a-f]{8}")


# ---------------------------------------------------------------------------
# Dados
# ---------------------------------------------------------------------------


def _sha256(data: Any) -> str:
    """SHA-256 do JSON canônico (regra 7 de contracts/tools.md)."""
    raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def error(code: str, message: str) -> dict[str, Any]:
    """Erro do contrato: ``{"error": {"code", "message"}}``."""
    return {"error": {"code": code, "message": message}}


class FakeData:
    """Fixtures carregados em memória, mais os recibos derivados criados em runtime."""

    def __init__(self, path: Path = FIXTURES_PATH) -> None:
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.countries: dict[str, dict[str, Any]] = raw["countries"]
        self.agencies: list[dict[str, Any]] = raw["agencies"]
        self.index: list[dict[str, Any]] = raw["index"]
        self.fx_receipt: str = raw["fx"]["receipt"]
        self.receipts: dict[str, dict[str, Any]] = {}
        for rec in raw["receipts"]:
            rec = dict(rec)
            rec.setdefault("response_sha256", _sha256(rec["excerpt"]))
            self.receipts[rec["id"]] = rec
        # receipt_id -> métrica (recibos derivados e o PTAX não têm).
        self.receipt_metrics: dict[str, str] = {row["receipt"]: row["metric"] for row in self.index}

    def resolve_agency(self, name: str) -> dict[str, Any] | None:
        wanted = name.strip().lower()
        for agency in self.agencies:
            if wanted == agency["key"] or wanted in agency["aliases"]:
                return agency
        return None

    def agency_in_text(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        for agency in self.agencies:
            if any(re.search(rf"\b{re.escape(alias)}\b", low) for alias in agency["aliases"] if len(alias) > 2):
                return agency
        return None

    def period(self, country: str, fiscal_year: int) -> str:
        return f"{self.countries[country]['period_prefix']}{fiscal_year}"

    def find(self, tool: str, agency_key: str, metric: str, fiscal_year: int) -> dict[str, Any] | None:
        for row in self.index:
            if (
                row["tool"] == tool
                and row["agency"] == agency_key
                and row["metric"] == metric
                and row["fiscal_year"] == fiscal_year
            ):
                return self.receipts[row["receipt"]]
        return None

    def available_years(self, agency_key: str, metric: str) -> list[int]:
        return sorted({r["fiscal_year"] for r in self.index if r["agency"] == agency_key and r["metric"] == metric})


# ---------------------------------------------------------------------------
# verify_answer (simples)
# ---------------------------------------------------------------------------

def _scale_of(word: str) -> float:
    """Fator de escala de 'billion', 'bilhões', 'bi', 'B', 'mil', 'k'... (1.0 se vazio)."""
    w = word.lower()
    if not w:
        return 1.0
    if len(w) == 1:
        return {"t": 1e12, "b": 1e9, "m": 1e6, "k": 1e3}[w]
    for prefix, factor in (
        ("tri", 1e12), ("bi", 1e9), ("milh", 1e6), ("million", 1e6),
        ("mil", 1e3), ("thousand", 1e3), ("mi", 1e6),
    ):
        if w.startswith(prefix):
            return factor
    return 1.0


_NUMBER_RE = re.compile(
    r"(?P<cur>US\$|R\$|\$|USD\b|BRL\b)?\s?"
    r"(?<![\w.,])(?P<num>\d{1,3}(?:[.,]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"(?:\s?(?P<scale>trilh\w*|trillion|tri\b|bilh\w*|billion|bi\b|milh\w*|million|mi\b|mil\b|thousand)"
    r"|(?P<short>[TBMK])\b)?"
    r"(?:\s?(?P<cur2>USD\b|BRL\b|dollars?|d[óo]lares|reais|real\b))?",
    re.IGNORECASE,
)

_METRIC_PATTERNS: dict[str, re.Pattern[str]] = {
    "obligated": re.compile(r"obligat\w*|obrigad\w*", re.IGNORECASE),
    "outlay": re.compile(r"outlay\w*|outlaid", re.IGNORECASE),
    "empenhado": re.compile(r"empenh\w*", re.IGNORECASE),
    "liquidado": re.compile(r"liquidad\w*|liquida[çc][ãa]o", re.IGNORECASE),
    "pago": re.compile(r"\bpag(?:o|a|os|as|ou|aram|amentos?)\b|\bpaid\b", re.IGNORECASE),
}


def _currency_of(cur: str | None, cur2: str | None) -> str | None:
    marker = (cur or cur2 or "").lower()
    if marker in {"$", "us$", "usd", "dollar", "dollars", "dólar", "dólares", "dolar", "dolares"}:
        return "USD"
    if marker in {"r$", "brl", "reais", "real"}:
        return "BRL"
    return None


def _parse_number(raw: str, has_scale: bool) -> str:
    """Normaliza '25.384,50' / '25,384.50' / '25.38' para '25384.50' / '25.38'."""
    if "." in raw and "," in raw:
        dec = "." if raw.rfind(".") > raw.rfind(",") else ","
        thou = "," if dec == "." else "."
        return raw.replace(thou, "").replace(dec, ".")
    for sep in (".", ","):
        if sep in raw:
            parts = raw.split(sep)
            if len(parts) > 2 or (len(parts[-1]) == 3 and not has_scale):
                return raw.replace(sep, "")  # separador de milhar
            return raw.replace(sep, ".")
    return raw


def _sig_digits(norm: str, has_scale: bool) -> int:
    """Algarismos significativos mostrados no número.

    "30 billion" mostra 2 (o zero conta, senão 25,4 bi viraria "30 bi"); já
    "25,384,000,000" mostra 5 (os zeros finais são só magnitude).
    """
    if "." in norm or has_scale:
        digits = norm.replace(".", "").lstrip("0")
    else:
        digits = norm.lstrip("0").rstrip("0")
    return max(len(digits), 1)


def _amount_matches(stated: float, sig: int, amount: float) -> bool:
    if amount == 0:
        return stated == 0
    if abs(stated - amount) / abs(amount) <= 0.005:
        return True
    magnitude = math.floor(math.log10(abs(amount)))
    return math.isclose(round(amount, sig - 1 - magnitude), stated, rel_tol=1e-9)


def _sentence_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    """Limites da frase que contém [start, end). Ponto só quebra se for seguido de espaço."""
    seps = ("\n", "; ", ". ")
    lo = 0
    for sep in seps:
        i = text.rfind(sep, 0, start)
        if i >= 0:
            lo = max(lo, i + len(sep))
    hits = [i for i in (text.find(sep, end) for sep in seps) if i >= 0]
    return lo, (min(hits) if hits else len(text))


def _metric_near(text: str, start: int, end: int) -> str | None:
    lo, hi = _sentence_bounds(text, start, end)
    best: tuple[int, str] | None = None
    for metric, pattern in _METRIC_PATTERNS.items():
        for m in pattern.finditer(text, lo, hi):
            dist = max(start - m.end(), m.start() - end, 0)
            if best is None or dist < best[0]:
                best = (dist, metric)
    return best[1] if best else None

def verify_text(
    text: str,
    receipts: dict[str, dict[str, Any]],
    allowed_ids: list[str] | None,
    receipt_metrics: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Verifica cada número monetário do texto contra os recibos citados logo depois dele.

    Devolve ``{"claims": [...], "all_verified": bool}`` (contrato de ``verify_answer``). Cada claim
    tem ``text_span, amount, unit, status, receipt_id`` e, como extensão do fake, ``metric`` (a
    métrica que o texto diz) e ``reason: "metric_mismatch"`` quando o valor bate mas a métrica não.
    """
    receipt_metrics = receipt_metrics or {}
    # Mascara as citações para que o hex do id não vire "número".
    masked = RECEIPT_RE.sub(lambda m: " " * len(m.group()), text)
    candidates: list[dict[str, Any]] = []
    for m in _NUMBER_RE.finditer(masked):
        scale_word = (m.group("scale") or m.group("short") or "").lower()
        scale = _scale_of(scale_word)
        norm = _parse_number(m.group("num"), bool(scale_word))
        stated = float(norm) * scale
        currency = _currency_of(m.group("cur"), m.group("cur2"))
        has_marker = currency is not None or bool(scale_word)
        if masked[m.end() : m.end() + 1] == "%":
            continue
        if not has_marker and (stated == int(stated) and 1900 <= stated <= 2100):
            continue  # provavelmente um ano
        if not has_marker and abs(stated) < 100_000:
            continue  # contagens pequenas não são valores monetários
        candidates.append(
            {"m": m, "stated": stated, "sig": _sig_digits(norm, bool(scale_word)), "currency": currency}
        )

    claims: list[dict[str, Any]] = []
    for i, cand in enumerate(candidates):
        m = cand["m"]
        limit = candidates[i + 1]["m"].start() if i + 1 < len(candidates) else len(text)
        cited = RECEIPT_RE.findall(text[m.end() : min(limit, m.end() + 80)])
        metric = _metric_near(masked, m.start(), m.end())
        claim: dict[str, Any] = {
            "text_span": text[m.start() : m.end()].strip(),
            "amount": cand["stated"],
            "unit": cand["currency"],
            "metric": metric,
            "status": "unverified",
            "receipt_id": None,
        }
        valid = [rid for rid in cited if rid in receipts and (not allowed_ids or rid in allowed_ids)]
        for rid in valid:
            for v in receipts[rid]["values"]:
                unit_ok = cand["currency"] in (None, v["unit"])
                if not unit_ok or not _amount_matches(cand["stated"], cand["sig"], v["amount"]):
                    continue
                receipt_metric = v.get("metric") or receipt_metrics.get(rid)
                if receipt_metric is None or receipt_metric == metric:
                    claim.update(status="verified", receipt_id=rid, unit=cand["currency"] or v["unit"])
                    break
                claim.update(reason="metric_mismatch", receipt_id=rid)
            if claim["status"] == "verified":
                claim.pop("reason", None)
                break
        if claim["status"] != "verified" and claim["receipt_id"] is None and valid:
            claim["receipt_id"] = valid[0]  # citou um recibo válido, mas o valor não confere
        claims.append(claim)
    return {"claims": claims, "all_verified": all(c["status"] == "verified" for c in claims)}


# ---------------------------------------------------------------------------
# Servidor
# ---------------------------------------------------------------------------


def create_server(
    data: FakeData | None = None, *, host: str = "127.0.0.1", port: int = 8001
) -> FastMCP:
    data = data or FakeData()
    server = FastMCP(
        "spendproof-fake",
        instructions="MCP fake do SpendProof com dados fictícios, só para desenvolvimento.",
        host=host,
        port=port,
    )

    def _setup(country: str, metric: str | None) -> tuple[dict[str, Any], str] | dict[str, Any]:
        """Valida país e métrica. Devolve ``(config do país, métrica)`` ou um erro."""
        cfg = data.countries.get(country)
        if cfg is None:
            return error("bad_params", f"unknown country '{country}'. Use one of {sorted(data.countries)}")
        metric = metric or cfg["default_metric"]
        if metric not in cfg["metrics"]:
            return error(
                "bad_params",
                f"metric '{metric}' is not available for country '{country}'. "
                f"Available metrics for '{country}': {cfg['metrics']}",
            )
        return cfg, metric

    def _agency(country: str, agency: str | None, query: str | None = None) -> dict[str, Any] | None:
        entry = data.resolve_agency(agency) if agency else None
        if entry is None and not agency and query:
            entry = data.agency_in_text(query)
        return entry if entry is not None and entry["country"] == country else None

    def _no_data(what: str, entry: dict[str, Any] | None, metric: str, fiscal_year: int) -> dict[str, Any]:
        if entry is None:
            return error("not_found", f"no agency found for {what}")
        years = data.available_years(entry["key"], metric)
        return error(
            "not_found",
            f"no data for '{entry['name']}' / {metric} / fiscal_year {fiscal_year}. "
            f"Available fiscal years: {years or 'none'}",
        )

    def _ok(result: dict[str, Any], receipt_ids: list[str]) -> dict[str, Any]:
        return {"result": result, "receipt_ids": receipt_ids}

    @server.tool()
    def search_spending(
        country: Country,
        query: str,
        fiscal_year: int,
        agency: str | None = None,
        limit: int = 10,
        metric: Metric | None = None,
    ) -> dict[str, Any]:
        """Find awards or expenses matching a keyword. Returns total_amount, unit, period and items.

        country: 'US' (metrics obligated, outlay; fiscal year) or 'BR' (metrics empenhado,
        liquidado, pago; calendar year). metric is optional: default obligated (US) / pago (BR).
        """
        if not 1 <= limit <= 50:
            return error("bad_params", "limit must be between 1 and 50")
        setup = _setup(country, metric)
        if isinstance(setup, dict):
            return setup
        _, metric = setup
        entry = _agency(country, agency, query)
        if entry is None:
            return _no_data(f"'{agency or query}' in {country}", None, metric, fiscal_year)
        receipt = data.find("search_spending", entry["key"], metric, fiscal_year)
        if receipt is not None:
            items = receipt["excerpt"]["items"][:limit]
            total = receipt["excerpt"]["total"]
        else:  # sem busca nas fixtures: devolve só o total da agência (sem itens inventados)
            receipt = data.find("agency_summary", entry["key"], metric, fiscal_year)
            if receipt is None:
                return _no_data(f"'{agency or query}'", entry, metric, fiscal_year)
            items = []
            total = receipt["values"][0]["amount"]
        unit = data.countries[country]["unit"]
        result = {
            "total_amount": total,
            "unit": unit,
            "period": data.period(country, fiscal_year),
            "metric": metric,
            "items": items,
        }
        return _ok(result, [receipt["id"]])

    @server.tool()
    def agency_summary(
        country: Country, agency: str, fiscal_year: int, metric: Metric | None = None
    ) -> dict[str, Any]:
        """Total spending of one agency (US) or órgão (BR) in a year, for one metric.

        metric is optional: default obligated (US) / pago (BR). The amount field is named
        `<metric>_amount` (e.g. obligated_amount, pago_amount) and `metric` is also returned.
        """
        setup = _setup(country, metric)
        if isinstance(setup, dict):
            return setup
        _, metric = setup
        entry = _agency(country, agency)
        receipt = data.find("agency_summary", entry["key"], metric, fiscal_year) if entry else None
        if entry is None or receipt is None:
            return _no_data(f"'{agency}' in {country}", entry, metric, fiscal_year)
        result = {
            "agency_name": entry["name"],
            "agency_code": entry["code"],
            f"{metric}_amount": receipt["values"][0]["amount"],
            "metric": metric,
            "unit": data.countries[country]["unit"],
            "period": data.period(country, fiscal_year),
        }
        return _ok(result, [receipt["id"]])

    @server.tool()
    def top_recipients(
        country: Country,
        fiscal_year: int,
        agency: str | None = None,
        query: str | None = None,
        limit: int = 10,
        metric: Metric | None = None,
    ) -> dict[str, Any]:
        """Largest recipients in a year, optionally filtered by agency or keyword.

        metric is optional: default obligated (US) / pago (BR).
        """
        if not 1 <= limit <= 50:
            return error("bad_params", "limit must be between 1 and 50")
        setup = _setup(country, metric)
        if isinstance(setup, dict):
            return setup
        _, metric = setup
        entry = _agency(country, agency, query)
        receipt = data.find("top_recipients", entry["key"], metric, fiscal_year) if entry else None
        if entry is None or receipt is None:
            return _no_data(f"'{agency or query}' in {country}", entry, metric, fiscal_year)
        recipients = [{"name": v["label"], "amount": v["amount"]} for v in receipt["values"][:limit]]
        result = {
            "recipients": recipients,
            "unit": data.countries[country]["unit"],
            "period": data.period(country, fiscal_year),
            "metric": metric,
        }
        return _ok(result, [receipt["id"]])

    @server.tool()
    def convert_currency(
        receipt_id: str,
        value_label: str,
        to_unit: Literal["USD", "BRL"],
        rate: Literal["ptax_period_average", "ptax_on_date"],
        date: str | None = None,
    ) -> dict[str, Any]:
        """Convert one value of an existing receipt (by its `label`) using the BCB PTAX rate.

        `date` (YYYY-MM-DD) is required when rate is ptax_on_date. Returns amount, unit, rate,
        rate_period; receipt_ids = [derived receipt, PTAX receipt].
        """
        source = data.receipts.get(receipt_id)
        if source is None:
            return error("not_found", f"receipt '{receipt_id}' not found")
        value = next((v for v in source["values"] if v["label"] == value_label), None)
        if value is None:
            labels = [v["label"] for v in source["values"]]
            return error("not_found", f"receipt '{receipt_id}' has no value labelled '{value_label}'. Labels: {labels}")
        if value["unit"] not in ("USD", "BRL"):
            return error("bad_params", f"cannot convert a value in '{value['unit']}'")
        if value["unit"] == to_unit:
            return error("bad_params", f"value is already in {to_unit}")
        if rate == "ptax_on_date" and not date:
            return error("bad_params", "date is required when rate is ptax_on_date")
        ptax = data.receipts[data.fx_receipt]
        ptax_rate = ptax["values"][0]["amount"]
        if to_unit == "BRL":
            amount, code = round(value["amount"] * ptax_rate, 2), "amount * rate"
        else:
            amount, code = round(value["amount"] / ptax_rate, 2), "amount / rate"
        rate_period = date if rate == "ptax_on_date" else value["period"]
        result = {"amount": amount, "unit": to_unit, "rate": ptax_rate, "rate_period": rate_period}
        derived = {
            "id": "rcpt_" + _sha256([receipt_id, value_label, to_unit, rate, date])[:8],
            "kind": "derived",
            "source": "spendproof",
            "method": "COMPUTE",
            "endpoint": "convert_currency",
            "params": {"receipt_id": receipt_id, "value_label": value_label, "to_unit": to_unit, "rate": rate, "date": date},
            "request_url": None,
            "public_url": None,
            "retrieved_at": "2026-12-12T20:00:11Z",
            "response_sha256": _sha256(result),
            "excerpt": result,
            "values": [
                {"label": f"{value_label} ({to_unit})", "amount": amount, "unit": to_unit, "period": value["period"]}
            ],
            "derived": {
                "inputs": [receipt_id, ptax["id"]],
                "code": code,
                "stdout_sha256": hashlib.sha256(str(amount).encode()).hexdigest(),
            },
        }
        data.receipts[derived["id"]] = derived
        return _ok(result, [derived["id"], ptax["id"]])

    @server.tool()
    def compute(receipt_ids: list[str], code: str) -> dict[str, Any]:
        """Run Python over receipt values in a sandbox (not available in the fake server)."""
        return error("upstream_error", "compute is not available in the fake server (it needs the Sandcovery sandbox)")

    @server.tool()
    def get_receipt(receipt_id: str) -> dict[str, Any]:
        """Return the full receipt with this id, plus its public page URL."""
        receipt = data.receipts.get(receipt_id)
        if receipt is None:
            return error("not_found", f"receipt '{receipt_id}' not found")
        base = os.environ.get("SPENDPROOF_PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
        return _ok({"receipt": receipt, "page_url": f"{base}/r/{receipt_id}"}, [receipt_id])

    @server.tool()
    def verify_answer(text: str, receipt_ids: list[str] | None = None) -> dict[str, Any]:
        """Check every number in an answer against the receipts cited right after it.

        Returns claims (text_span, amount, unit, metric, status, receipt_id, reason?) and all_verified.
        When receipt_ids is omitted, the [rcpt_xxxxxxxx] tags in the text are used.
        """
        result = verify_text(text, data.receipts, receipt_ids, data.receipt_metrics)
        return _ok(result, [])

    return server


def main() -> None:
    create_server().run(transport="streamable-http")


if __name__ == "__main__":
    main()
