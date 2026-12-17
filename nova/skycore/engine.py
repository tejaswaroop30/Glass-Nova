"""nova.skycore.engine - Thread-safe bounded state machine for Nova SkyCore execution."""
from __future__ import annotations

import inspect
import re
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

_VISUAL_GOAL_RE = re.compile(
    r"\b(?:look\s+at|what(?:'s|\s+is)\s+on\s+(?:the\s+|my\s+)?screen|read\s+(?:the\s+)?(?:screen|question|page|text)|"
    r"view\s+(?:the\s+)?question|answer\s+(?:the\s+)?question|diagram|image|photo|picture|color|colour|screenshot|graph|chart)\b",
    re.IGNORECASE,
)


def _goal_requires_vision(goal: str) -> bool:
    """Return True if the user's goal explicitly requires visual screenshot inspection."""
    return bool(_VISUAL_GOAL_RE.search(str(goal or "")))

from .safety import (
    EmergencyStopMonitor,
    HumanTakeoverDetector,
    SkySafetyGate,
    release_held_inputs,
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


PlannerFn = Callable[..., Optional[SkyAction]]
ObserverFn = Callable[[int], Dict[str, Any]]
VerifierFn = Callable[[SkyAction, Dict[str, Any], Dict[str, Any]], bool]


def _invoke_planner(
    planner: PlannerFn,
    goal: str,
    step_idx: int,
    history: List[SkyStepRecord],
    steering: List[SkySteeringMessage],
    observation: Dict[str, Any],
) -> Optional[SkyAction]:
    """Invoke a planner callable, passing the grounded observation (SoM image + target mappings) when accepted.

    Supports both:
      - 4-arg planners: planner(goal, step_idx, history, steering)
      - 5-arg / kwarg planners: planner(goal, step_idx, history, steering, observation)
    """
    try:
        sig = inspect.signature(planner)
        params = list(sig.parameters.values())
        positional = [
            p for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        has_obs_kw = any(p.name == "observation" for p in params)
        if len(positional) >= 5 or has_varargs:
            return planner(goal, step_idx, history, steering, observation)
        if has_obs_kw or has_varkw:
            return planner(goal, step_idx, history, steering, observation=observation)
    except (TypeError, ValueError):
        pass
    return planner(goal, step_idx, history, steering)


class SkyCoreEngine:
    """Bounded, thread-safe autonomous task state machine with pause, resume, steering, takeover, and emergency stop."""

    def __init__(
        self,
        safety_gate: SkySafetyGate,
        on_state_change: Optional[Callable[[SkyRunSnapshot], None]] = None,
        config: Optional[SkyTaskConfig] = None,
        emergency_monitor_factory: Optional[Callable[[Callable[[str], None], SkyTaskConfig], EmergencyStopMonitor]] = None,
        takeover_detector_factory: Optional[Callable[[Callable[[str], None], SkyTaskConfig], HumanTakeoverDetector]] = None,
        release_inputs_fn: Optional[Callable[[], Any]] = None,
        clock: Callable[[], float] = time.monotonic,
        grounding_engine: Any = None,
        uia_executor: Any = None,
        on_overlay_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self._safety_gate = safety_gate
        self._on_state_change = on_state_change
        self._on_overlay_event = on_overlay_event
        self._default_config = (config or SkyTaskConfig()).normalized()
        self._estop_factory = emergency_monitor_factory
        self._takeover_factory = takeover_detector_factory
        self._release_inputs = release_inputs_fn or release_held_inputs
        self._clock = clock
        self._grounding_engine = grounding_engine
        self._uia_executor = uia_executor

        self._lock = threading.RLock()
        self._state: SkyState = SkyState.IDLE
        self._pre_pause_state: SkyState = SkyState.PLANNING
        self._run_id: str = ""
        self._goal: str = ""
        self._started_at: str = ""
        self._updated_at: str = utc_now_iso()
        self._current_step: int = 0
        self._max_steps: int = self._default_config.max_steps
        self._pause_reason: str = ""
        self._abort_reason: str = ""
        self._last_message: str = ""
        self._history: List[SkyStepRecord] = []
        self._steering_queue: List[SkySteeringMessage] = []

        self._abort_evt = threading.Event()
        self._resume_evt = threading.Event()
        self._resume_evt.set()
        self._run_thread: Optional[threading.Thread] = None
        self._estop_monitor: Optional[EmergencyStopMonitor] = None
        self._takeover_detector: Optional[HumanTakeoverDetector] = None

    # ---- State inspection & validated transitions --------------------------

    @property
    def state(self) -> SkyState:
        with self._lock:
            return self._state

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._state in ACTIVE_STATES

    @property
    def is_aborted(self) -> bool:
        return self._abort_evt.is_set()

    def snapshot(self) -> SkyRunSnapshot:
        with self._lock:
            return SkyRunSnapshot(
                run_id=self._run_id,
                goal=self._goal,
                state=self._state,
                current_step=self._current_step,
                max_steps=self._max_steps,
                started_at=self._started_at,
                updated_at=self._updated_at,
                pause_reason=self._pause_reason,
                abort_reason=self._abort_reason,
                last_message=self._last_message,
                pending_steering=[m.instruction for m in self._steering_queue],
                history=[h.to_dict() for h in self._history],
            )

    def transition(self, target: SkyState, message: str = "") -> SkyState:
        """Explicitly validate and apply a state transition, notifying listeners."""
        snap: Optional[SkyRunSnapshot] = None
        with self._lock:
            if target == self._state:
                if message:
                    self._last_message = message
                    self._updated_at = utc_now_iso()
                return self._state
            allowed = VALID_TRANSITIONS.get(self._state, frozenset())
            if target not in allowed:
                raise InvalidStateTransitionError(
                    f"Illegal SkyCore transition: {self._state.value} -> {target.value}"
                )
            self._state = target
            self._updated_at = utc_now_iso()
            if message:
                self._last_message = message
            snap = self.snapshot()
        self._emit_snapshot(snap)
        return target

    def _emit_snapshot(self, snap: Optional[SkyRunSnapshot]) -> None:
        if snap is not None and callable(self._on_state_change):
            try:
                self._on_state_change(snap)
            except Exception:
                pass

    def _emit_overlay(self, payload: Dict[str, Any]) -> None:
        if callable(self._on_overlay_event):
            try:
                self._on_overlay_event(dict(payload))
            except Exception:
                pass

    # ---- External control API (pause / resume / steer / abort / reset) -----

    def pause(self, reason: str = "Paused by user.") -> bool:
        """Pause an active run, preserving task state."""
        snap: Optional[SkyRunSnapshot] = None
        with self._lock:
            if self._state not in (SkyState.PLANNING, SkyState.OBSERVING, SkyState.ACTING, SkyState.VERIFYING):
                return False
            self._pre_pause_state = self._state
            self._pause_reason = str(reason or "Paused by user.")
            self._resume_evt.clear()
            self._state = SkyState.PAUSED
            self._updated_at = utc_now_iso()
            self._last_message = self._pause_reason
            if self._takeover_detector is not None:
                self._takeover_detector.set_suspended(True)
            snap = self.snapshot()
        self._emit_overlay({"kind": "clear", "state": "PAUSED"})
        self._emit_snapshot(snap)
        return True

    def resume(self, steering_instruction: Optional[str] = None) -> bool:
        """Resume a paused run, optionally queueing a new steering instruction."""
        snap: Optional[SkyRunSnapshot] = None
        with self._lock:
            if self._state != SkyState.PAUSED or self._abort_evt.is_set():
                return False
            if steering_instruction and str(steering_instruction).strip():
                self._steering_queue.append(SkySteeringMessage(instruction=str(steering_instruction).strip()))
            restore = self._pre_pause_state
            if restore not in VALID_TRANSITIONS[SkyState.PAUSED]:
                restore = SkyState.OBSERVING
            self._pause_reason = ""
            self._state = restore
            self._updated_at = utc_now_iso()
            self._last_message = "Resumed execution."
            if self._takeover_detector is not None:
                self._takeover_detector.set_suspended(False)
            self._resume_evt.set()
            snap = self.snapshot()
        self._emit_snapshot(snap)
        return True

    def steer(self, instruction: str) -> bool:
        """Inject a mid-execution steering directive into an active or paused run."""
        clean = str(instruction or "").strip()
        if not clean:
            return False
        snap: Optional[SkyRunSnapshot] = None
        with self._lock:
            if self._state not in ACTIVE_STATES or self._abort_evt.is_set():
                return False
            self._steering_queue.append(SkySteeringMessage(instruction=clean))
            self._updated_at = utc_now_iso()
            self._last_message = f"Steering queued: {clean[:120]}"
            snap = self.snapshot()
        self._emit_snapshot(snap)
        return True

    def abort(self, reason: str = "Aborted by user.") -> bool:
        """Immediately abort the active run, release held inputs, and prevent any further actions."""
        snap: Optional[SkyRunSnapshot] = None
        with self._lock:
            # L6: Do not poison _abort_evt when abort() is called on an already-terminal run
            if self._state in (SkyState.ABORTED, SkyState.COMPLETED):
                return False
            self._abort_evt.set()
            self._resume_evt.set()  # Unblock any paused wait immediately
            self._abort_reason = str(reason or "Aborted by user.")
            self._pause_reason = ""
            self._state = SkyState.ABORTED
            self._updated_at = utc_now_iso()
            self._last_message = self._abort_reason
            snap = self.snapshot()
        try:
            self._release_inputs()
        except Exception:
            pass
        self._stop_monitors()
        self._emit_overlay({"kind": "clear", "state": "ABORTED"})
        self._emit_snapshot(snap)
        return True

    def reset(self) -> bool:
        """Transition a terminal run (COMPLETED or ABORTED) back to IDLE."""
        snap: Optional[SkyRunSnapshot] = None
        with self._lock:
            if self._state == SkyState.IDLE:
                return True
            if self._state not in TERMINAL_STATES:
                return False
            self._abort_evt.clear()
            self._resume_evt.set()
            self._pause_reason = ""
            self._abort_reason = ""
            self._state = SkyState.IDLE
            self._updated_at = utc_now_iso()
            self._last_message = "Ready."
            snap = self.snapshot()
        # H7: Emit snapshot strictly outside self._lock to prevent AB-BA deadlocks
        if snap is not None:
            self._emit_snapshot(snap)
        return True

    # ---- Monitor lifecycle -------------------------------------------------

    def _start_monitors(self, cfg: SkyTaskConfig) -> None:
        if cfg.enable_emergency_stop:
            if self._estop_factory is not None:
                self._estop_monitor = self._estop_factory(self.abort, cfg)
            else:
                self._estop_monitor = EmergencyStopMonitor(
                    on_emergency_stop=self.abort,
                    interval_s=cfg.double_esc_interval_s,
                    release_inputs_fn=self._release_inputs,
                    clock=self._clock,
                )
            self._estop_monitor.start()

        if cfg.enable_takeover_detection:
            if self._takeover_factory is not None:
                self._takeover_detector = self._takeover_factory(self.pause, cfg)
            else:
                self._takeover_detector = HumanTakeoverDetector(
                    on_takeover=self.pause,
                    move_threshold_px=cfg.takeover_move_threshold_px,
                    clock=self._clock,
                )
            self._takeover_detector.start()

    def _stop_monitors(self) -> None:
        with self._lock:
            estop = self._estop_monitor
            takeover = self._takeover_detector
            self._estop_monitor = None
            self._takeover_detector = None
        if takeover is not None:
            try:
                takeover.stop()
            except Exception:
                pass
        if estop is not None:
            try:
                estop.stop()
            except Exception:
                pass

    def _transition_if_running(self, target: SkyState, message: str = "") -> bool:
        """Atomically wait out PAUSED and apply a state transition only while not paused or aborted.

        Prevents run_task() from overwriting SkyState.PAUSED (e.g. from HumanTakeoverDetector) or
        raising InvalidStateTransitionError on PAUSED -> COMPLETED.
        """
        while True:
            if not self._wait_if_paused():
                return False
            snap: Optional[SkyRunSnapshot] = None
            with self._lock:
                if self._abort_evt.is_set() or self._state == SkyState.ABORTED:
                    return False
                if self._state == SkyState.PAUSED:
                    # Pause arrived right before lock acquisition; loop back to _wait_if_paused()
                    continue
                if target != self._state:
                    allowed = VALID_TRANSITIONS.get(self._state, frozenset())
                    if target not in allowed:
                        raise InvalidStateTransitionError(
                            f"Illegal SkyCore transition: {self._state.value} -> {target.value}"
                        )
                    self._state = target
                self._updated_at = utc_now_iso()
                if message:
                    self._last_message = message
                snap = self.snapshot()
            self._emit_snapshot(snap)
            return True

    def _wait_if_paused(self) -> bool:
        """Block cleanly while PAUSED; returns False if aborted while waiting, True otherwise."""
        while True:
            if self._abort_evt.is_set():
                return False
            with self._lock:
                paused = self._state == SkyState.PAUSED
            if not paused:
                return not self._abort_evt.is_set()
            self._resume_evt.wait(timeout=0.05)

    def _drain_steering(self) -> List[SkySteeringMessage]:
        with self._lock:
            items = list(self._steering_queue)
            self._steering_queue.clear()
            return items

    # ---- Execution entrypoints ---------------------------------------------

    def run_task(
        self,
        goal: str,
        actions_or_planner: Union[Sequence[SkyAction], PlannerFn],
        observer: Optional[ObserverFn] = None,
        verifier: Optional[VerifierFn] = None,
        config: Optional[SkyTaskConfig] = None,
        _start_guard_evt: Optional[threading.Event] = None,
    ) -> SkyRunSnapshot:
        """Synchronously execute a bounded SkyCore task through the full state machine."""
        cfg = (config or self._default_config).normalized()
        clean_goal = str(goal or "").strip() or "SkyCore Task"

        start_snap: Optional[SkyRunSnapshot] = None
        with self._lock:
            # H12: Check async abort-guard INSIDE self._lock before clearing TERMINAL_STATES
            if _start_guard_evt is not None and _start_guard_evt.is_set():
                return self.snapshot()
            if self._state in TERMINAL_STATES:
                self._abort_evt.clear()
                self._resume_evt.set()
                self._pause_reason = ""
                self._abort_reason = ""
                self._state = SkyState.IDLE
            if self._state != SkyState.IDLE:
                raise InvalidStateTransitionError(
                    f"Cannot start a new SkyCore task while state is {self._state.value}."
                )
            self._run_id = uuid.uuid4().hex[:10]
            self._goal = clean_goal
            self._started_at = utc_now_iso()
            self._updated_at = self._started_at
            self._current_step = 0
            self._max_steps = cfg.max_steps
            self._pause_reason = ""
            self._abort_reason = ""
            self._last_message = f"Planning: {clean_goal}"
            self._history = []
            self._steering_queue = []
            self._abort_evt.clear()
            self._resume_evt.set()
            self._state = SkyState.PLANNING
            start_snap = self.snapshot()
        # H7: Emit initial PLANNING snapshot outside self._lock
        if start_snap is not None:
            self._emit_snapshot(start_snap)

        if callable(actions_or_planner):
            planner: PlannerFn = actions_or_planner
        else:
            queued = list(actions_or_planner)

            def _static_planner(_g: str, step_idx: int, _hist: List[SkyStepRecord], _steer: List[SkySteeringMessage]) -> Optional[SkyAction]:
                if step_idx - 1 < len(queued):
                    return queued[step_idx - 1]
                return None

            planner = _static_planner

        start_mono = self._clock()
        # H11: Bound static action sequences to len(queued) so failed static steps always hit the H5 abort check
        effective_max_steps = (
            min(cfg.max_steps, len(queued))
            if (not callable(actions_or_planner) and len(queued) > 0)
            else cfg.max_steps
        )
        try:
            # M9: Start monitors inside try/finally so partial monitor startup never leaks threads
            self._start_monitors(cfg)
            for step_idx in range(1, effective_max_steps + 1):
                if not self._wait_if_paused():
                    return self.snapshot()

                if (self._clock() - start_mono) > cfg.max_duration_s:
                    self.abort(f"Exceeded max duration ({cfg.max_duration_s:.0f}s).")
                    return self.snapshot()

                # 1. OBSERVING
                if not self._transition_if_running(SkyState.OBSERVING, message=f"Observing before step {step_idx}/{cfg.max_steps}."):
                    return self.snapshot()
                obs: Dict[str, Any] = {}
                with self._lock:
                    prev_failed_now = bool(
                        self._history and (not self._history[-1].ok or not self._history[-1].verified)
                    )
                    has_steering_now = bool(self._steering_queue)
                # Upgrade #4: Skip redundant screenshot/UIA observation when planner already has a validated
                # direct follow-up step queued from a multi-step batch (flushed on failure or steering).
                skip_obs_for_batch = (
                    observer is None
                    and bool(getattr(planner, "has_pending_batch", False))
                    and not prev_failed_now
                    and not has_steering_now
                )
                if observer is not None:
                    obs = observer(step_idx) or {}
                elif self._grounding_engine is not None and not skip_obs_for_batch:
                    # C3 + H9: Enforce centralized screen_view permission while suspending takeover detection
                    with self._lock:
                        obs_takeover = self._takeover_detector
                    if obs_takeover is not None:
                        obs_takeover.set_suspended(True)
                    try:
                        allowed_sv = self._safety_gate.permissions.request_permission(
                            "screen_view",
                            f"SkyCore screen observation for '{clean_goal}'",
                        )
                    finally:
                        if obs_takeover is not None and self.state != SkyState.PAUSED:
                            obs_takeover.set_suspended(False)
                    if not allowed_sv:
                        self.abort("Permission 'screen_view' was denied for SkyCore observation.")
                        return self.snapshot()
                    if self._abort_evt.is_set():
                        return self.snapshot()
                    with self._lock:
                        prev_failed = bool(
                            self._history and (not self._history[-1].ok or not self._history[-1].verified)
                        )
                    need_vision = _goal_requires_vision(clean_goal) or prev_failed
                    try:
                        g_obs = self._grounding_engine.observe(
                            abort_event=self._abort_evt,
                            prefer_uia_only=(False if need_vision else None),
                        )
                    except TypeError:
                        try:
                            g_obs = self._grounding_engine.observe(abort_event=self._abort_evt)
                        except TypeError:
                            g_obs = self._grounding_engine.observe()
                    payload = g_obs.to_planner_payload() if hasattr(g_obs, "to_planner_payload") else {}
                    obs = {
                        "observation": g_obs,
                        "observation_id": g_obs.observation_id,
                        "annotated_image_bytes": getattr(g_obs, "annotated_image_bytes", b""),
                        "marker_map": payload.get("marker_map", {}),
                        "targets": payload.get("targets", []),
                        "prompt_summary": payload.get("prompt_summary", ""),
                        "planner_payload": payload,
                    }
                    self._emit_overlay({
                        "kind": "observation",
                        "observation_id": g_obs.observation_id,
                        "targets": payload.get("targets", []),
                        "screen_meta": payload.get("screen_meta", {}),
                    })
                if not self._wait_if_paused():
                    return self.snapshot()

                # 2. PLANNING (receives mid-flight steering + Set-of-Mark observation, target mappings & abort_event)
                if not self._transition_if_running(SkyState.PLANNING, message=f"Planning step {step_idx}/{cfg.max_steps}."):
                    return self.snapshot()
                steering = self._drain_steering()
                with self._lock:
                    hist_copy = list(self._history)
                obs["abort_event"] = self._abort_evt
                proposed = _invoke_planner(planner, clean_goal, step_idx, hist_copy, steering, obs)
                if not self._wait_if_paused():
                    return self.snapshot()

                if proposed is None:
                    plan_err = getattr(planner, "last_validation_error", None)
                    if plan_err:
                        self.abort(f"Planning rejected/failed: {plan_err}")
                    else:
                        if self._transition_if_running(SkyState.COMPLETED, message="Task completed."):
                            self._emit_overlay({"kind": "clear", "state": "COMPLETED"})
                    return self.snapshot()

                # 3. ACTING (fail-closed safety gate + ApprovedActionBroker)
                with self._lock:
                    self._current_step = step_idx
                if not self._transition_if_running(SkyState.ACTING, message=f"Step {step_idx}: {proposed.description or proposed.action}"):
                    return self.snapshot()

                if proposed.target_id is not None or proposed.marker_id is not None:
                    self._emit_overlay({
                        "kind": "active_target",
                        "target_id": proposed.target_id,
                        "marker_id": proposed.marker_id,
                        "interaction": proposed.interaction or proposed.action,
                        "status": f"Acting: {proposed.description or proposed.action}",
                    })

                use_grounded_uia = (
                    self._uia_executor is not None
                    and (proposed.target_id is not None or proposed.marker_id is not None)
                )
                # H9: Capture local reference under lock (prevents AttributeError if _stop_monitors races)
                # and suspend takeover detection around any action that may raise a permission/confirm modal.
                with self._lock:
                    act_takeover = self._takeover_detector
                suspended_for_act = False
                if act_takeover is not None:
                    if (not use_grounded_uia) or proposed.allow_foreground_fallback:
                        act_takeover.begin_synthetic_execution(target_pos=proposed.synthetic_target)
                    if use_grounded_uia or self._safety_gate.classify_high_risk(proposed) is not None:
                        act_takeover.set_suspended(True)
                        suspended_for_act = True

                t0 = self._clock()
                try:
                    if use_grounded_uia:
                        t_ref = proposed.target_id if proposed.target_id is not None else proposed.marker_id
                        val = (proposed.arguments or {}).get("value", (proposed.arguments or {}).get("text"))
                        exec_res = self._uia_executor.execute(
                            target_ref=t_ref,
                            interaction=proposed.interaction or proposed.action,
                            value=val,
                            observation_id=proposed.observation_id or obs.get("observation_id"),
                            description=proposed.description or proposed.action,
                            allow_foreground_fallback=proposed.allow_foreground_fallback,
                            high_risk_override=proposed.high_risk_override,
                            abort_event=self._abort_evt,
                        )
                        res = exec_res.to_dict()
                    else:
                        res = self._safety_gate.validate_and_execute(proposed, abort_event=self._abort_evt)
                finally:
                    if act_takeover is not None:
                        if (not use_grounded_uia) or proposed.allow_foreground_fallback:
                            act_takeover.end_synthetic_execution(settle_s=0.25)
                        if suspended_for_act and self.state != SkyState.PAUSED:
                            act_takeover.set_suspended(False)
                elapsed_ms = (self._clock() - t0) * 1000.0

                if self._abort_evt.is_set():
                    return self.snapshot()

                # 4. VERIFYING
                if not self._transition_if_running(SkyState.VERIFYING, message=f"Verifying step {step_idx}/{cfg.max_steps}."):
                    return self.snapshot()
                ok = bool(res.get("ok", False))
                verified = bool(res.get("verified", False))
                if verifier is not None and ok:
                    verified = bool(verifier(proposed, res, obs))

                rec = SkyStepRecord(
                    step_index=step_idx,
                    state=SkyState.VERIFYING,
                    action=proposed.action,
                    description=proposed.description or proposed.action,
                    ok=ok,
                    verified=verified,
                    message=str(res.get("message") or res.get("error") or ""),
                    duration_ms=elapsed_ms,
                    permission_denied=bool(res.get("permission_denied", False)),
                    high_risk_confirmed=res.get("high_risk_confirmed"),
                    execution_mode=str(res.get("mode") or ""),
                    verification_status=str(res.get("verification_status") or ("verified" if verified else ("uncertain" if ok else "failed"))),
                )
                with self._lock:
                    self._history.append(rec)
                    self._updated_at = utc_now_iso()
                    self._last_message = rec.message or f"Step {step_idx} finished."

                # L1: Emit live verification status to the annotation overlay
                if proposed.target_id is not None or proposed.marker_id is not None:
                    self._emit_overlay({
                        "kind": "verification",
                        "target_id": proposed.target_id,
                        "marker_id": proposed.marker_id,
                        "ok": ok,
                        "verified": verified,
                        "status": rec.verification_status,
                    })

                if rec.permission_denied or res.get("denied"):
                    self.abort(rec.message or f"Action '{proposed.action}' was denied.")
                    return self.snapshot()

                if not self._wait_if_paused():
                    return self.snapshot()

            # M10: Bounded halt without issuing an extra unabortable LLM call with empty obs={}
            if not self._abort_evt.is_set():
                with self._lock:
                    hist_copy = list(self._history)
                if not callable(actions_or_planner) and len(actions_or_planner) <= cfg.max_steps:
                    # H5: Do not mark failed 1-step/static actions as COMPLETED
                    if hist_copy and not hist_copy[-1].ok:
                        self.abort(hist_copy[-1].message or f"Step {hist_copy[-1].step_index} failed.")
                    else:
                        done_msg = (
                            hist_copy[-1].message
                            if hist_copy and hist_copy[-1].message
                            else f"Completed {len(hist_copy)} step(s)."
                        )
                        if self._transition_if_running(SkyState.COMPLETED, message=done_msg):
                            self._emit_overlay({"kind": "clear", "state": "COMPLETED"})
                else:
                    self.abort(f"Stopped at maximum step limit ({cfg.max_steps} steps).")
            return self.snapshot()
        except Exception as exc:
            if not self._abort_evt.is_set():
                self.abort(f"SkyCore error: {type(exc).__name__}: {exc}")
            return self.snapshot()
        finally:
            self._stop_monitors()

    def start_task_async(
        self,
        goal: str,
        actions_or_planner: Union[Sequence[SkyAction], PlannerFn],
        observer: Optional[ObserverFn] = None,
        verifier: Optional[VerifierFn] = None,
        config: Optional[SkyTaskConfig] = None,
    ) -> threading.Thread:
        """Start `run_task()` on a background daemon thread so callers/UI never block."""
        with self._lock:
            # M11: Prevent concurrent start_task_async() from overwriting an active runner thread
            if self._state in ACTIVE_STATES or (self._run_thread is not None and self._run_thread.is_alive()):
                raise InvalidStateTransitionError(
                    f"Cannot start a new SkyCore task asynchronously while state is {self._state.value}."
                )
            # M2: Clear previous abort flag and capture an abort-guard event BEFORE spawning the thread
            # so an abort() arriving before run_task() acquires self._lock is never wiped out.
            if self._state in TERMINAL_STATES:
                self._state = SkyState.IDLE
            self._abort_evt.clear()
            self._resume_evt.set()
            start_guard_evt = self._abort_evt

            def _guarded_run() -> None:
                if start_guard_evt.is_set():
                    return
                self.run_task(
                    goal,
                    actions_or_planner,
                    observer=observer,
                    verifier=verifier,
                    config=config,
                    _start_guard_evt=start_guard_evt,
                )

            t = threading.Thread(
                target=_guarded_run,
                name="nova-skycore-runner",
                daemon=True,
            )
            self._run_thread = t
        t.start()
        return t


__all__ = [
    "SkyCoreEngine",
    "PlannerFn",
    "ObserverFn",
    "VerifierFn",
]
