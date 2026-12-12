"""MCP fake do SpendProof, para desenvolver o agente sem o servidor real.

Sobe em ``http://localhost:8001/mcp`` (Streamable HTTP):

    uv run python -m agent.dev.fake_server

Tem as tools da seção 3 de ``contracts/agent-api.md`` e serve os recibos
fictícios de ``fixtures.json``. O ``verify_answer`` daqui é simples de
propósito: casa os números do texto com ``values[].amount`` dos recibos
citados, exigindo a mesma métrica. Basta para a demo e para os testes.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase
from pydantic import BaseModel, Field, create_model

FIXTURES_PATH = Path(__file__).with_name("fixtures.json")

Metric = Literal["obligated", "outlay", "empenhado", "liquidado", "pago"]

RECEIPT_RE = re.compile(r"rcpt_[0-9a-f]{8}")


class Period(BaseModel):
    type: Literal["fiscal_year", "calendar_year"]
    value: int


# ---------------------------------------------------------------------------
# Dados
# ---------------------------------------------------------------------------


def _sha256(data: Any) -> str:
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


class FakeData:
    """Fixtures carregados em memória, mais os recibos derivados criados em runtime."""

    def __init__(self, path: Path = FIXTURES_PATH) -> None:
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.sources: dict[str, list[str]] = raw["sources"]
        self.agencies: list[dict[str, Any]] = raw["agencies"]
        self.index: list[dict[str, Any]] = raw["index"]
        self.fx: dict[str, Any] = raw["fx"]
        self.receipts: dict[str, dict[str, Any]] = {}
        for rec in raw["receipts"]:
            rec = dict(rec)
            rec.setdefault("response_sha256", _sha256(rec["excerpt"]))
            self.receipts[rec["id"]] = rec

    def resolve_agency(self, name: str) -> dict[str, Any] | None:
        wanted = name.strip().lower()
        for agency in self.agencies:
            if wanted == agency["key"] or wanted in agency["aliases"]:
                return agency
        return None

    def find(self, tool: str, agency_key: str, metric: str, period: Period) -> dict[str, Any] | None:
        for row in self.index:
            if (
                row["tool"] == tool
                and row["agency"] == agency_key
                and row["metric"] == metric
                and row["period"] == {"type": period.type, "value": period.value}
            ):
                return self.receipts[row["receipt"]]
        return None

    def available_periods(self, tool: str, agency_key: str, metric: str) -> list[str]:
        return [
            f"{r['period']['type']} {r['period']['value']}"
            for r in self.index
            if r["tool"] == tool and r["agency"] == agency_key and r["metric"] == metric
        ]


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
    text: str, receipts: dict[str, dict[str, Any]], allowed_ids: list[str] | None
) -> dict[str, Any]:
    """Verifica cada número monetário do texto contra os recibos citados logo depois dele."""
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

    items: list[dict[str, Any]] = []
    for i, cand in enumerate(candidates):
        m = cand["m"]
        limit = candidates[i + 1]["m"].start() if i + 1 < len(candidates) else len(text)
        cited = RECEIPT_RE.findall(text[m.end() : min(limit, m.end() + 80)])
        metric = _metric_near(masked, m.start(), m.end())
        item = {
            "text_span": text[m.start() : m.end()].strip(),
            "value": cand["stated"],
            "currency": cand["currency"],
            "metric": metric,
            "status": "unverified",
            "receipt_id": cited[0] if cited else None,
            "reason": "no_receipt",
        }
        valid = [
            rid
            for rid in cited
            if rid in receipts and (not allowed_ids or rid in allowed_ids)
        ]
        if valid:
            item["receipt_id"] = valid[0]
            item["reason"] = "value_mismatch"
            for rid in valid:
                for v in receipts[rid]["values"]:
                    currency_ok = cand["currency"] in (None, v["currency"])
                    if not currency_ok or not _amount_matches(
                        cand["stated"], cand["sig"], v["amount"]
                    ):
                        continue
                    if v["metric"] is None or v["metric"] == metric:
                        item.update(
                            status="verified",
                            reason=None,
                            receipt_id=rid,
                            currency=cand["currency"] or v["currency"],
                        )
                        break
                    item.update(reason="metric_mismatch", receipt_id=rid)
                if item["status"] == "verified":
                    break
        items.append(item)
    return {"items": items, "all_verified": all(i["status"] == "verified" for i in items)}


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

    def _lookup(
        tool: str, source: str, agency: str, metric: str, period: Period
    ) -> dict[str, Any]:
        if source not in data.sources:
            raise ToolError(f"unknown source '{source}'. Known sources: {sorted(data.sources)}")
        if metric not in data.sources[source]:
            raise ToolError(
                f"metric '{metric}' is not available for source '{source}'. "
                f"Available metrics for '{source}': {data.sources[source]}"
            )
        entry = data.resolve_agency(agency)
        if entry is None or entry["source"] != source:
            return {
                "values": [],
                "receipt_ids": [],
                "note": f"no data found for agency '{agency}' in source '{source}'",
            }
        receipt = data.find(tool, entry["key"], metric, period)
        if receipt is None:
            available = data.available_periods(tool, entry["key"], metric)
            return {
                "values": [],
                "receipt_ids": [],
                "note": (
                    f"no data found for '{agency}' / {metric} / {period.type} {period.value}. "
                    f"Available periods: {available or 'none'}"
                ),
            }
        return {"values": receipt["values"], "receipt_ids": [receipt["id"]]}

    @server.tool()
    def search_spending(
        source: str,
        agency: str,
        metric: Metric,
        period: Period,
        category: str | None = None,
    ) -> dict[str, Any]:
        """Search spending of an agency for a metric and period. Returns values and receipt_ids.

        source: 'usaspending' (metrics obligated, outlay) or 'portal_transparencia'
        (metrics empenhado, liquidado, pago). period.type: fiscal_year or calendar_year.
        """
        if category:
            return {
                "values": [],
                "receipt_ids": [],
                "note": "category filter is not supported by the fake server",
            }
        return _lookup("agency_total", source, agency, metric, period)

    @server.tool()
    def agency_summary(
        source: str, agency: str, metric: Metric, period: Period
    ) -> dict[str, Any]:
        """Total spending of an agency for one metric and period. Returns values and receipt_ids."""
        return _lookup("agency_total", source, agency, metric, period)

    @server.tool()
    def top_recipients(
        source: str, agency: str, metric: Metric, period: Period, limit: int = 5
    ) -> dict[str, Any]:
        """Top recipients of an agency's spending for one metric and period."""
        result = _lookup("top_recipients", source, agency, metric, period)
        result["values"] = result["values"][: max(limit, 0)]
        return result

    def _convert_currency(amount: float, from_: str, to: str, date: str) -> dict[str, Any]:
        """Convert an amount between USD and BRL using the BCB PTAX rate of a date (YYYY-MM-DD).

        Returns value and receipt_ids (a derived receipt plus the PTAX receipt).
        """
        pair = (from_.upper(), to.upper())
        rate = data.fx["rate"]
        if pair == ("USD", "BRL"):
            value = round(amount * rate, 2)
        elif pair == ("BRL", "USD"):
            value = round(amount / rate, 2)
        else:
            raise ToolError(f"unsupported currency pair {pair[0]}->{pair[1]} (fake supports USD/BRL)")
        derived = {
            "id": "rcpt_" + _sha256([amount, pair, date, value])[:8],
            "kind": "derived",
            "source": "sandcovery",
            "method": "POST",
            "endpoint": "/sandbox/run",
            "params": {"amount": amount, "from": pair[0], "to": pair[1], "date": date},
            "request_url": "https://sandcovery.invalid/run",
            "public_url": data.receipts[data.fx["receipt"]]["public_url"],
            "retrieved_at": "2026-12-12T20:00:11Z",
            "excerpt": {"value": value},
            "response_sha256": _sha256({"value": value}),
            "values": [
                {"label": f"{amount} {pair[0]} in {pair[1]}", "amount": value, "currency": pair[1], "metric": None, "period": None}
            ],
            "derived": {
                "inputs": [data.fx["receipt"]],
                "code": f"amount * {rate}" if pair[0] == "USD" else f"amount / {rate}",
                "stdout_sha256": _sha256(str(value)),
            },
        }
        data.receipts[derived["id"]] = derived
        return {"value": value, "receipt_ids": [derived["id"], data.fx["receipt"]]}

    # O contrato chama o argumento de `from`, que é palavra reservada em Python.
    # O FastMCP monta o schema a partir da assinatura, então trocamos o modelo de
    # argumentos da tool por um com o alias `from` (API interna do mcp 1.x).
    def convert_currency(**kwargs: Any) -> dict[str, Any]:
        return _convert_currency(kwargs["amount"], kwargs["from"], kwargs["to"], kwargs["date"])

    tool = server._tool_manager.add_tool(
        convert_currency, name="convert_currency", description=_convert_currency.__doc__
    )
    args_model = create_model(
        "convert_currencyArguments",
        __base__=ArgModelBase,
        amount=(float, ...),
        from_=(str, Field(..., alias="from")),
        to=(str, ...),
        date=(str, ...),
    )
    tool.fn_metadata = tool.fn_metadata.model_copy(update={"arg_model": args_model})
    tool.parameters = args_model.model_json_schema(by_alias=True)

    @server.tool()
    def compute(receipt_ids: list[str], code: str) -> dict[str, Any]:
        """Run Python code over receipts in a sandbox (not available in the fake server)."""
        raise ToolError("compute is not available in the fake server (it needs the Sandcovery sandbox)")

    @server.tool()
    def get_receipt(id: str) -> dict[str, Any]:
        """Return the full receipt with this id."""
        if id not in data.receipts:
            raise ToolError(f"receipt '{id}' not found")
        return data.receipts[id]

    @server.tool()
    def verify_answer(text: str, receipt_ids: list[str] | None = None) -> dict[str, Any]:
        """Check every number in an answer against the receipts cited right after it.

        Returns items (text_span, value, currency, metric, status, receipt_id, reason) and all_verified.
        """
        return verify_text(text, data.receipts, receipt_ids)

    return server


def main() -> None:
    create_server().run(transport="streamable-http")


if __name__ == "__main__":
    main()
