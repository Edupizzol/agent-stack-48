"""MCP tools get_receipt and verify_answer (contracts/tools.md)."""

from __future__ import annotations

import importlib
import os
import re
from typing import Any

from server.receipts.model import RECEIPT_ID_PATTERN
from server.receipts.store import ReceiptNotFound, get_store

DEFAULT_PUBLIC_BASE_URL = "http://localhost:8000"
VERIFY_MODULE = "server.tools.verify"


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def public_base_url() -> str:
    return (os.environ.get("SPENDPROOF_PUBLIC_BASE_URL") or DEFAULT_PUBLIC_BASE_URL).rstrip("/")


def receipt_page_url(receipt_id: str) -> str:
    return f"{public_base_url()}/r/{receipt_id}"


def get_receipt(receipt_id: str) -> dict[str, Any]:
    """Return a stored receipt and the URL of its public page."""
    if not re.fullmatch(RECEIPT_ID_PATTERN, receipt_id or ""):
        return _error("bad_params", f"invalid receipt id: {receipt_id!r} (expected rcpt_ + 8 hex chars)")
    try:
        receipt = get_store().get(receipt_id)
    except ReceiptNotFound as e:
        return _error("not_found", str(e))
    return {
        "result": {"receipt": receipt.model_dump(mode="json"), "page_url": receipt_page_url(receipt_id)},
        "receipt_ids": [receipt_id],
    }


def verify_answer(text: str, receipt_ids: list[str] | None = None) -> dict[str, Any]:
    """Check every number in an agent answer against receipts.

    When receipt_ids is omitted, the [rcpt_xxxxxxxx] tags in the text are used.
    """
    try:
        verify = importlib.import_module(VERIFY_MODULE)
    except ModuleNotFoundError as e:
        if e.name != VERIFY_MODULE:
            raise
        return _error("unverifiable", "verify module not installed")

    ids = receipt_ids if receipt_ids is not None else verify.extract_receipt_tags(text)
    store = get_store()
    receipts: list[dict[str, Any]] = []
    for rid in dict.fromkeys(ids):
        try:
            receipts.append(store.get(rid).model_dump(mode="json"))
        except ReceiptNotFound:
            continue

    result = verify.verify_answer(text, receipts)
    if isinstance(result, dict) and "error" in result:
        return result
    return {"result": result, "receipt_ids": []}


def register(mcp: Any) -> None:
    mcp.tool()(get_receipt)
    mcp.tool()(verify_answer)
