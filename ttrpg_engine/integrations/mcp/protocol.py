"""MCP JSON-RPC 2.0 protocol handling.

Implements the Model Context Protocol message framing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


class ProtocolError(ValueError):
    """Raised for JSON-RPC protocol violations."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        self.code = code
        self.message = message
        self.data = data
        super().__init__(message)


# JSON-RPC 2.0 error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


@dataclass(frozen=True, slots=True)
class JsonRpcRequest:
    """JSON-RPC 2.0 request."""

    jsonrpc: str
    method: str
    params: dict[str, Any] = field(default_factory=dict)
    id: str | int | None = None

    def __post_init__(self) -> None:
        if self.jsonrpc != "2.0":
            raise ProtocolError(INVALID_REQUEST, "jsonrpc must be '2.0'")
        if not isinstance(self.method, str) or not self.method:
            raise ProtocolError(INVALID_REQUEST, "method is required")
        if not isinstance(self.params, dict):
            raise ProtocolError(INVALID_PARAMS, "params must be an object")
        if self.id is not None and type(self.id) not in (str, int):
            raise ProtocolError(INVALID_REQUEST, "invalid request ID")

    @classmethod
    def from_json(cls, data: str) -> JsonRpcRequest:
        """Parse JSON-RPC request from JSON string."""
        try:
            def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                fields = dict(pairs)
                if len(fields) != len(pairs):
                    raise ValueError("duplicate JSON field")
                return fields
            obj = json.loads(data, object_pairs_hook=unique_fields)
        except (ValueError, RecursionError):
            raise ProtocolError(PARSE_ERROR, "invalid JSON-RPC JSON") from None
        if not isinstance(obj, dict):
            raise ProtocolError(INVALID_REQUEST, "request must be an object")
        return cls(
            jsonrpc=obj.get("jsonrpc", ""),
            method=obj.get("method", ""),
            params=obj.get("params", {}),
            id=obj.get("id"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        result: dict[str, Any] = {
            "jsonrpc": self.jsonrpc,
            "method": self.method,
            "params": self.params,
        }
        if self.id is not None:
            result["id"] = self.id
        return result


@dataclass(frozen=True, slots=True)
class JsonRpcResponse:
    """JSON-RPC 2.0 response."""

    jsonrpc: str
    result: Any = None
    error: dict[str, Any] | None = None
    id: str | int | None = None

    def __post_init__(self) -> None:
        if self.jsonrpc != "2.0":
            raise ProtocolError(INVALID_REQUEST, "jsonrpc must be '2.0'")
        if self.result is None and self.error is None:
            raise ProtocolError(INVALID_REQUEST, "response must have result or error")

    @classmethod
    def success(cls, result: Any, request_id: str | int | None = None) -> JsonRpcResponse:
        """Create success response."""
        return cls(jsonrpc="2.0", result=result, id=request_id)

    @classmethod
    def make_error(
        cls,
        code: int,
        message: str,
        request_id: str | int | None = None,
        data: Any = None,
    ) -> JsonRpcResponse:
        """Create error response."""
        error_obj: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error_obj["data"] = data
        return cls(jsonrpc="2.0", error=error_obj, id=request_id)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        result: dict[str, Any] = {"jsonrpc": self.jsonrpc}
        if self.result is not None:
            result["result"] = self.result
        if self.error is not None:
            result["error"] = self.error
        if self.id is not None:
            result["id"] = self.id
        return result

    def to_json(self) -> str:
        """Serialize to JSON string."""
        return json.dumps(self.to_dict(), separators=(",", ":"))


class McpProtocol:
    """MCP protocol handler for JSON-RPC messages."""

    def __init__(self) -> None:
        self._handlers: dict[str, Any] = {}

    def register(self, method: str, handler: Any) -> None:
        """Register a method handler."""
        self._handlers[method] = handler

    def handle(self, request_json: str) -> str:
        """Handle a JSON-RPC request and return response JSON."""
        try:
            request = JsonRpcRequest.from_json(request_json)
        except ProtocolError as exc:
            return JsonRpcResponse.make_error(exc.code, exc.message).to_json()
        return self.dispatch(request).to_json()

    def dispatch(self, request: JsonRpcRequest) -> JsonRpcResponse:
        """Dispatch an already decoded request."""
        handler = self._handlers.get(request.method)
        if handler is None:
            return JsonRpcResponse.make_error(
                METHOD_NOT_FOUND,
                f"method not found: {request.method}",
                request.id,
            )

        try:
            result = handler(request.params)
            return JsonRpcResponse.success(result, request.id)
        except ProtocolError as exc:
            return JsonRpcResponse.make_error(exc.code, exc.message, request.id, exc.data)
        except Exception:
            return JsonRpcResponse.make_error(INTERNAL_ERROR, "Internal service error", request.id)
