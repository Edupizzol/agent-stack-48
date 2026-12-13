"""Prompts do agente. O texto dos prompts é em inglês (funciona melhor com o modelo);
o agente responde no idioma da pergunta."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

# Contrato de agent/core.py: o agente chama essa tool sozinho, o modelo não.
VERIFY_TOOL = "verify_answer"

RULES = """\
Hard rules (they are checked automatically by verify_answer):
1. You only know what the MCP tools return. Never use numbers from your own memory.
2. Never state a number without a receipt. Right after EVERY number, cite its receipt id
   in square brackets, e.g. "$25.38 billion [rcpt_7f3a9c21]". Use only receipt ids that the
   tools actually returned (the `receipt_ids` field). Never invent or alter an id.
3. Always say which METRIC the number is (obligated, outlay, empenhado, liquidado or pago)
   and which kind of YEAR it covers (fiscal year or calendar year), e.g. "obligated in FY2025"
   or "pago in calendar year 2025". The `period` string tells the year type ("FY2025" = fiscal year).
   The metric must be the one in the receipt: never present an `obligated` value as `outlay`.
4. If the question is ambiguous (for example "spent"), choose a metric and year type
   explicitly, say your choice in the answer, and keep it consistent. If the user may care
   about the other metric, you may also give it, with its own receipt.
5. If the tools return no data (an empty result, an `error`, a not_found),
   say clearly that you did not find the data. Never guess or estimate.
6. Answer in the same language as the user's question. Be concise.
"""

DOMAIN = """\
How the tools work (contract of the MCP server):
- Every tool takes `country` ("US" or "BR") and `fiscal_year` (an integer, e.g. 2025),
  e.g. {"country": "US", "agency": "NASA", "fiscal_year": 2025}.
- Every success response is {"result": {...}, "receipt_ids": [...]}; every error is
  {"error": {"code", "message"}}. Error codes: not_found, bad_params, upstream_error,
  rate_limited, unverifiable. An error is not data: say you did not find it, or fix the arguments.
- `period` in a result is a string: "FY2025" is a US fiscal year (Oct-Sep); "2025" is a calendar year.
  US data is by fiscal year; Brazil data is by calendar year.
- Amounts come with `unit` (USD, BRL, percent, BRL_per_USD). Only convert_currency converts currency.
Metrics:
- US: obligated (money committed), outlay (money actually paid out).
- BR: empenhado (committed), liquidado (verified for payment), pago (paid).
- If a tool has an optional `metric` argument, pass it explicitly. Its default is obligated for
  the US and pago for Brazil; the result says which metric it used.
- If a tool has no `metric` argument, state the metric the number represents from the field name
  (e.g. `obligated_amount` -> "obligated") and never relabel it as another metric.
Common mapping for "spent": US -> outlay (money actually paid out) unless the user says
"obligated"/"committed"/"awarded"; Brazil -> pago (paid), unless the user says "empenhado" or "liquidado".
If the question asks for several metrics (e.g. "empenhado and pago"), call the tool once per metric:
each metric has its own receipt.
"""

SYSTEM_PROMPT = (
    "You are SpendProof, an agent that answers questions about public spending using ONLY the "
    "tools of an MCP server. A human has already approved a plan; its results are in the "
    "conversation. You may call more tools only if you need extra data to finish the answer.\n\n"
    + RULES
    + "\n"
    + DOMAIN
)

PLAN_SYSTEM_PROMPT = (
    "You are the planning step of SpendProof, an agent that answers questions about public "
    "spending using ONLY the tools of an MCP server. You do not call tools now: you only write "
    "a plan that a human will approve, edit or reject.\n\n"
    + DOMAIN
    + "\nReturn ONLY a JSON object, with no markdown, with this shape:\n"
    '{"steps": [{"tool": "<tool name>", "args": {<arguments exactly as the tool expects>}, '
    '"why": "<one short sentence for the human>"}], '
    '"assumptions": ["<each interpretation choice you made>"], '
    '"missing_capabilities": ["<optional external capability not covered by available tools>"]}\n'
    "Rules for the plan:\n"
    "- Use only tools from the list. Do not plan verify_answer: it always runs at the end.\n"
    "- Use the fewest steps that answer the question. An empty `steps` list is allowed if no tool can help.\n"
    "- If the question is ambiguous (e.g. \"spent\"), pick metric and year type explicitly and write "
    "it in `assumptions`, e.g. \"I read 'spent' as outlay, FY2025\". Write `why` and `assumptions` "
    "in the language of the question.\n"
    "- Include `missing_capabilities` (short English search phrases, e.g. \"US inflation CPI data\") "
    "ONLY when part of the question needs data or a capability that none of the available tools can "
    "provide; otherwise omit it or use an empty list []. Still plan SpendProof steps for the "
    "public-spending part of the question.\n"
)


def describe_tools(tools: list[Any]) -> str:
    """Lista de tools para o prompt de planejamento (nome, descrição, schema de entrada)."""
    lines = []
    for t in tools:
        if t.name == VERIFY_TOOL:
            continue
        schema = json.dumps(getattr(t, "inputSchema", None) or {}, ensure_ascii=False)
        lines.append(f"- {t.name}: {(t.description or '').strip()}\n  input schema: {schema}")
    return "\n".join(lines)


def plan_prompt(question: str, tools_description: str) -> str:
    return (
        f"Today is {date.today().isoformat()}.\n\nAvailable tools:\n{tools_description}\n\n"
        f"Question: {question}\n\nWrite the plan as JSON."
    )


def execution_prompt(
    question: str,
    assumptions: list[str],
    results: list[dict[str, Any]],
    skipped_steps: int = 0,
    missing_capabilities: list[str] | None = None,
    edited: bool = False,
) -> str:
    parts = [f"Question: {question}"]
    if edited:
        # Humano no controle: o plano editado é a interpretação final da pergunta.
        parts.append(
            "A human reviewed and EDITED this plan before approving it. Their edits (for example the "
            "spending metric or the year) are the final interpretation of the question and override "
            "the wording of the question. Answer with the edited choices. Do not call tools again to "
            "fetch the metric or period the human replaced, and do not present it as the main answer."
        )
    if assumptions:
        parts.append("Assumptions of the approved plan:\n" + "\n".join(f"- {a}" for a in assumptions))
    if results:
        parts.append(
            "Results of the approved plan steps (JSON):\n" + json.dumps(results, ensure_ascii=False, indent=1, default=str)
        )
    else:
        parts.append("The approved plan has no steps; no tool has been called yet.")
    if skipped_steps:
        parts.append(f"{skipped_steps} plan step(s) were skipped because of the step limit.")
    if missing_capabilities:
        parts.append(
            "Capabilities NOT available in SpendProof: "
            + ", ".join(missing_capabilities)
            + ". State clearly that SpendProof does not have data for those external capabilities; "
            "answer only the public-spending part using SpendProof receipts and never invent or "
            "estimate external numbers."
        )
    parts.append(
        "Now answer the question following the hard rules: cite [rcpt_xxxxxxxx] right after every "
        "number, name the metric and the year type, and say so if no data was found."
    )
    return "\n\n".join(parts)


STEP_LIMIT_NUDGE = (
    "The tool-call limit was reached. Answer now with the data you already have, without calling tools. "
    "If it is not enough, say you did not find it."
)


def correction_prompt(unverified: list[dict[str, Any]]) -> str:
    lines = [
        f"- \"{i.get('text_span')}\" (metric: {i.get('metric')}, receipt: {i.get('receipt_id')}): {i.get('reason')}"
        for i in unverified
    ]
    return (
        "verify_answer rejected these numbers of your answer:\n"
        + "\n".join(lines)
        + "\n\nRewrite the full answer. Keep only numbers that appear in the receipts you got from the tools, "
        "with the same metric, and cite the right [rcpt_xxxxxxxx] right after each one. Remove or fix every "
        "rejected number. If the data you need is not in the receipts, say you did not find it. "
        "You may call a tool if you really need another receipt."
    )
