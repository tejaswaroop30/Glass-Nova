"""nova.skycore.mcp_config - Opt-in local MCP configuration, curated tool catalog, and argument validation."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple


# Tools that are PERMANENTLY forbidden from MCP exposure (even if listed in config)
FORBIDDEN_MCP_TOOLS: FrozenSet[str] = frozenset({
    "run_safe_python",
    "manage_permission",
    "grant_permission",
    "revoke_permission",
    "set_permission",
    "override_permission",
    "bypass_safety",
    "disable_safety",
    "disable_emergency_stop",
    "delete_file",
    "write_text_file",
    "read_text_file",
    "rename_file",
    "copy_file",
    "move_file",
    "create_folder",
    "open_file",
    "open_folder",
    "list_folder",
    "search_local_files",
    "inspect_document",
    "exec_shell",
    "run_command",
})

# Default minimal exposed subset when the user explicitly enables the MCP server
DEFAULT_EXPOSED_MCP_TOOLS: Tuple[str, ...] = (
    "skycore_status",
    "skycore_list_providers",
    "nova_system_status",
    "nova_calculator",
    "nova_offline_capabilities",
)


@dataclass(frozen=True)
class MCPToolSpec:
    """Explicit schema and security metadata for an MCP-exposable Nova tool."""

    name: str
    description: str
    input_schema: Dict[str, Any]
    required_permission: Optional[str] = None
    routed_action: Optional[str] = None
    read_only: bool = True

    def to_mcp_descriptor(self) -> Dict[str, Any]:
        """Return standard MCP tools/list descriptor (secret-free)."""
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": dict(self.input_schema),
            "annotations": {
                "readOnlyHint": self.read_only,
                "requiredPermission": self.required_permission or "none",
            },
        }

    def to_review_dict(self, exposed: bool) -> Dict[str, Any]:
        """Return human-readable tool/permission review entry for settings UI or diagnostics."""
        return {
            "name": self.name,
            "description": self.description,
            "exposed": bool(exposed),
            "read_only": self.read_only,
            "required_permission": self.required_permission or "none",
            "routed_action": self.routed_action or "skycore_builtin",
        }


# Explicit allow-listed catalog of safe MCP tools (no shell, no arbitrary Python, no unrestricted filesystem)
DEFAULT_MCP_TOOLS: Dict[str, MCPToolSpec] = {
    "skycore_status": MCPToolSpec(
        name="skycore_status",
        description="Get the current Nova SkyCore execution state, step count, and recent summary (read-only).",
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        required_permission=None,
        routed_action=None,
        read_only=True,
    ),
    "skycore_list_providers": MCPToolSpec(
        name="skycore_list_providers",
        description="List registered Nova SkyCore AI providers, capabilities, and active operating mode (no credentials).",
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        required_permission=None,
        routed_action=None,
        read_only=True,
    ),
    "skycore_observe_screen": MCPToolSpec(
        name="skycore_observe_screen",
        description="Observe the active window via Windows UIA and return grounded interactive element markers.",
        input_schema={
            "type": "object",
            "properties": {
                "max_targets": {"type": "integer", "minimum": 1, "maximum": 40},
            },
            "required": [],
            "additionalProperties": False,
        },
        required_permission="screen_view",
        routed_action=None,
        read_only=True,
    ),
    "skycore_abort": MCPToolSpec(
        name="skycore_abort",
        description="Immediately abort any active Nova SkyCore task and release held inputs.",
        input_schema={
            "type": "object",
            "properties": {
                "reason": {"type": "string", "maxLength": 200},
            },
            "required": [],
            "additionalProperties": False,
        },
        required_permission=None,
        routed_action=None,
        read_only=False,
    ),
    "nova_system_status": MCPToolSpec(
        name="nova_system_status",
        description="Read local CPU, memory, and battery status through Nova's approved action broker.",
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        required_permission=None,
        routed_action="system_status",
        read_only=True,
    ),
    "nova_calculator": MCPToolSpec(
        name="nova_calculator",
        description="Evaluate a safe arithmetic expression through Nova's deterministic calculator.",
        input_schema={
            "type": "object",
            "properties": {
                "expression": {"type": "string", "minLength": 1, "maxLength": 120},
            },
            "required": ["expression"],
            "additionalProperties": False,
        },
        required_permission=None,
        routed_action="calculator_operation",
        read_only=True,
    ),
    "nova_offline_capabilities": MCPToolSpec(
        name="nova_offline_capabilities",
        description="Inspect Nova's local offline AI models and hardware readiness (read-only).",
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        required_permission=None,
        routed_action="offline_capabilities",
        read_only=True,
    ),
    "nova_open_app": MCPToolSpec(
        name="nova_open_app",
        description="Launch an allow-listed Windows desktop application through Nova's action broker.",
        input_schema={
            "type": "object",
            "properties": {
                "app": {"type": "string", "minLength": 1, "maxLength": 80},
                "new_window": {"type": "boolean"},
            },
            "required": ["app"],
            "additionalProperties": False,
        },
        required_permission=None,
        routed_action="open_app",
        read_only=False,
    ),
    "nova_volume_control": MCPToolSpec(
        name="nova_volume_control",
        description="Adjust system audio volume (up, down, mute, unmute, set) through Nova's action broker.",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["up", "down", "mute", "unmute", "set"]},
                "value": {"type": "integer", "minimum": 0, "maximum": 100},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        required_permission=None,
        routed_action="volume_control",
        read_only=False,
    ),
    "nova_brightness_control": MCPToolSpec(
        name="nova_brightness_control",
        description="Adjust display brightness (up, down, set) through Nova's action broker.",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["up", "down", "set"]},
                "value": {"type": "integer", "minimum": 0, "maximum": 100},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        required_permission=None,
        routed_action="brightness_control",
        read_only=False,
    ),
    "nova_window_control": MCPToolSpec(
        name="nova_window_control",
        description="Manage desktop windows (focus, minimize, maximize, switch) with mouse_keyboard permission.",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "minLength": 1, "maxLength": 40},
                "target": {"type": "string", "maxLength": 120},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        required_permission="mouse_keyboard",
        routed_action="window_control",
        read_only=False,
    ),
    "nova_click_ui_element": MCPToolSpec(
        name="nova_click_ui_element",
        description="Click a labeled UI element on screen with mouse_keyboard permission.",
        input_schema={
            "type": "object",
            "properties": {
                "label": {"type": "string", "minLength": 1, "maxLength": 120},
                "button": {"type": "string", "enum": ["left", "right"]},
                "clicks": {"type": "integer", "minimum": 1, "maximum": 2},
            },
            "required": ["label"],
            "additionalProperties": False,
        },
        required_permission="mouse_keyboard",
        routed_action="click_ui_element",
        read_only=False,
    ),
    "nova_type_text": MCPToolSpec(
        name="nova_type_text",
        description="Type text into the focused UI field with mouse_keyboard permission.",
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "minLength": 1, "maxLength": 500},
                "press_enter": {"type": "boolean"},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
        required_permission="mouse_keyboard",
        routed_action="type_text_into_ui",
        read_only=False,
    ),
    "nova_take_screenshot": MCPToolSpec(
        name="nova_take_screenshot",
        description="Capture a screenshot through Nova's action broker with screen_view permission.",
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        required_permission="screen_view",
        routed_action="take_screenshot",
        read_only=True,
    ),
}


def validate_mcp_arguments(spec: MCPToolSpec, arguments: Any) -> Tuple[bool, str]:
    """Strictly validate incoming MCP tool arguments against the tool's JSON Schema."""
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return False, "Tool arguments must be a JSON object."

    schema = spec.input_schema or {}
    props = schema.get("properties") or {}
    required = schema.get("required") or []

    for req_key in required:
        if req_key not in arguments or arguments[req_key] is None:
            return False, f"Missing required argument '{req_key}'."

    if schema.get("additionalProperties") is False:
        unknown = set(arguments.keys()) - set(props.keys())
        if unknown:
            return False, f"Unexpected argument(s): {sorted(unknown)}."

    for key, val in arguments.items():
        if key not in props:
            continue
        rule = props[key]
        expected_type = rule.get("type")
        if expected_type == "string":
            if not isinstance(val, str):
                return False, f"Argument '{key}' must be a string."
            if "minLength" in rule and len(val.strip()) < int(rule["minLength"]):
                return False, f"Argument '{key}' is shorter than minimum length {rule['minLength']}."
            if "maxLength" in rule and len(val) > int(rule["maxLength"]):
                return False, f"Argument '{key}' exceeds maximum length {rule['maxLength']}."
        elif expected_type == "integer":
            if isinstance(val, bool) or not isinstance(val, int):
                return False, f"Argument '{key}' must be an integer."
            if "minimum" in rule and val < int(rule["minimum"]):
                return False, f"Argument '{key}' must be >= {rule['minimum']}."
            if "maximum" in rule and val > int(rule["maximum"]):
                return False, f"Argument '{key}' must be <= {rule['maximum']}."
        elif expected_type == "boolean":
            if not isinstance(val, bool):
                return False, f"Argument '{key}' must be a boolean."
        if "enum" in rule and val not in rule["enum"]:
            return False, f"Argument '{key}' must be one of {rule['enum']}."

    return True, ""


def _default_mcp_config_path() -> Path:
    base = Path(os.environ.get("APPDATA") or Path.home()) / "PC_Complete_Assistant"
    return base / "skycore_mcp.json"


@dataclass
class MCPConfig:
    """Configuration for Nova SkyCore's optional local stdio MCP server (disabled by default)."""

    enabled: bool = False
    exposed_tools: List[str] = field(default_factory=lambda: list(DEFAULT_EXPOSED_MCP_TOOLS))
    max_request_bytes: int = 65536
    tool_timeout_s: float = 20.0
    max_concurrent_requests: int = 4
    max_pending_requests: int = 16

    def __post_init__(self) -> None:
        self.enabled = bool(self.enabled)
        self.exposed_tools = self._sanitize_exposed(self.exposed_tools)
        self.max_request_bytes = max(4096, min(262144, int(self.max_request_bytes)))
        self.tool_timeout_s = max(1.0, min(120.0, float(self.tool_timeout_s)))
        self.max_concurrent_requests = max(1, min(16, int(self.max_concurrent_requests)))
        self.max_pending_requests = max(self.max_concurrent_requests, min(64, int(self.max_pending_requests)))

    @staticmethod
    def _sanitize_exposed(names: List[str]) -> List[str]:
        out: List[str] = []
        seen: set[str] = set()
        for raw in names or []:
            clean = str(raw or "").strip()
            if not clean or clean in seen:
                continue
            if clean in FORBIDDEN_MCP_TOOLS or clean not in DEFAULT_MCP_TOOLS:
                continue
            seen.add(clean)
            out.append(clean)
        return out

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)

    def set_exposed_tools(self, names: List[str]) -> List[str]:
        self.exposed_tools = self._sanitize_exposed(names)
        return list(self.exposed_tools)

    def get_exposed_specs(self) -> List[MCPToolSpec]:
        return [DEFAULT_MCP_TOOLS[n] for n in self.exposed_tools if n in DEFAULT_MCP_TOOLS and n not in FORBIDDEN_MCP_TOOLS]

    def review_tools(self) -> List[Dict[str, Any]]:
        """List all registered catalog tools with exposure status and required permissions."""
        exposed_set = set(self.exposed_tools)
        return [spec.to_review_dict(exposed=(name in exposed_set)) for name, spec in DEFAULT_MCP_TOOLS.items()]

    def to_safe_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "exposed_tools": list(self.exposed_tools),
            "max_request_bytes": self.max_request_bytes,
            "tool_timeout_s": self.tool_timeout_s,
            "max_concurrent_requests": self.max_concurrent_requests,
            "max_pending_requests": self.max_pending_requests,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MCPConfig":
        if not isinstance(data, dict):
            return cls()
        raw_exposed = data.get("exposed_tools")
        exposed = list(raw_exposed) if isinstance(raw_exposed, list) else list(DEFAULT_EXPOSED_MCP_TOOLS)
        return cls(
            enabled=bool(data.get("enabled", False)),
            exposed_tools=exposed,
            max_request_bytes=int(data.get("max_request_bytes", 65536)),
            tool_timeout_s=float(data.get("tool_timeout_s", 20.0)),
            max_concurrent_requests=int(data.get("max_concurrent_requests", 4)),
            max_pending_requests=int(data.get("max_pending_requests", 16)),
        )


def load_mcp_config(path: Optional[Path] = None) -> MCPConfig:
    """Load MCP config from DPAPI-protected storage (defaults strictly to enabled=False)."""
    cfg_path = path or _default_mcp_config_path()
    cfg = MCPConfig()
    try:
        if cfg_path.is_file():
            from nova_dpapi import load_protected_json
            data = load_protected_json(cfg_path)
            if isinstance(data, dict):
                cfg = MCPConfig.from_dict(data)
    except Exception:
        cfg = MCPConfig()

    env_flag = str(os.getenv("NOVA_SKYCORE_MCP_ENABLED", "")).strip().lower()
    if env_flag in ("1", "true", "yes"):
        cfg.enabled = True
    elif env_flag in ("0", "false", "no"):
        cfg.enabled = False
    return cfg


def save_mcp_config(config: MCPConfig, path: Optional[Path] = None) -> bool:
    """Persist MCP configuration using existing DPAPI-protected JSON storage."""
    cfg_path = path or _default_mcp_config_path()
    try:
        from nova_dpapi import dump_protected_json
        dump_protected_json(cfg_path, config.to_safe_dict(), indent=2)
        return True
    except Exception:
        return False


__all__ = [
    "FORBIDDEN_MCP_TOOLS",
    "DEFAULT_EXPOSED_MCP_TOOLS",
    "MCPToolSpec",
    "DEFAULT_MCP_TOOLS",
    "validate_mcp_arguments",
    "MCPConfig",
    "load_mcp_config",
    "save_mcp_config",
]
