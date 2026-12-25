"""Model Context Protocol server over stdio, exposing agent_tools.

Newline-delimited JSON-RPC 2.0: one message per line on stdin and stdout.
Only protocol messages may go to stdout; diagnostics go to stderr.

This implements the protocol versions that start with an `initialize`
handshake. Clients of the later versions without one probe with
`server/discover`, and fall back to the handshake on "method not found".
"""

from __future__ import annotations

import json
import sys
import traceback
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, BinaryIO, Optional

from . import agent_tools

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")   # newest first
SERVER_INFO = {"name": "cms50-manager", "version": "1.0.0"}
INSTRUCTIONS = ("Read-only access to overnight SpO2 and pulse recordings from a home oximeter, with sleep "
                "posture where recorded. Call list_sessions first to get session ids. "
                + agent_tools.NOTE)

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _initialize(params: dict) -> dict:
    asked = params.get("protocolVersion")
    return {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}


def _call(params: dict, library: Path) -> dict:
    """An unknown tool is a protocol error. Anything else that goes wrong is a
    result with isError, which the model sees and can correct."""
    name = params.get("name")
    if not isinstance(name, str):
        raise RpcError(INVALID_PARAMS, "tools/call needs the name of a tool.")
    failed = False
    try:
        text = json.dumps(agent_tools.call_tool(name, params.get("arguments"), library),
                          separators=(",", ":"))
    except agent_tools.UnknownTool as e:
        raise RpcError(INVALID_PARAMS, str(e)) from e
    except agent_tools.ToolError as e:
        text, failed = str(e), True
    except Exception as e:      # a bug must not end the server
        traceback.print_exc(file=sys.stderr)
        text, failed = f"Internal error in {name}: {type(e).__name__}", True
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def handle(msg: Any, library: Path) -> Optional[dict]:
    """The response to one message, or None if it doesn't get one."""
    if not isinstance(msg, dict):
        return _error(None, INVALID_REQUEST, "A message must be a JSON object.")
    if "method" not in msg and ("result" in msg or "error" in msg):
        return None             # a response, but this server never asks anything
    msg_id = msg.get("id")
    valid_id = isinstance(msg_id, (str, int)) and not isinstance(msg_id, bool)
    method = msg.get("method")
    if msg.get("jsonrpc") != "2.0" or not isinstance(method, str) or ("id" in msg and not valid_id):
        return _error(msg_id if valid_id else None, INVALID_REQUEST, "Not a JSON-RPC 2.0 request.")
    if "id" not in msg:
        return None             # a notification, such as notifications/initialized
    try:
        params = msg.get("params", {})
        if not isinstance(params, dict):
            raise RpcError(INVALID_PARAMS, "params must be an object.")
        if method == "initialize":
            result = _initialize(params)
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": agent_tools.mcp_tool_specs()}
        elif method == "tools/call":
            result = _call(params, library)
        else:
            raise RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")
    except RpcError as e:
        return _error(msg_id, e.code, str(e))
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _reply(line: bytes, library: Path) -> Any:
    try:
        msg = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return _error(None, PARSE_ERROR, "The line is not valid JSON.")
    if isinstance(msg, list) and msg:       # a batch, part of version 2025-03-26
        return [r for r in (handle(m, library) for m in msg) if r is not None] or None
    return handle(msg, library)


def serve(source: BinaryIO, sink: BinaryIO, library: Path) -> None:
    """Answer messages until `source` ends."""
    for line in source:
        if not line.strip():
            continue
        reply = _reply(line, library)
        if reply is not None:
            # json.dumps escapes line breaks, so a message is always one line
            sink.write(json.dumps(reply, separators=(",", ":")).encode("utf-8") + b"\n")
            sink.flush()


def run(library: Path) -> int:
    print(f"cms50mgr MCP server, reading {library}", file=sys.stderr)
    try:
        with redirect_stdout(sys.stderr):   # a stray print must not corrupt the protocol
            serve(sys.stdin.buffer, sys.__stdout__.buffer, library)
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    return 0
