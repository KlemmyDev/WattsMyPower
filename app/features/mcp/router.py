"""POST /api/v1/mcp: the MCP server, over the protocol's streamable HTTP transport.

It's stateless: each POST carries one JSON-RPC message and gets its answer back as plain JSON (no session, no event
stream), which every MCP client accepts and which survives the app restarting between calls. There's nothing to
stream: every tool reads something and answers at once.

It sits under /api/v1, so it wants an API key like the rest (Authorization: Bearer wmp_...), and a key only sees and
calls the tools for what it may read.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app.core.version import VERSION
from app.dependencies import ServicesDep
from app.features.keys.router import KeyDep
from app.features.mcp.tools import BY_NAME, ToolInputError, allowed, as_text

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1")

# Newest first: a client asking for one of these gets it, anything else gets the newest.
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = (
    "WattsMyPower is this household's home energy system: rooftop solar, a home battery, the grid connection and the "
    "electricity rates. Use get_live_power for what's happening now, get_daily_totals and get_power_history for the "
    "past, get_costs and get_bills for money, and get_forecast for tomorrow. Times are in the house's time zone. "
    "Every tool only reads: nothing here can change the system."
)

# JSON-RPC's error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602


def _error(id_: Any, code: int, message: str, status: int = 200) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}, status_code=status)


def _result(id_: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "result": result}, headers={"Cache-Control": "no-store"})


def _check_origin(request: Request) -> None:
    """A browser page from another site can't use it (the protocol asks for this, against DNS rebinding).

    Apps like Quill send no Origin at all; a page served by this app itself sends its own.
    """
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(status_code=403, detail="The MCP server only answers apps, not other websites.")


@router.post("/mcp")
async def mcp(request: Request, svc: ServicesDep, key: KeyDep) -> Response:
    _check_origin(request)
    asked = request.headers.get("mcp-protocol-version")
    if asked and asked not in PROTOCOL_VERSIONS:
        return _error(None, INVALID_REQUEST, f"Unsupported MCP protocol version {asked}.", 400)
    try:
        message = json.loads(await request.body())
    except (ValueError, UnicodeDecodeError):
        return _error(None, PARSE_ERROR, "That wasn't JSON.", 400)
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return _error(None, INVALID_REQUEST, "Send one JSON-RPC 2.0 message.", 400)
    if "id" not in message:
        return Response(status_code=202)  # a notification (initialized, cancelled): nothing to answer
    id_ = message["id"]
    method = message["method"]
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _error(id_, INVALID_PARAMS, "`params` should be an object.")

    if method == "initialize":
        wanted = params.get("protocolVersion")
        return _result(
            id_,
            {
                "protocolVersion": wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "WattsMyPower", "title": "WattsMyPower", "version": VERSION},
                "instructions": INSTRUCTIONS,
            },
        )
    if method == "ping":
        return _result(id_, {})
    if method == "tools/list":
        return _result(id_, {"tools": [t.listing() for t in allowed(key)]})
    if method == "tools/call":
        name = params.get("name")
        tool = BY_NAME.get(name) if isinstance(name, str) else None
        if tool is None:
            return _error(id_, INVALID_PARAMS, f"There's no tool called {name}.")
        if tool not in allowed(key):
            return _error(id_, INVALID_PARAMS, f"This key can't use {name}. Make a key with that permission.")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return _error(id_, INVALID_PARAMS, "`arguments` should be an object.")
        try:
            value = await tool.handler(svc, key, args)
        except ToolInputError as e:
            return _result(id_, {"content": [{"type": "text", "text": str(e)}], "isError": True})
        except Exception:
            log.exception("The MCP tool %s failed", name)
            text = f"WattsMyPower couldn't get that ({name} failed). Try again in a minute."
            return _result(id_, {"content": [{"type": "text", "text": text}], "isError": True})
        result: dict[str, Any] = {"content": [{"type": "text", "text": as_text(value)}]}
        if isinstance(value, dict):
            result["structuredContent"] = json.loads(as_text(value))
        return _result(id_, result)
    return _error(id_, METHOD_NOT_FOUND, f"WattsMyPower's MCP server doesn't do {method}.")


@router.get("/mcp")
@router.delete("/mcp")
async def no_stream(key: KeyDep) -> Response:
    """No event stream to open and no session to end: the server keeps no state between requests."""
    return Response(status_code=405, headers={"Allow": "POST"})


__all__ = ["router"]
