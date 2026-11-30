r"""nova_onboarding.py - First-run setup helper for Glass Nova.

Provides safe, secret-redacted helpers for:
- Detecting whether first-run onboarding should be shown
- Validating, optionally testing (via HTTPS header, never URL query), and saving GEMINI_API_KEY
  into %APPDATA%\PC_Complete_Assistant\.env without overwriting other entries
- Detecting local Ollama & microphone availability without raising exceptions
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

GEMINI_MODELS_CHECK_URL = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"
_PLACEHOLDER_KEYS = frozenset({
    "",
    "your_key_here",
    "your_api_key_here",
    "your_gemini_api_key_here",
    "paste_your_key_here",
    "changeme",
})


def get_user_data_dir() -> Path:
    """Return Glass Nova's persistent per-user data directory (%APPDATA%/PC_Complete_Assistant)."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "PC_Complete_Assistant"
    return Path.home() / "PC_Complete_Assistant"


def get_user_env_path(env_path: Optional[str | Path] = None) -> Path:
    """Return the target .env path for saving user API keys."""
    if env_path is not None:
        return Path(env_path)
    return get_user_data_dir() / ".env"


def _is_placeholder_key(val: str) -> bool:
    clean = (val or "").strip().strip('"').strip("'").lower()
    return not clean or clean in _PLACEHOLDER_KEYS or clean.startswith("your_")


def read_gemini_key_from_env_file(path: str | Path) -> str:
    """Read GEMINI_API_KEY from a .env file if present, else empty string."""
    p = Path(path)
    if not p.is_file():
        return ""
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            if k.strip() == "GEMINI_API_KEY":
                val = v.strip().strip('"').strip("'")
                return "" if _is_placeholder_key(val) else val
    except OSError:
        return ""
    return ""


def has_configured_gemini_key(env_path: Optional[str | Path] = None, local_dir: Optional[str | Path] = None) -> bool:
    """Return True if a non-placeholder GEMINI_API_KEY exists in env or .env files."""
    if not _is_placeholder_key(os.environ.get("GEMINI_API_KEY", "")):
        return True
    if read_gemini_key_from_env_file(get_user_env_path(env_path)):
        return True
    if local_dir is not None:
        if read_gemini_key_from_env_file(Path(local_dir) / ".env"):
            return True
    return False


def validate_gemini_api_key_format(api_key: str) -> tuple[bool, str]:
    """Validate basic GEMINI_API_KEY syntax without making any network call."""
    if not isinstance(api_key, str):
        return False, "Please enter a valid API key string."
    raw = api_key.strip()
    if _is_placeholder_key(raw):
        return False, "Please paste your real Gemini API key (or choose Offline Mode)."
    if any(c in raw for c in ("\r", "\n", "\t", " ")):
        return False, "API key must not contain spaces or line breaks."
    if len(raw) < 20:
        return False, "API key looks too short. Please copy the full key from Google AI Studio."
    return True, "API key format looks valid."


def save_gemini_api_key(api_key: str, env_path: Optional[str | Path] = None) -> tuple[bool, str]:
    """Atomically save GEMINI_API_KEY into %APPDATA%/PC_Complete_Assistant/.env, preserving other keys."""
    ok, msg = validate_gemini_api_key_format(api_key)
    if not ok:
        return False, msg

    clean_key = api_key.strip()
    target = get_user_env_path(env_path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        existing_lines: list[str] = []
        if target.is_file():
            existing_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()

        updated_lines: list[str] = []
        replaced = False
        for line in existing_lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k, _ = stripped.split("=", 1)
                if k.strip() == "GEMINI_API_KEY":
                    updated_lines.append(f"GEMINI_API_KEY={clean_key}")
                    replaced = True
                    continue
            updated_lines.append(line)

        if not replaced:
            updated_lines.append(f"GEMINI_API_KEY={clean_key}")

        tmp_path = target.with_suffix(".env.tmp")
        tmp_path.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")
        os.replace(tmp_path, target)
        os.environ["GEMINI_API_KEY"] = clean_key
        return True, f"Saved Gemini API key securely to {target}."
    except OSError as exc:
        return False, f"Could not save .env file: {exc}"


def test_gemini_api_key(
    api_key: str,
    timeout: float = 6.0,
    opener: Optional[Callable[..., Any]] = None,
) -> tuple[bool, str]:
    """Verify a Gemini API key against Google's models endpoint using x-goog-api-key header (never URL query)."""
    ok, msg = validate_gemini_api_key_format(api_key)
    if not ok:
        return False, msg

    clean_key = api_key.strip()
    req = Request(
        GEMINI_MODELS_CHECK_URL,
        headers={
            "x-goog-api-key": clean_key,
            "Accept": "application/json",
            "User-Agent": "GlassNova-Onboarding/1.0",
        },
        method="GET",
    )
    open_fn = opener or urlopen
    try:
        with open_fn(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if 200 <= int(status) < 300:
                return True, "Gemini API key verified successfully!"
            return False, f"Gemini API returned HTTP {status}."
    except HTTPError as exc:
        if exc.code in (400, 401, 403):
            return False, "API key was rejected by Google Gemini. Double-check the key in Google AI Studio."
        if exc.code == 429:
            return True, "API key is recognized (rate limit reached on test call)."
        return False, f"Gemini API returned HTTP {exc.code}."
    except (URLError, TimeoutError, OSError):
        return False, "Could not reach Google Gemini (offline or network unavailable). You can still save the key or use Offline Mode."
    except Exception:
        return False, "Could not verify the API key right now. You can still save it or continue in Offline Mode."


def detect_local_capabilities(local_dir: Optional[str | Path] = None) -> dict[str, Any]:
    """Quickly detect local Ollama server, microphone count, and existing Gemini key without raising."""
    ollama_ok = False
    try:
        req = Request("http://127.0.0.1:11434/api/tags", method="GET")
        with urlopen(req, timeout=0.6) as resp:
            ollama_ok = getattr(resp, "status", 200) == 200
    except Exception:
        ollama_ok = False

    mic_count = 0
    try:
        import sounddevice as sd
        devs = sd.query_devices()
        mic_count = sum(1 for d in devs if int(d.get("max_input_channels", 0)) > 0)
    except Exception:
        mic_count = 0

    return {
        "ollama_running": ollama_ok,
        "mic_count": mic_count,
        "has_gemini_key": has_configured_gemini_key(local_dir=local_dir),
    }


def should_show_onboarding(settings: Any) -> bool:
    """Return True only on true interactive first launch (never in offscreen tests or after completion)."""
    if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
        return False
    if os.environ.get("NOVA_SKIP_ONBOARDING", "").strip() == "1":
        return False
    completed = str(settings.value("onboarding_completed", "false")).strip().lower() == "true"
    return not completed
