"""HTML rendering of the public receipt page /r/{id}."""

from __future__ import annotations

import json
from html import escape
from typing import Any

from server.receipts.model import Receipt

_STYLE = """
body { font-family: system-ui, sans-serif; max-width: 860px; margin: 2rem auto; padding: 0 1rem; color: #1a1a1a; }
h1 { font-size: 1.4rem; } h2 { font-size: 1.1rem; margin-top: 2rem; }
table { border-collapse: collapse; width: 100%; }
th, td { text-align: left; vertical-align: top; padding: .35rem .6rem; border-bottom: 1px solid #ddd; }
th { width: 11rem; color: #555; font-weight: 600; }
code, pre { font-family: ui-monospace, monospace; font-size: .85rem; }
pre { background: #f5f5f5; padding: 1rem; overflow-x: auto; white-space: pre-wrap; word-break: break-all; }
a { color: #0b57d0; }
"""


def _page(title: str, body: str) -> str:
    return (
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{escape(title)}</title><style>{_STYLE}</style></head>"
        f"<body>{body}</body></html>"
    )


def _link(url: str | None) -> str:
    if not url:
        return "<em>none</em>"
    if url.startswith(("http://", "https://")):
        return f'<a href="{escape(url)}" rel="noopener noreferrer">{escape(url)}</a>'
    return f"<code>{escape(url)}</code>"


def _json(obj: Any) -> str:
    return escape(json.dumps(obj, indent=2, ensure_ascii=False))


def render_receipt(receipt: Receipt) -> str:
    data = receipt.model_dump(mode="json")
    rows = [
        ("ID", f"<code>{escape(receipt.id)}</code>"),
        ("Kind", escape(receipt.kind)),
        ("Source", escape(receipt.source)),
        ("Method", escape(receipt.method)),
        ("Endpoint", f"<code>{escape(receipt.endpoint)}</code>"),
        ("Params", f"<pre>{_json(data['params'])}</pre>"),
        ("Request URL", _link(receipt.request_url)),
        ("Public URL", _link(receipt.public_url)),
        ("Retrieved at (UTC)", escape(receipt.retrieved_at)),
        ("Response SHA-256", f"<code>{escape(receipt.response_sha256)}</code>"),
        ("Excerpt", f"<pre>{_json(data['excerpt'])}</pre>"),
    ]
    table = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)

    values = "".join(
        f"<tr><td>{escape(v.label)}</td><td>{v.amount:,.2f}</td><td>{escape(v.unit)}</td><td>{escape(v.period)}</td></tr>"
        for v in receipt.values
    )

    derived = ""
    if receipt.derived is not None:
        inputs = "".join(
            f'<li><a href="/r/{escape(rid)}"><code>{escape(rid)}</code></a></li>' for rid in receipt.derived.inputs
        )
        derived = (
            "<h2>Derived from</h2>"
            f"<ul>{inputs}</ul>"
            f"<h2>Code</h2><pre>{escape(receipt.derived.code)}</pre>"
            f"<p>stdout SHA-256: <code>{escape(receipt.derived.stdout_sha256)}</code></p>"
        )

    body = (
        f"<h1>SpendProof receipt <code>{escape(receipt.id)}</code></h1>"
        f"<table>{table}</table>"
        "<h2>Values</h2>"
        "<table><tr><th>Label</th><th>Amount</th><th>Unit</th><th>Period</th></tr>"
        f"{values}</table>"
        f"{derived}"
        f"<h2>Raw JSON</h2><pre>{_json(data)}</pre>"
    )
    return _page(f"Receipt {receipt.id}", body)


def render_not_found(receipt_id: str) -> str:
    body = f"<h1>Receipt not found</h1><p>No receipt with id <code>{escape(receipt_id)}</code>.</p>"
    return _page("Receipt not found", body)
