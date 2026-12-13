"""MCP (Model Context Protocol) tool adapter for ttrpg-engine.

Exposes narrow action/query tools to MCP clients (e.g., ChatGPT).
Maps commands to the typed service API with idempotency enforcement.
GM-only tool output is concealed; secret checks remain suspended.

No unrestricted SQL or administrative tools are exposed.
"""

from ttrpg_engine.integrations.mcp.adapter import (
    McpAdapter,
    McpError,
    McpSession,
)
from ttrpg_engine.integrations.mcp.protocol import (
    JsonRpcRequest,
    JsonRpcResponse,
    McpProtocol,
    ProtocolError,
)
from ttrpg_engine.integrations.mcp.tools import (
    TOOL_DEFINITIONS,
    McpTool,
    ToolCategory,
    ToolVisibility,
    get_tool,
    list_tools,
)

__all__ = [
    "McpAdapter",
    "McpError",
    "McpSession",
    "McpTool",
    "ToolCategory",
    "ToolVisibility",
    "JsonRpcRequest",
    "JsonRpcResponse",
    "McpProtocol",
    "ProtocolError",
    "TOOL_DEFINITIONS",
    "get_tool",
    "list_tools",
]