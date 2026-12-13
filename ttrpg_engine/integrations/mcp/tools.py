"""MCP tool definitions for ttrpg-engine.

Defines narrow action/query tools mapped to the service API.
No unrestricted SQL or administrative tools.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ttrpg_engine.contracts import IDENTIFIER, SCHEMA_VERSION


_COMMAND_PROPERTIES: dict[str, Any] = {
    "schema_version": {"type": "integer", "const": SCHEMA_VERSION},
    "campaign_id": {"type": "string"},
    "request_id": {"type": "string"},
    "intent_id": {"type": "string"},
    "action_id": {"type": "string"},
    "expected_revision": {"type": "integer", "minimum": 0},
    "action": {"type": "string"},
    "actor_id": {"type": "string"},
    "target_id": {"type": ["string", "null"]},
    "rules_version": {"type": "string"},
    "visibility": {"type": "string", "const": "public"},
    "parameters": {"type": "object"},
}


class ToolCategory(StrEnum):
    """Tool categories."""

    CHARACTER = "character"
    COMBAT = "combat"
    EXPLORATION = "exploration"
    QUERY = "query"


class ToolVisibility(StrEnum):
    """Tool visibility levels."""

    PUBLIC = "public"
    AUTHENTICATED = "authenticated"
    GM_ONLY = "gm_only"


@dataclass(frozen=True, slots=True)
class McpTool:
    """MCP tool definition."""

    name: str
    description: str
    category: ToolCategory
    visibility: ToolVisibility
    input_schema: dict[str, str]
    api_method: str
    idempotent: bool = False
    requires_target: bool = False

    def __post_init__(self) -> None:
        if not self.name or not IDENTIFIER.fullmatch(self.name):
            raise ValueError(f"invalid tool name: {self.name}")
        if not self.description.strip():
            raise ValueError("tool description is required")
        if not isinstance(self.category, ToolCategory):
            raise ValueError("invalid category")
        if not isinstance(self.visibility, ToolVisibility):
            raise ValueError("invalid visibility")
        if not self.api_method:
            raise ValueError("api_method is required")

    def to_dict(self) -> dict[str, Any]:
        properties: dict[str, Any] = {
            name: {"type": ["string", "null"] if kind == "cursor" else kind}
            for name, kind in self.input_schema.items()
        }
        if self.api_method == "submit_command":
            properties["command"] = {
                "type": "object", "properties": _COMMAND_PROPERTIES,
                "required": list(_COMMAND_PROPERTIES), "additionalProperties": False,
            }
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": {
                "type": "object", "properties": properties,
                "required": list(properties), "additionalProperties": False,
            },
        }


TOOL_DEFINITIONS: tuple[McpTool, ...] = (
    McpTool(
        "submit_command", "Submit a typed public command using a stable request and action ID",
        ToolCategory.COMBAT, ToolVisibility.AUTHENTICATED, {"command": "object"}, "submit_command",
    ),
    McpTool(
        "get_action_status", "Check whether your public action committed without rerolling",
        ToolCategory.QUERY, ToolVisibility.AUTHENTICATED,
        {"actor_id": "string", "action_id": "string"}, "get_action_status",
    ),
    McpTool(
        "list_events", "List public campaign events. Supply null for the first cursor",
        ToolCategory.QUERY, ToolVisibility.AUTHENTICATED, {"cursor": "cursor", "limit": "integer"}, "list_events",
    ),
    McpTool(
        "get_public_receipt", "Confirm a persisted public receipt using its opaque ID from list_events",
        ToolCategory.QUERY, ToolVisibility.AUTHENTICATED, {"receipt_id": "string"}, "get_public_receipt",
    ),
)


CAMPAIGN_READ_TOOLS: tuple[McpTool, ...] = (
    McpTool(
        "list_campaigns", "List campaigns available to the authenticated player",
        ToolCategory.QUERY, ToolVisibility.AUTHENTICATED,
        {"cursor": "cursor", "limit": "integer"}, "list_campaigns",
    ),
    McpTool(
        "get_campaign_summary", "Read the player-visible summary for an eligible campaign",
        ToolCategory.QUERY, ToolVisibility.AUTHENTICATED,
        {"campaign_id": "string"}, "get_campaign_summary",
    ),
)


def get_tool(name: str) -> McpTool | None:
    """Get tool by name."""
    for tool in TOOL_DEFINITIONS + CAMPAIGN_READ_TOOLS:
        if tool.name == name:
            return tool
    return None


def list_tools(visibility: ToolVisibility | None = None) -> tuple[McpTool, ...]:
    """List tools, optionally filtered by visibility."""
    if visibility is None:
        return TOOL_DEFINITIONS
    return tuple(t for t in TOOL_DEFINITIONS if t.visibility == visibility)
