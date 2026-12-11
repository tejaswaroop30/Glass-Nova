"""nova.audio.sensitivity - Microphone sensitivity control and noise-gate threshold.

Provides conversion between 0..100% sensitivity percentages and 16-bit PCM RMS
noise-gate thresholds, plus the AUTO NEAREST adaptive calibration mode.
"""
import os
from typing import Dict, Any


# Global noise-gate threshold (16-bit PCM RMS)
# Initialized from env or default sensitivity (68%)
MIC_NOISE_GATE_RMS = float(os.getenv("NOVA_MIC_NOISE_GATE_RMS", "121.1"))


# Shared microphone stream state (accessed by audio pipeline, permission voice, etc.)
MicStreamState = {
    "active": False,
    "speaking": False,
    "mute_until": 0.0,
    "voice_hangover_until": 0.0,
    "silent_frames_sent": 0,
    "sensitivity": 68,
    "auto_nearest": False,
    "ambient_rms": 42.0,
    "last_level_emit_ts": 0.0,
    "playback_rms": 0.0,
    "barge_in_hits": 0,
    "barge_in_triggered": False,
    "text_mode_locked": False,
}


def _sensitivity_to_gate_rms(sensitivity_pct: int) -> float:
    """Convert a 0..100% mic sensitivity percentage to a 16-bit PCM RMS noise-gate threshold.

    Higher sensitivity % -> lower RMS gate threshold
    (68% -> ~121 RMS, 100% -> 25 RMS, 0% -> 620 RMS).
    """
    s = max(0, min(100, int(round(float(sensitivity_pct)))))
    norm = (100.0 - s) / 100.0
    return round(25.0 + (norm ** 1.6) * 595.0, 1)


def _gate_rms_to_sensitivity(gate_rms: float) -> int:
    """Convert a 16-bit PCM RMS noise-gate threshold back to a 0..100% mic sensitivity percentage."""
    clamped = max(25.0, min(620.0, float(gate_rms)))
    norm = ((clamped - 25.0) / 595.0) ** (1.0 / 1.6)
    return max(0, min(100, int(round(100.0 * (1.0 - norm)))))


def get_mic_sensitivity() -> Dict[str, Any]:
    """Return current microphone sensitivity state."""
    global MIC_NOISE_GATE_RMS
    cur_sens = int(MicStreamState.get("sensitivity", 68))
    cur_auto = bool(MicStreamState.get("auto_nearest", False))
    return {
        "sensitivity": cur_sens,
        "auto_nearest": cur_auto,
        "gate_rms": round(MIC_NOISE_GATE_RMS, 1),
    }


def set_mic_sensitivity(sensitivity: int = None, auto_nearest: bool = None, calibrate_now: bool = False) -> Dict[str, Any]:
    """Update microphone sensitivity (0..100%) and/or AUTO NEAREST voice isolation mode.

    Args:
        sensitivity: 0..100 percentage (None = no change)
        auto_nearest: Enable/disable AUTO NEAREST mode (None = no change)
        calibrate_now: Force immediate ambient calibration

    Returns:
        Dict with updated sensitivity, auto_nearest, gate_rms, and message.
    """
    global MIC_NOISE_GATE_RMS

    if auto_nearest is not None:
        MicStreamState["auto_nearest"] = bool(auto_nearest)
    if sensitivity is not None:
        s = max(0, min(100, int(round(float(sensitivity)))))
        MicStreamState["sensitivity"] = s
        if auto_nearest is None:
            MicStreamState["auto_nearest"] = False
        MIC_NOISE_GATE_RMS = _sensitivity_to_gate_rms(s)
    if MicStreamState.get("auto_nearest") or calibrate_now:
        ambient = float(MicStreamState.get("ambient_rms", 42.0) or 42.0)
        target_gate = max(85.0, min(480.0, ambient * 2.2 + 75.0))
        MIC_NOISE_GATE_RMS = round(target_gate, 1)
        MicStreamState["sensitivity"] = _gate_rms_to_sensitivity(MIC_NOISE_GATE_RMS)

    # Keep nova_audio facade in sync so pc_assistant reads the live noise gate immediately
    try:
        import sys as _sys
        _na = _sys.modules.get("nova_audio")
        if _na is not None:
            _na.MIC_NOISE_GATE_RMS = MIC_NOISE_GATE_RMS
    except Exception:
        pass

    cur_sens = int(MicStreamState.get("sensitivity", 68))
    cur_auto = bool(MicStreamState.get("auto_nearest", False))
    mode_str = " (AUTO NEAREST enabled)" if cur_auto else ""
    return {
        "ok": True,
        "verified": True,
        "sensitivity": cur_sens,
        "auto_nearest": cur_auto,
        "gate_rms": round(MIC_NOISE_GATE_RMS, 1),
        "message": f"Microphone sensitivity set to {cur_sens}%{mode_str}.",
    }


def mic_sensitivity_control(action: str = "set", value: int = None, amount: int = None) -> Dict[str, Any]:
    """Control Nova's Microphone Sensitivity & AUTO NEAREST noise-gate filter by voice or UI.

    Actions: 'set', 'increase', 'decrease', 'auto_nearest' ('auto', 'nearest'),
             'manual', 'get', 'status', 'current', 'read', 'toggle_auto', 'toggle_nearest'.
    """
    act = (action or "set").strip().lower().replace("-", "_").replace(" ", "_")
    cur = int(MicStreamState.get("sensitivity", 68))

    if act in ("get", "status", "current", "read"):
        auto = bool(MicStreamState.get("auto_nearest", False))
        mode = "AUTO NEAREST" if auto else "Manual"
        return {
            "ok": True,
            "verified": True,
            "sensitivity": cur,
            "auto_nearest": auto,
            "gate_rms": round(MIC_NOISE_GATE_RMS, 1),
            "message": f"Microphone sensitivity is {cur}% ({mode} mode).",
        }
    if act in ("auto_nearest", "auto", "nearest", "enable_auto", "calibrate"):
        return set_mic_sensitivity(auto_nearest=True, calibrate_now=True)
    if act in ("manual", "disable_auto", "auto_off"):
        return set_mic_sensitivity(sensitivity=cur, auto_nearest=False)
    if act in ("toggle_auto", "toggle_nearest"):
        new_auto = not bool(MicStreamState.get("auto_nearest", False))
        return set_mic_sensitivity(auto_nearest=new_auto, calibrate_now=new_auto)
    if act in ("up", "increase", "higher", "more"):
        delta = int(amount if amount is not None else (value if value is not None else 10))
        return set_mic_sensitivity(sensitivity=min(100, cur + max(1, delta)), auto_nearest=False)
    if act in ("down", "decrease", "lower", "less"):
        delta = int(amount if amount is not None else (value if value is not None else 10))
        return set_mic_sensitivity(sensitivity=max(0, cur - max(1, delta)), auto_nearest=False)
    target = value if value is not None else (amount if amount is not None else 68)
    return set_mic_sensitivity(sensitivity=int(target), auto_nearest=False)