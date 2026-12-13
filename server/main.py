"""Entry point of the SpendProof MCP server (Streamable HTTP at /mcp).

Uses FastMCP from the `mcp` 1.x SDK (pyproject pins mcp<2). In 1.x the host, port
and Streamable HTTP path are FastMCP settings passed to the constructor; run() only
takes the transport.
"""

from __future__ import annotations

import importlib
import logging
import os

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from server.receipts.store import ReceiptNotFound, get_store
from server.web.receipt_page import render_not_found, render_receipt

log = logging.getLogger("spendproof.server")

SERVER_NAME = "SpendProof"
MCP_PATH = "/mcp"

TOOL_MODULES = [
    "server.tools.receipt_tools",
    "server.tools.spending",
    "server.tools.currency",
    "server.tools.compute",
    "server.tools.compare",
]


def register_tool_modules(mcp: FastMCP, modules: list[str]) -> list[str]:
    """Import each module and call its register(mcp). Missing modules are skipped with a warning.

    A module without register(mcp) is also skipped with a warning.
    Returns the modules that were registered.
    """
    registered = []
    for name in modules:
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError as e:
            if e.name != name:
                raise  # the module exists but one of its own imports is missing
            log.warning("tool module %s not found, skipping", name)
            continue
        register = getattr(module, "register", None)
        if not callable(register):
            log.warning("tool module %s has no register(mcp), skipping", name)
            continue
        register(mcp)
        registered.append(name)
    return registered


def build_server(
    modules: list[str] | None = None, *, host: str = "0.0.0.0", port: int = 8000
) -> FastMCP:
    mcp = FastMCP(SERVER_NAME, host=host, port=port, streamable_http_path=MCP_PATH)
    register_tool_modules(mcp, TOOL_MODULES if modules is None else modules)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> Response:
        tools = [t.name for t in await mcp.list_tools()]
        return JSONResponse({"status": "ok", "tools": tools})

    @mcp.custom_route("/r/{receipt_id}", methods=["GET"])
    async def receipt_page(request: Request) -> Response:
        receipt_id = request.path_params["receipt_id"]
        try:
            receipt = get_store().get(receipt_id)
        except ReceiptNotFound:
            return HTMLResponse(render_not_found(receipt_id), status_code=404)
        return HTMLResponse(render_receipt(receipt))

    @mcp.custom_route("/.well-known/wellknown-verify.txt", methods=["GET"])
    async def wellknown_verify(request: Request) -> Response:
        # Ownership proof for the Wellknown index (wellknown.network/docs/claim).
        # The token is public by design; unset means there is no claim to prove.
        token = os.environ.get("WELLKNOWN_VERIFY_TOKEN", "").strip()
        if not token:
            return PlainTextResponse("not found\n", status_code=404)
        return PlainTextResponse(f"wellknown-verify={token}\n")

    return mcp


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    host = os.environ.get("SPENDPROOF_HOST", "0.0.0.0")
    port = int(os.environ.get("SPENDPROOF_PORT", "8000"))
    mcp = build_server(host=host, port=port)
    mcp.run("streamable-http")


if __name__ == "__main__":
    main()
