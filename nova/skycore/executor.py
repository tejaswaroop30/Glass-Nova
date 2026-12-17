"""nova.skycore.executor - Background UIA executor, controlled hybrid fallback, and post-action verification."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple, Union

from .grounding import (
    GroundedTarget,
    GroundingSource,
    HybridGroundingEngine,
    UIA_PATTERN_IDS,
    is_window_hung,
    run_uia_bounded,
)
from .safety import SkySafetyGate
from .types import SkyAction, _safe_redact


class ExecutionMode(str, Enum):
    """Execution strategy used for a grounded SkyCore action."""

    BACKGROUND_UIA = "background_uia"
    FOREGROUND_UIA = "foreground_uia"
    VISUAL_FALLBACK = "visual_fallback"
    BLOCKED = "blocked"


class VerificationStatus(str, Enum):
    """Structured post-action verification outcome."""

    VERIFIED = "verified"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    STALE_TARGET = "stale_target"


# Map semantic interaction names to required UIA pattern name
INTERACTION_TO_PATTERN: Dict[str, str] = {
    "invoke": "InvokePattern",
    "click": "InvokePattern",
    "press": "InvokePattern",
    "set_value": "ValuePattern",
    "type": "ValuePattern",
    "fill": "ValuePattern",
    "toggle": "TogglePattern",
    "check": "TogglePattern",
    "uncheck": "TogglePattern",
    "select": "SelectionItemPattern",
    "choose": "SelectionItemPattern",
    "expand": "ExpandCollapsePattern",
    "collapse": "ExpandCollapsePattern",
}

_PATTERN_INTERFACE_NAMES: Dict[str, str] = {
    "InvokePattern": "IUIAutomationInvokePattern",
    "ValuePattern": "IUIAutomationValuePattern",
    "TogglePattern": "IUIAutomationTogglePattern",
    "SelectionItemPattern": "IUIAutomationSelectionItemPattern",
    "ExpandCollapsePattern": "IUIAutomationExpandCollapsePattern",
}


@dataclass
class SkyExecutionResult:
    """Structured outcome returned by BackgroundUIAExecutor."""

    ok: bool
    verified: bool
    mode: ExecutionMode
    verification_status: VerificationStatus
    message: str
    fallback_required: bool = False
    recommended_fallback: str = ""
    permission_denied: bool = False
    denied: bool = False
    aborted: bool = False
    stale_target: bool = False
    cursor_moved: bool = False
    high_risk_confirmed: Optional[bool] = None
    diagnostics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        safe_diag = {}
        for k, v in (self.diagnostics or {}).items():
            safe_diag[str(k)] = _safe_redact(str(v))[:200] if isinstance(v, str) else v
        return {
            "ok": self.ok,
            "verified": self.verified,
            "mode": self.mode.value,
            "verification_status": self.verification_status.value,
            "message": _safe_redact(self.message)[:300],
            "fallback_required": self.fallback_required,
            "recommended_fallback": self.recommended_fallback,
            "permission_denied": self.permission_denied,
            "denied": self.denied,
            "aborted": self.aborted,
            "stale_target": self.stale_target,
            "cursor_moved": self.cursor_moved,
            "high_risk_confirmed": self.high_risk_confirmed,
            "diagnostics": safe_diag,
        }


def _query_pattern_interface(element: Any, pattern_name: str, uia_module: Any = None) -> Any:
    """Obtain a usable pattern object from a live UIA COM element or a test double."""
    pat_id = UIA_PATTERN_IDS.get(pattern_name)
    if pat_id is None or element is None:
        return None
    try:
        raw_pat = element.GetCurrentPattern(pat_id)
    except Exception:
        return None
    if raw_pat is None:
        return None
    # If the pattern already exposes the Python method directly (e.g., mock/test double), return as-is
    iface_name = _PATTERN_INTERFACE_NAMES.get(pattern_name, "")
    if hasattr(raw_pat, "QueryInterface") and uia_module is not None and iface_name:
        iface = getattr(uia_module, iface_name, None)
        if iface is not None:
            try:
                return raw_pat.QueryInterface(iface)
            except Exception:
                return None
    return raw_pat


def _is_uia_element_alive(element: Any) -> Tuple[bool, str]:
    """Check whether a UIA element is still attached, enabled, and accessible."""
    if element is None:
        return False, "Missing UIA element reference."
    try:
        enabled = getattr(element, "CurrentIsEnabled", True)
        if enabled is False:
            return False, "Target UIA element is disabled."
        offscreen = getattr(element, "CurrentIsOffscreen", False)
        if offscreen is True:
            return False, "Target UIA element is offscreen or hidden."
        rect = getattr(element, "CurrentBoundingRectangle", None)
        if rect is not None:
            w = int(rect.right) - int(rect.left)
            h = int(rect.bottom) - int(rect.top)
            if w <= 0 or h <= 0:
                return False, "Target UIA element has empty bounding rectangle."
        return True, ""
    except Exception as exc:
        return False, f"Target UIA element is stale or destroyed ({type(exc).__name__})."


def _resolve_interaction_pattern(interaction: str, available_patterns: frozenset[str]) -> Optional[str]:
    clean = str(interaction or "").strip().lower()
    if clean in INTERACTION_TO_PATTERN:
        wanted = INTERACTION_TO_PATTERN[clean]
        return wanted if wanted in available_patterns else None
    # Default priority when interaction is unspecified
    for pat in ("InvokePattern", "TogglePattern", "SelectionItemPattern", "ExpandCollapsePattern", "ValuePattern"):
        if pat in available_patterns:
            return pat
    return None


def _default_focus_hwnd(hwnd: int) -> bool:
    if not hwnd:
        return False
    try:
        from desktop_agent import _force_foreground_window
        return bool(_force_foreground_window(int(hwnd)))
    except Exception:
        return False


class BackgroundUIAExecutor:
    """Executes grounded SkyCore targets via background UIA first, with controlled fallback and verification.

    Preference order:
      1. Background UIA (Invoke, Value, Toggle, SelectionItem, ExpandCollapse) — zero cursor movement.
      2. Foreground UIA (only when allow_foreground_fallback=True).
      3. Visual coordinate fallback through ApprovedActionBroker (only when allow_foreground_fallback=True).

    Every execution path enforces abort checks, stale-target checks, SkySafetyGate, and PermissionManager.
    """

    def __init__(
        self,
        grounding: HybridGroundingEngine,
        safety_gate: SkySafetyGate,
        focus_window_fn: Optional[Callable[[int], bool]] = None,
        uia_module_fn: Optional[Callable[[], Any]] = None,
        visual_diff_fn: Optional[Callable[[bytes, bytes, Tuple[int, int], Dict[str, Any]], Dict[str, Any]]] = None,
        capture_after_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        uia_call_timeout_s: float = 2.0,
        is_window_hung_fn: Optional[Callable[[int], bool]] = None,
    ):
        self.grounding = grounding
        self.safety_gate = safety_gate
        self._focus_window = focus_window_fn or _default_focus_hwnd
        self._uia_module_fn = uia_module_fn
        self._visual_diff_fn = visual_diff_fn
        self._capture_after_fn = (
            capture_after_fn
            or getattr(grounding, "_capture_screen", None)
            or getattr(grounding, "_capture_fn", None)
        )
        self._uia_call_timeout_s = max(0.1, float(uia_call_timeout_s))
        self._is_window_hung = is_window_hung_fn or is_window_hung

    def _get_uia_module(self) -> Any:
        if self._uia_module_fn is not None:
            try:
                return self._uia_module_fn()
            except Exception:
                return None
        try:
            from desktop_agent import _get_uia
            _uia, mod = _get_uia()
            return mod
        except Exception:
            return None

    def _check_safety_and_permission(
        self,
        target: GroundedTarget,
        interaction: str,
        value: Optional[str],
        description: str,
        high_risk_override: bool,
        abort_event: Optional[threading.Event],
    ) -> Tuple[Optional[SkyExecutionResult], Optional[bool]]:
        """Enforce abort, high-risk confirmation, and mouse_keyboard permission before any UIA action."""
        if abort_event is not None and abort_event.is_set():
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=ExecutionMode.BLOCKED,
                verification_status=VerificationStatus.FAILED,
                message="Action prevented: SkyCore run is aborted.",
                denied=True,
                aborted=True,
            ), None

        inter_norm = str(interaction or "").strip().lower()
        is_text_input = inter_norm in ("set_value", "type", "fill")
        text_val = str(value or "")
        synthetic_action = SkyAction(
            action="type_text_into_ui" if is_text_input else "click_ui_element",
            arguments={"text": text_val} if is_text_input else {"label": target.name or "element"},
            description=(
                description
                or (f"{inter_norm or 'set_value'} '{target.name}': {text_val[:120]}" if is_text_input else f"{inter_norm or 'interact'} '{target.name}'")
            ),
            high_risk_override=high_risk_override,
        )

        # H5: Validate proposed action & value against ACTION_SCHEMAS / DANGEROUS_PATTERNS before UIA execution
        try:
            from nova_action_router import validate_proposed_action
            valid, val_reason = validate_proposed_action(synthetic_action.to_broker_dict())
            if not valid:
                return SkyExecutionResult(
                    ok=False,
                    verified=False,
                    mode=ExecutionMode.BLOCKED,
                    verification_status=VerificationStatus.FAILED,
                    message=f"Blocked unsafe UIA value/action: {val_reason}",
                    denied=True,
                ), None
        except Exception as exc:
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=ExecutionMode.BLOCKED,
                verification_status=VerificationStatus.FAILED,
                message=f"Blocked fail-closed: action validation unavailable ({type(exc).__name__}).",
                denied=True,
            ), None

        high_risk_reason = self.safety_gate.classify_high_risk(synthetic_action)
        high_risk_confirmed: Optional[bool] = None
        if high_risk_reason is not None:
            confirm_cb = getattr(self.safety_gate, "_confirm_high_risk", None)
            if not callable(confirm_cb):
                return SkyExecutionResult(
                    ok=False,
                    verified=False,
                    mode=ExecutionMode.BLOCKED,
                    verification_status=VerificationStatus.FAILED,
                    message=f"Blocked fail-closed: {high_risk_reason} (no user confirmation handler).",
                    permission_denied=True,
                    denied=True,
                    high_risk_confirmed=False,
                ), False
            approved = bool(confirm_cb(synthetic_action, high_risk_reason))
            high_risk_confirmed = approved
            if not approved:
                return SkyExecutionResult(
                    ok=False,
                    verified=False,
                    mode=ExecutionMode.BLOCKED,
                    verification_status=VerificationStatus.FAILED,
                    message=f"User declined high-risk action: {high_risk_reason}",
                    permission_denied=True,
                    denied=True,
                    high_risk_confirmed=False,
                ), False

        if abort_event is not None and abort_event.is_set():
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=ExecutionMode.BLOCKED,
                verification_status=VerificationStatus.FAILED,
                message="Action prevented: SkyCore run aborted during confirmation.",
                denied=True,
                aborted=True,
                high_risk_confirmed=high_risk_confirmed,
            ), high_risk_confirmed

        perm_desc = f"Execute skycore_uia_{interaction or 'interact'}: {synthetic_action.description}"
        if not self.safety_gate.permissions.request_permission("mouse_keyboard", perm_desc):
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=ExecutionMode.BLOCKED,
                verification_status=VerificationStatus.FAILED,
                message="Permission 'mouse_keyboard' was denied.",
                permission_denied=True,
                denied=True,
                high_risk_confirmed=high_risk_confirmed,
            ), high_risk_confirmed

        if abort_event is not None and abort_event.is_set():
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=ExecutionMode.BLOCKED,
                verification_status=VerificationStatus.FAILED,
                message="Action prevented: SkyCore run aborted after permission check.",
                denied=True,
                aborted=True,
                high_risk_confirmed=high_risk_confirmed,
            ), high_risk_confirmed

        return None, high_risk_confirmed

    def _run_uia_pattern(
        self,
        target: GroundedTarget,
        pattern_name: str,
        interaction: str,
        value: Optional[str],
        mode: ExecutionMode,
        high_risk_confirmed: Optional[bool],
    ) -> SkyExecutionResult:
        """Invoke a single UIA pattern and verify the resulting UI state transition."""
        elem = target.uia_element
        alive, alive_err = _is_uia_element_alive(elem)
        if not alive:
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=mode,
                verification_status=VerificationStatus.STALE_TARGET,
                message=alive_err,
                stale_target=True,
                high_risk_confirmed=high_risk_confirmed,
                diagnostics={"pattern": pattern_name, "target_id": target.target_id},
            )

        uia_mod = self._get_uia_module()
        pat = _query_pattern_interface(elem, pattern_name, uia_module=uia_mod)
        if pat is None:
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=mode,
                verification_status=VerificationStatus.FAILED,
                message=f"UIA pattern '{pattern_name}' is no longer available on '{target.name}'.",
                fallback_required=True,
                recommended_fallback="foreground_uia" if mode == ExecutionMode.BACKGROUND_UIA else "visual_coordinate",
                high_risk_confirmed=high_risk_confirmed,
                diagnostics={"pattern": pattern_name, "target_id": target.target_id},
            )

        diag: Dict[str, Any] = {
            "pattern": pattern_name,
            "target_id": target.target_id,
            "marker_id": target.marker_id,
            "control_type": target.control_type,
        }

        try:
            if pattern_name == "InvokePattern":
                pat.Invoke()
                diag["needs_invoke_verify"] = True
                return SkyExecutionResult(
                    ok=True,
                    verified=False,
                    mode=mode,
                    verification_status=VerificationStatus.UNCERTAIN,
                    message=f"Invoked '{target.name}' via {mode.value}.",
                    cursor_moved=False,
                    high_risk_confirmed=high_risk_confirmed,
                    diagnostics=diag,
                )

            if pattern_name == "ValuePattern":
                text_val = str(value if value is not None else "")
                pat.SetValue(text_val)
                after_val = getattr(pat, "CurrentValue", None)
                diag["value_length"] = len(text_val)
                if after_val is not None:
                    after_str = str(after_val)
                    # M13: Password / masked fields return bullets or asterisks instead of plaintext
                    is_masked = (
                        bool(text_val)
                        and len(after_str) == len(text_val)
                        and set(after_str) <= {"*", "•", "●"}
                    )
                    matched = (after_str == text_val) or is_masked
                    status = VerificationStatus.VERIFIED if matched else VerificationStatus.FAILED
                    return SkyExecutionResult(
                        ok=matched,
                        verified=matched,
                        mode=mode,
                        verification_status=status,
                        message=(
                            f"Set value on '{target.name}' via {mode.value} (verified)."
                            if matched
                            else f"SetValue on '{target.name}' did not persist expected value."
                        ),
                        cursor_moved=False,
                        high_risk_confirmed=high_risk_confirmed,
                        diagnostics=diag,
                    )
                return SkyExecutionResult(
                    ok=True,
                    verified=False,
                    mode=mode,
                    verification_status=VerificationStatus.UNCERTAIN,
                    message=f"Set value on '{target.name}' via {mode.value} (readback unavailable).",
                    cursor_moved=False,
                    high_risk_confirmed=high_risk_confirmed,
                    diagnostics=diag,
                )

            if pattern_name == "TogglePattern":
                before_state = getattr(pat, "CurrentToggleState", None)
                inter_lower = str(interaction or "").strip().lower()
                # M13: Honor explicit check/uncheck desired state instead of blindly toggling
                desired_state = 1 if inter_lower == "check" else (0 if inter_lower == "uncheck" else None)
                if desired_state is not None and before_state is not None and int(before_state) == desired_state:
                    diag["before_state"] = before_state
                    diag["after_state"] = before_state
                    return SkyExecutionResult(
                        ok=True,
                        verified=True,
                        mode=mode,
                        verification_status=VerificationStatus.VERIFIED,
                        message=f"'{target.name}' is already {'checked' if desired_state == 1 else 'unchecked'}.",
                        cursor_moved=False,
                        high_risk_confirmed=high_risk_confirmed,
                        diagnostics=diag,
                    )
                pat.Toggle()
                after_state = getattr(pat, "CurrentToggleState", None)
                diag["before_state"] = before_state
                diag["after_state"] = after_state
                if before_state is not None and after_state is not None:
                    changed = (
                        (int(after_state) == desired_state)
                        if desired_state is not None
                        else (after_state != before_state)
                    )
                    status = VerificationStatus.VERIFIED if changed else VerificationStatus.FAILED
                    return SkyExecutionResult(
                        ok=changed,
                        verified=changed,
                        mode=mode,
                        verification_status=status,
                        message=(
                            f"Toggled '{target.name}' ({before_state} -> {after_state}) via {mode.value}."
                            if changed
                            else f"Toggle on '{target.name}' did not change state ({before_state})."
                        ),
                        cursor_moved=False,
                        high_risk_confirmed=high_risk_confirmed,
                        diagnostics=diag,
                    )
                return SkyExecutionResult(
                    ok=True,
                    verified=False,
                    mode=mode,
                    verification_status=VerificationStatus.UNCERTAIN,
                    message=f"Toggled '{target.name}' via {mode.value} (state readback unavailable).",
                    cursor_moved=False,
                    high_risk_confirmed=high_risk_confirmed,
                    diagnostics=diag,
                )

            if pattern_name == "SelectionItemPattern":
                pat.Select()
                is_sel = getattr(pat, "CurrentIsSelected", None)
                diag["is_selected"] = is_sel
                if is_sel is not None:
                    ok_sel = bool(is_sel)
                    status = VerificationStatus.VERIFIED if ok_sel else VerificationStatus.FAILED
                    return SkyExecutionResult(
                        ok=ok_sel,
                        verified=ok_sel,
                        mode=mode,
                        verification_status=status,
                        message=(
                            f"Selected '{target.name}' via {mode.value} (verified)."
                            if ok_sel
                            else f"Select on '{target.name}' did not mark item selected."
                        ),
                        cursor_moved=False,
                        high_risk_confirmed=high_risk_confirmed,
                        diagnostics=diag,
                    )
                return SkyExecutionResult(
                    ok=True,
                    verified=False,
                    mode=mode,
                    verification_status=VerificationStatus.UNCERTAIN,
                    message=f"Selected '{target.name}' via {mode.value} (readback unavailable).",
                    cursor_moved=False,
                    high_risk_confirmed=high_risk_confirmed,
                    diagnostics=diag,
                )

            if pattern_name == "ExpandCollapsePattern":
                before_ec = getattr(pat, "CurrentExpandCollapseState", None)
                want_collapse = str(interaction or "").strip().lower() == "collapse"
                if want_collapse:
                    pat.Collapse()
                else:
                    pat.Expand()
                after_ec = getattr(pat, "CurrentExpandCollapseState", None)
                diag["before_state"] = before_ec
                diag["after_state"] = after_ec
                if before_ec is not None and after_ec is not None:
                    expected_target = 0 if want_collapse else 1
                    verified = (after_ec != before_ec) or (after_ec == expected_target)
                    status = VerificationStatus.VERIFIED if verified else VerificationStatus.FAILED
                    return SkyExecutionResult(
                        ok=verified,
                        verified=verified,
                        mode=mode,
                        verification_status=status,
                        message=(
                            f"{'Collapsed' if want_collapse else 'Expanded'} '{target.name}' via {mode.value}."
                            if verified
                            else f"ExpandCollapse on '{target.name}' did not reach target state."
                        ),
                        cursor_moved=False,
                        high_risk_confirmed=high_risk_confirmed,
                        diagnostics=diag,
                    )
                return SkyExecutionResult(
                    ok=True,
                    verified=False,
                    mode=mode,
                    verification_status=VerificationStatus.UNCERTAIN,
                    message=f"{'Collapsed' if want_collapse else 'Expanded'} '{target.name}' via {mode.value} (readback unavailable).",
                    cursor_moved=False,
                    high_risk_confirmed=high_risk_confirmed,
                    diagnostics=diag,
                )

        except Exception as exc:
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=mode,
                verification_status=VerificationStatus.STALE_TARGET if "COMError" in type(exc).__name__ else VerificationStatus.FAILED,
                message=f"UIA {pattern_name} failed on '{target.name}': {type(exc).__name__}: {exc}",
                stale_target="COMError" in type(exc).__name__,
                high_risk_confirmed=high_risk_confirmed,
                diagnostics=diag,
            )

        return SkyExecutionResult(
            ok=False,
            verified=False,
            mode=mode,
            verification_status=VerificationStatus.FAILED,
            message=f"Unsupported UIA pattern '{pattern_name}'.",
            high_risk_confirmed=high_risk_confirmed,
            diagnostics=diag,
        )

    def _verify_invoke(self, target: GroundedTarget, abort_event: Optional[threading.Event] = None) -> Tuple[VerificationStatus, str]:
        """Verify InvokePattern outcome via bounded MTA element liveness check or visual diff."""
        # M7: Check COM element liveness on the persistent MTA worker with a strict timeout
        ok_alive, alive_pair, _err_alive = run_uia_bounded(
            lambda: _is_uia_element_alive(target.uia_element),
            timeout_s=0.5,
            abort_event=abort_event,
        )
        if ok_alive and isinstance(alive_pair, tuple) and not alive_pair[0]:
            return VerificationStatus.VERIFIED, "Element dismissed/closed after invoke."

        obs = self.grounding.latest_observation
        if obs is not None and obs.screen_meta.get("bytes") and self._capture_after_fn is not None:
            try:
                try:
                    after_meta = self._capture_after_fn(max_dimension=1024, quality=65, prefer_active_monitor=True)
                except TypeError:
                    after_meta = self._capture_after_fn(prefer_active_monitor=True)
                before_title = str(obs.window_title or "")
                after_title = str(after_meta.get("active_window") or "")
                if before_title and after_title and before_title != after_title:
                    return VerificationStatus.VERIFIED, f"Active window changed to '{after_title}'."
                after_bytes = after_meta.get("bytes") or b""
                if after_bytes:
                    if self._visual_diff_fn is not None:
                        diff = self._visual_diff_fn(obs.screen_meta["bytes"], after_bytes, target.center, after_meta)
                    else:
                        from screen_agent import compute_visual_change
                        diff = compute_visual_change(obs.screen_meta["bytes"], after_bytes, focus_point=target.center, meta=after_meta)
                    if diff.get("changed") or float(diff.get("local_changed_ratio", 0.0) or 0.0) >= 0.02:
                        return VerificationStatus.VERIFIED, "Visual UI change confirmed after invoke."
            except Exception:
                pass
        return VerificationStatus.UNCERTAIN, "Invoke succeeded; no immediate element dismissal or visual diff captured."

    def _run_uia_pattern_bounded(
        self,
        target: GroundedTarget,
        pattern_name: str,
        interaction: str,
        value: Optional[str],
        mode: ExecutionMode,
        high_risk_confirmed: Optional[bool],
        abort_event: Optional[threading.Event] = None,
    ) -> SkyExecutionResult:
        """Execute a UIA pattern under hung-window detection, strict timeout, and abort monitoring."""
        if target.hwnd and self._is_window_hung(target.hwnd):
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=ExecutionMode.BLOCKED,
                verification_status=VerificationStatus.FAILED,
                message=f"Target window (hwnd={target.hwnd}) is not responding (hung).",
                high_risk_confirmed=high_risk_confirmed,
                diagnostics={"pattern": pattern_name, "hung_window": True, "hwnd": int(target.hwnd)},
            )

        ok_call, val, err_reason = run_uia_bounded(
            lambda: self._run_uia_pattern(
                target=target,
                pattern_name=pattern_name,
                interaction=interaction,
                value=value,
                mode=mode,
                high_risk_confirmed=high_risk_confirmed,
            ),
            timeout_s=self._uia_call_timeout_s,
            abort_event=abort_event,
        )
        if ok_call and isinstance(val, SkyExecutionResult):
            # H10: Run post-invoke verification OUTSIDE the UIA COM timeout wrapper so slow
            # screenshot capture / visual diff cannot cause a false timeout after Invoke() succeeded.
            if val.diagnostics.pop("needs_invoke_verify", False):
                ver_status, ver_note = self._verify_invoke(target, abort_event=abort_event)
                val.diagnostics["verify_note"] = ver_note
                val.verification_status = ver_status
                val.ok = ver_status != VerificationStatus.FAILED
                val.verified = ver_status == VerificationStatus.VERIFIED
                val.message = f"Invoked '{target.name}' via {mode.value} ({ver_status.value})."
            return val
        if err_reason == "aborted":
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=ExecutionMode.BLOCKED,
                verification_status=VerificationStatus.FAILED,
                message="Action aborted while UIA call was in progress.",
                denied=True,
                aborted=True,
                high_risk_confirmed=high_risk_confirmed,
                diagnostics={"pattern": pattern_name, "aborted_during_uia": True},
            )
        if err_reason == "timeout":
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=mode,
                verification_status=VerificationStatus.FAILED,
                message=(
                    f"UIA {pattern_name} on '{target.name}' timed out after "
                    f"{self._uia_call_timeout_s:.1f}s (target window may be hung)."
                ),
                high_risk_confirmed=high_risk_confirmed,
                diagnostics={
                    "pattern": pattern_name,
                    "timed_out": True,
                    "timeout_s": self._uia_call_timeout_s,
                },
            )
        return SkyExecutionResult(
            ok=False,
            verified=False,
            mode=mode,
            verification_status=VerificationStatus.FAILED,
            message=f"UIA {pattern_name} failed: {err_reason or 'unknown error'}",
            high_risk_confirmed=high_risk_confirmed,
            diagnostics={"pattern": pattern_name},
        )

    def execute(
        self,
        target_ref: Union[str, int],
        interaction: str = "invoke",
        value: Optional[str] = None,
        observation_id: Optional[str] = None,
        description: str = "",
        allow_foreground_fallback: bool = False,
        high_risk_override: bool = False,
        abort_event: Optional[threading.Event] = None,
    ) -> SkyExecutionResult:
        """Execute an action on a grounded target using Background UIA first, with controlled fallback."""
        if abort_event is not None and abort_event.is_set():
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=ExecutionMode.BLOCKED,
                verification_status=VerificationStatus.FAILED,
                message="Action prevented: SkyCore run is aborted.",
                denied=True,
                aborted=True,
            )

        # 1. Validate target strictly against current observation (prevents stale/hallucinated IDs)
        target, err = self.grounding.validate_target(target_ref, observation_id=observation_id)
        if target is None:
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=ExecutionMode.BLOCKED,
                verification_status=VerificationStatus.STALE_TARGET,
                message=err or f"Invalid or stale target '{target_ref}'.",
                stale_target=True,
            )

        # 2. Check if background UIA pattern is available
        pattern_name = _resolve_interaction_pattern(interaction, target.patterns)
        can_background_uia = target.uia_element is not None and pattern_name is not None
        already_authorized = False
        hr_confirmed_cached: Optional[bool] = None

        if can_background_uia:
            if not already_authorized:
                blocked, hr_confirmed = self._check_safety_and_permission(
                    target=target,
                    interaction=interaction,
                    value=value,
                    description=description,
                    high_risk_override=high_risk_override,
                    abort_event=abort_event,
                )
                if blocked is not None:
                    return blocked
                already_authorized = True
                hr_confirmed_cached = hr_confirmed
            else:
                hr_confirmed = hr_confirmed_cached
            res = self._run_uia_pattern_bounded(
                target=target,
                pattern_name=pattern_name,
                interaction=interaction,
                value=value,
                mode=ExecutionMode.BACKGROUND_UIA,
                high_risk_confirmed=hr_confirmed,
                abort_event=abort_event,
            )
            if (
                res.ok
                or res.aborted
                or res.diagnostics.get("hung_window")
                or res.diagnostics.get("timed_out")
                or not allow_foreground_fallback
                or res.stale_target
            ):
                return res

        # 3. Background UIA unavailable -> return controlled fallback requirement unless explicitly allowed
        rec_fallback = "foreground_uia" if target.uia_element is not None else "visual_coordinate"
        if not allow_foreground_fallback:
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=ExecutionMode.BLOCKED,
                verification_status=VerificationStatus.FAILED,
                message=(
                    f"Background UIA is unavailable for '{target.name}' "
                    f"(interaction='{interaction}', patterns={sorted(target.patterns)}). "
                    f"Explicit fallback required ({rec_fallback})."
                ),
                fallback_required=True,
                recommended_fallback=rec_fallback,
                cursor_moved=False,
                diagnostics={
                    "target_id": target.target_id,
                    "source": target.source.value,
                    "patterns": sorted(target.patterns),
                },
            )

        # 4. Controlled Foreground UIA attempt (when explicitly opted in and UIA element exists)
        if target.uia_element is not None and pattern_name is not None:
            if abort_event is not None and abort_event.is_set():
                return SkyExecutionResult(
                    ok=False,
                    verified=False,
                    mode=ExecutionMode.BLOCKED,
                    verification_status=VerificationStatus.FAILED,
                    message="Action prevented: SkyCore run aborted before foreground fallback.",
                    denied=True,
                    aborted=True,
                )
            if not already_authorized:
                blocked, hr_confirmed = self._check_safety_and_permission(
                    target=target,
                    interaction=interaction,
                    value=value,
                    description=description,
                    high_risk_override=high_risk_override,
                    abort_event=abort_event,
                )
                if blocked is not None:
                    return blocked
                already_authorized = True
                hr_confirmed_cached = hr_confirmed
            else:
                hr_confirmed = hr_confirmed_cached
            self._focus_window(target.hwnd)
            fg_res = self._run_uia_pattern_bounded(
                target=target,
                pattern_name=pattern_name,
                interaction=interaction,
                value=value,
                mode=ExecutionMode.FOREGROUND_UIA,
                high_risk_confirmed=hr_confirmed,
                abort_event=abort_event,
            )
            if fg_res.ok or fg_res.aborted or fg_res.diagnostics.get("hung_window") or fg_res.diagnostics.get("timed_out"):
                return fg_res

        # 5. Controlled Visual Coordinate Fallback routed strictly through SkySafetyGate + ApprovedActionBroker
        if abort_event is not None and abort_event.is_set():
            return SkyExecutionResult(
                ok=False,
                verified=False,
                mode=ExecutionMode.BLOCKED,
                verification_status=VerificationStatus.FAILED,
                message="Action prevented: SkyCore run aborted before visual fallback.",
                denied=True,
                aborted=True,
            )

        cx, cy = target.center
        # H6: Focus the target window before any visual fallback coordinate interaction
        if target.hwnd:
            self._focus_window(target.hwnd)

        if str(interaction or "").strip().lower() in ("set_value", "type", "fill"):
            # H6: Click the target input field at (cx, cy) through the safety gate so it has focus before typing
            focus_click = SkyAction(
                action="click_mouse",
                arguments={"x": cx, "y": cy, "button": "left", "clicks": 1},
                description=f"Focus '{target.name}' at ({cx}, {cy}) before typing",
                high_risk_override=high_risk_override,
                synthetic_target=(cx, cy),
            )
            click_res = self.safety_gate.validate_and_execute(focus_click, abort_event=abort_event)
            if not click_res.get("ok", False):
                return SkyExecutionResult(
                    ok=False,
                    verified=False,
                    mode=ExecutionMode.VISUAL_FALLBACK,
                    verification_status=VerificationStatus.FAILED,
                    message=str(click_res.get("message") or click_res.get("error") or "Visual focus click failed before typing."),
                    permission_denied=bool(click_res.get("permission_denied", False)),
                    denied=bool(click_res.get("denied", False)),
                    aborted=bool(click_res.get("aborted", False)),
                    cursor_moved=False,
                    high_risk_confirmed=click_res.get("high_risk_confirmed"),
                    diagnostics={
                        "target_id": target.target_id,
                        "fallback_action": "click_mouse",
                        "coordinates": [cx, cy],
                    },
                )
            fallback_action = SkyAction(
                action="type_text_into_ui",
                arguments={"text": str(value or ""), "press_enter": False},
                description=description or f"Type into '{target.name}'",
                high_risk_override=high_risk_override,
                synthetic_target=(cx, cy),
            )
        else:
            fallback_action = SkyAction(
                action="click_mouse",
                arguments={"x": cx, "y": cy, "button": "left", "clicks": 1},
                description=description or f"Click '{target.name}' at ({cx}, {cy})",
                high_risk_override=high_risk_override,
                synthetic_target=(cx, cy),
            )

        broker_res = self.safety_gate.validate_and_execute(fallback_action, abort_event=abort_event)
        ok_fb = bool(broker_res.get("ok", False))
        ver_fb = bool(broker_res.get("verified", False))
        return SkyExecutionResult(
            ok=ok_fb,
            verified=ver_fb,
            mode=ExecutionMode.VISUAL_FALLBACK,
            verification_status=(
                VerificationStatus.VERIFIED
                if (ok_fb and ver_fb)
                else (VerificationStatus.UNCERTAIN if ok_fb else VerificationStatus.FAILED)
            ),
            message=str(broker_res.get("message") or broker_res.get("error") or "Visual fallback executed."),
            permission_denied=bool(broker_res.get("permission_denied", False)),
            denied=bool(broker_res.get("denied", False)),
            aborted=bool(broker_res.get("aborted", False)),
            cursor_moved=ok_fb,
            high_risk_confirmed=broker_res.get("high_risk_confirmed"),
            diagnostics={
                "target_id": target.target_id,
                "fallback_action": fallback_action.action,
                "coordinates": [cx, cy],
            },
        )


__all__ = [
    "ExecutionMode",
    "VerificationStatus",
    "INTERACTION_TO_PATTERN",
    "SkyExecutionResult",
    "BackgroundUIAExecutor",
]
