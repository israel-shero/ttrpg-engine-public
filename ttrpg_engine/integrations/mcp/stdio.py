"""Bounded newline-delimited MCP transport for a trusted local process."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import BinaryIO

from ttrpg_engine.api.model import MAX_REQUEST_BYTES
from ttrpg_engine.integrations.mcp.protocol import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    PARSE_ERROR,
    JsonRpcRequest,
    JsonRpcResponse,
    McpProtocol,
    ProtocolError,
)

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")


def _write(output: BinaryIO, response: JsonRpcResponse) -> None:
    message = response.to_dict() | {"id": response.id}
    output.write((json.dumps(message, separators=(",", ":")) + "\n").encode())
    output.flush()


def serve_stdio(source: BinaryIO, output: BinaryIO, bind: Callable[[], McpProtocol]) -> None:
    """Serve one client. Tool calls cannot run as JSON-RPC notifications."""
    negotiated = False
    initialized = False
    while line := source.readline(MAX_REQUEST_BYTES + 1):
        if len(line) > MAX_REQUEST_BYTES:
            _write(output, JsonRpcResponse.make_error(INVALID_REQUEST, "MCP frame too large"))
            return
        try:
            request = JsonRpcRequest.from_json(line.decode("utf-8"))
        except UnicodeDecodeError:
            _write(output, JsonRpcResponse.make_error(PARSE_ERROR, "Invalid UTF-8"))
            continue
        except ProtocolError as error:
            _write(output, JsonRpcResponse.make_error(error.code, error.message))
            continue

        if request.id is None:
            if request.method == "notifications/initialized" and negotiated:
                initialized = True
            continue

        if request.method == "initialize":
            version = request.params.get("protocolVersion")
            if negotiated or not isinstance(version, str) or not version:
                response = JsonRpcResponse.make_error(INVALID_PARAMS, "Invalid initialization", request.id)
            else:
                negotiated = True
                response = JsonRpcResponse.success({
                    "protocolVersion": version if version in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "ttrpg-engine-synthetic", "version": "0.2.0"},
                }, request.id)
        elif request.method == "ping":
            response = JsonRpcResponse.success({}, request.id)
        elif not initialized:
            response = JsonRpcResponse.make_error(INVALID_REQUEST, "MCP client is not initialized", request.id)
        else:
            response = bind().dispatch(request)
        _write(output, response)
