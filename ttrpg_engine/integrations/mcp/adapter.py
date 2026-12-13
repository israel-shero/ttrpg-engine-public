"""Bind MCP tool calls to the authenticated service API."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ttrpg_engine.api import API_VERSION, ServiceAPI
from ttrpg_engine.integrations.mcp.protocol import INVALID_PARAMS, McpProtocol, ProtocolError
from ttrpg_engine.integrations.mcp.tools import CAMPAIGN_READ_TOOLS, get_tool, list_tools


class McpError(ValueError):
    """Safe structured service error."""

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        self.code = code
        self.message = message
        self.retryable = retryable
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class McpSession:
    """Session context supplied by the trusted transport, never tool arguments."""

    campaign_id: str
    headers: Mapping[str, str] = field(repr=False)


class McpAdapter:
    """Expose public typed actions and projections. The service authorizes each call."""

    def __init__(self, service_api: ServiceAPI) -> None:
        self._api = service_api

    def call_tool(self, session: McpSession, tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
        tool = get_tool(tool_name)
        if tool is None or (tool in CAMPAIGN_READ_TOOLS and not self._api.campaign_discovery_enabled):
            raise ProtocolError(INVALID_PARAMS, "Unknown or unsupported tool")
        if not isinstance(params, dict) or params.keys() != tool.input_schema.keys():
            raise ProtocolError(INVALID_PARAMS, "Unexpected or missing tool parameters")
        for name, kind in tool.input_schema.items():
            expected = {"object": dict, "string": str, "integer": int}.get(kind)
            value = params[name]
            if kind == "cursor":
                valid = value is None or isinstance(value, str)
            else:
                valid = type(value) is expected
            if not valid:
                raise ProtocolError(INVALID_PARAMS, f"Invalid parameter: {name}")

        if tool_name == "submit_command":
            command = params["command"]
            if command.get("campaign_id") != session.campaign_id or command.get("visibility") != "public":
                raise McpError("access_denied", "Public commands must use the session campaign")
            try:
                body = json.dumps({"api_version": API_VERSION, "command": command}, allow_nan=False)
            except (TypeError, ValueError, RecursionError) as error:
                raise ProtocolError(INVALID_PARAMS, "Invalid command payload") from error
            response = self._api.submit_command(session.headers, body)
        elif tool_name == "get_action_status":
            response = self._api.get_action_status(session.headers, campaign_id=session.campaign_id, **params)
        elif tool_name == "list_events":
            response = self._api.list_events(session.headers, campaign_id=session.campaign_id, **params)
        elif tool_name == "list_campaigns":
            response = self._api.list_campaigns(session.headers, **params)
        elif tool_name == "get_campaign_summary":
            response = self._api.get_campaign_summary(session.headers, **params)
        else:
            response = self._api.get_public_receipt(session.headers, campaign_id=session.campaign_id, **params)

        if not response.ok:
            assert response.error is not None
            raise McpError(response.error.code, response.error.message, response.status_code >= 500)
        return dict(response.data)

    def list_available_tools(self) -> list[dict[str, Any]]:
        tools = list_tools()
        if self._api.campaign_discovery_enabled:
            tools += CAMPAIGN_READ_TOOLS
        return [tool.to_dict() for tool in tools]

    def protocol(
        self, session: McpSession, *,
        extra_tools: tuple[dict[str, Any], ...] = (),
        call_extra: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        include_standard_tools: bool = True,
    ) -> McpProtocol:
        """Bind tools/list and tools/call to a trusted session for this transport."""
        protocol = McpProtocol()
        protocol.register("tools/list", lambda _: {
            "tools": (self.list_available_tools() if include_standard_tools else []) + list(extra_tools),
        })
        extra_names = {tool["name"] for tool in extra_tools}

        def call(params: dict[str, Any]) -> dict[str, Any]:
            name, arguments = params.get("name"), params.get("arguments")
            if not isinstance(name, str) or not isinstance(arguments, dict):
                raise ProtocolError(INVALID_PARAMS, "Expected tool name and arguments")
            try:
                if call_extra is not None and name in extra_names:
                    result = call_extra(name, arguments)
                elif include_standard_tools:
                    result = self.call_tool(session, name, arguments)
                else:
                    raise ProtocolError(INVALID_PARAMS, "Unknown or unsupported tool")
            except McpError as error:
                return {
                    "isError": True,
                    "content": [{"type": "text", "text": error.message}],
                    "structuredContent": {"error": {"code": error.code, "retryable": error.retryable}},
                }
            return {"structuredContent": result, "content": [{"type": "text", "text": json.dumps(result)}]}

        protocol.register("tools/call", call)
        return protocol
