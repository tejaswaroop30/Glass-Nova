"""nova.skycore - Nova SkyCore Phase 1: Safety, Execution Control & Core State Machine."""
from __future__ import annotations

from .engine import ObserverFn, PlannerFn, SkyCoreEngine, VerifierFn
from .executor import (
    BackgroundUIAExecutor,
    ExecutionMode,
    INTERACTION_TO_PATTERN,
    SkyExecutionResult,
    VerificationStatus,
)
from .grounding import (
    BoundingRect,
    GroundedObservation,
    GroundedTarget,
    GroundingSource,
    HybridGroundingEngine,
    UIA_PATTERN_IDS,
    annotate_set_of_mark,
    downscale_vision_snapshot,
    is_window_hung,
    run_uia_bounded,
)
from .mcp_config import (
    DEFAULT_EXPOSED_MCP_TOOLS,
    DEFAULT_MCP_TOOLS,
    FORBIDDEN_MCP_TOOLS,
    MCPConfig,
    MCPToolSpec,
    load_mcp_config,
    save_mcp_config,
    validate_mcp_arguments,
)
from .mcp_server import (
    MCP_PROTOCOL_VERSION,
    SkyCoreMCPServer,
)
from .providers import (
    AnthropicProvider,
    GeminiProvider,
    LOCAL_INFERENCE_LOCK,
    OllamaProvider,
    OpenAICompatProvider,
    ProviderCapabilities,
    ProviderConfig,
    ProviderErrorKind,
    ProviderOrchestrator,
    ProviderRegistry,
    ProviderRequest,
    ProviderResponse,
    SkyCoreModelPlanner,
    SkyProvider,
    TaskComplexity,
    TokenUsage,
    build_default_registry,
    load_provider_config,
    redact_provider_text,
    save_provider_config,
    validate_structured_plan,
)
from .safety import (
    DoubleEscDetector,
    EmergencyStopMonitor,
    HumanTakeoverDetector,
    SkySafetyGate,
    release_held_inputs,
)
from .reflex import (
    REFLEX_ALLOWED_ACTIONS,
    discover_installed_start_menu_apps,
    get_installed_apps_cache,
    match_skycore_reflex,
    match_streaming_instant_control,
    prewarm_installed_apps_cache_async,
    refresh_installed_apps_cache,
)
from .types import (
    ACTIVE_STATES,
    InvalidStateTransitionError,
    SkyAction,
    SkyRunSnapshot,
    SkyState,
    SkySteeringMessage,
    SkyStepRecord,
    SkyTaskConfig,
    TERMINAL_STATES,
    VALID_TRANSITIONS,
    utc_now_iso,
)

# L2: Lazy-load optional PySide6 visual widgets so headless backend imports never pull PySide6 eagerly
def __getattr__(name: str):
    if name == "SkyCoreAnnotationOverlay":
        try:
            from .ui_overlay import SkyCoreAnnotationOverlay
            return SkyCoreAnnotationOverlay
        except Exception:
            return None
    if name == "SkyCoreWorkingPill":
        try:
            from .ui_pill import SkyCoreWorkingPill
            return SkyCoreWorkingPill
        except Exception:
            return None
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "SkyState",
    "ACTIVE_STATES",
    "TERMINAL_STATES",
    "VALID_TRANSITIONS",
    "InvalidStateTransitionError",
    "SkyAction",
    "SkySteeringMessage",
    "SkyStepRecord",
    "SkyTaskConfig",
    "SkyRunSnapshot",
    "utc_now_iso",
    "release_held_inputs",
    "DoubleEscDetector",
    "EmergencyStopMonitor",
    "HumanTakeoverDetector",
    "SkySafetyGate",
    "REFLEX_ALLOWED_ACTIONS",
    "discover_installed_start_menu_apps",
    "get_installed_apps_cache",
    "match_skycore_reflex",
    "match_streaming_instant_control",
    "prewarm_installed_apps_cache_async",
    "refresh_installed_apps_cache",
    "SkyCoreEngine",
    "PlannerFn",
    "ObserverFn",
    "VerifierFn",
    "GroundingSource",
    "UIA_PATTERN_IDS",
    "BoundingRect",
    "GroundedTarget",
    "GroundedObservation",
    "annotate_set_of_mark",
    "downscale_vision_snapshot",
    "is_window_hung",
    "run_uia_bounded",
    "HybridGroundingEngine",
    "ExecutionMode",
    "VerificationStatus",
    "INTERACTION_TO_PATTERN",
    "SkyExecutionResult",
    "BackgroundUIAExecutor",
    "LOCAL_INFERENCE_LOCK",
    "ProviderErrorKind",
    "TaskComplexity",
    "ProviderCapabilities",
    "TokenUsage",
    "ProviderRequest",
    "ProviderResponse",
    "SkyProvider",
    "GeminiProvider",
    "OllamaProvider",
    "OpenAICompatProvider",
    "AnthropicProvider",
    "ProviderConfig",
    "ProviderRegistry",
    "ProviderOrchestrator",
    "SkyCoreModelPlanner",
    "build_default_registry",
    "load_provider_config",
    "save_provider_config",
    "validate_structured_plan",
    "redact_provider_text",
    "SkyCoreAnnotationOverlay",
    "SkyCoreWorkingPill",
    "FORBIDDEN_MCP_TOOLS",
    "DEFAULT_EXPOSED_MCP_TOOLS",
    "DEFAULT_MCP_TOOLS",
    "MCPToolSpec",
    "MCPConfig",
    "load_mcp_config",
    "save_mcp_config",
    "validate_mcp_arguments",
    "MCP_PROTOCOL_VERSION",
    "SkyCoreMCPServer",
]
