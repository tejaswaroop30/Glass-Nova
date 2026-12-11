r"""Smart Clipboard AI helper for Glass Nova (Alt + Shift + C).

Reads user-copied text or screenshots strictly on explicit user trigger (never background polling),
redacts accidental API keys/tokens, and builds clean 1-click prompts for
Summarize, Fix Grammar, Explain, Draft Reply, or custom instructions.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import io
import re


MAX_CLIPBOARD_CHARS = 8000

CLIPBOARD_ACTIONS: dict[str, tuple[str, str]] = {
    "summarize": (
        "✨ Summarize",
        "Summarize the copied text clearly in 3 to 5 short, easy-to-read bullet points.",
    ),
    "fix_grammar": (
        "✍ Fix Grammar",
        "Fix grammar, spelling, and clarity while keeping the original meaning and tone. Return only the improved text.",
    ),
    "explain": (
        "💡 Explain",
        "Explain the copied text clearly in simple, beginner-friendly plain English.",
    ),
    "reply": (
        "💬 Draft Reply",
        "Draft a polite, clear, ready-to-send reply to the copied message.",
    ),
}

_SECRET_PATTERNS = (
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bsk-[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bghp_[0-9A-Za-z]{20,}\b"),
    re.compile(r"\bgithub_pat_[0-9A-Za-z_]{20,}\b"),
)


@dataclass(frozen=True)
class PreparedClipboard:
    ok: bool
    text: str = ""
    preview: str = ""
    char_count: int = 0
    redacted: bool = False
    truncated: bool = False
    error: str = ""


def redact_clipboard_secrets(text: str) -> tuple[str, bool]:
    """Scrub common API-key/token/password/PEM patterns so secrets are never sent accidentally."""
    out = str(text or "")
    changed = False
    for pat in _SECRET_PATTERNS:
        new_out, count = pat.subn("[REDACTED_SECRET]", out)
        if count:
            out = new_out
            changed = True
    try:
        from permissions import redact_sensitive_text
        broad = redact_sensitive_text(out)
        if broad != out:
            out = broad
            changed = True
    except Exception:
        pass
    return out, changed


def prepare_clipboard_text(raw_text: str) -> PreparedClipboard:
    """Validate, sanitize, and preview clipboard text for Smart Clipboard AI."""
    cleaned = str(raw_text or "").strip()
    if not cleaned:
        return PreparedClipboard(
            ok=False,
            error="Your clipboard is empty. Copy text (Ctrl + C) or a screenshot (Win + Shift + S) first, then press Alt + Shift + C.",
        )

    sanitized, redacted = redact_clipboard_secrets(cleaned)
    truncated = False
    if len(sanitized) > MAX_CLIPBOARD_CHARS:
        sanitized = sanitized[:MAX_CLIPBOARD_CHARS] + "\n...[truncated]..."
        truncated = True

    one_line = " ".join(sanitized.split())
    preview = (one_line[:74] + "…") if len(one_line) > 75 else one_line
    return PreparedClipboard(
        ok=True,
        text=sanitized,
        preview=preview,
        char_count=len(cleaned),
        redacted=redacted,
        truncated=truncated,
    )


def build_clipboard_prompt(
    action_key: str,
    clipboard_text: str,
    custom_instruction: str = "",
) -> tuple[str, str]:
    """Return (clean_chat_display_text, full_backend_prompt) for a clipboard action."""
    prep = prepare_clipboard_text(clipboard_text)
    body = prep.text if prep.ok else str(clipboard_text or "").strip()
    snippet = prep.preview if prep.ok else body[:75]

    custom = str(custom_instruction or "").strip()
    if custom:
        label = custom if len(custom) <= 48 else (custom[:47] + "…")
        display = f'[📋 {label}] "{snippet}"'
        backend = (
            f"{custom}\n\n"
            f"--- Copied text ---\n"
            f"{body}\n"
            f"--- End of copied text ---"
        )
        return display, backend

    title, instruction = CLIPBOARD_ACTIONS.get(
        action_key,
        ("✨ Analyze", "Help me understand and respond to the copied text concisely."),
    )
    display = f'[📋 {title}] "{snippet}"'
    backend = (
        f"{instruction}\n\n"
        f"--- Copied text ---\n"
        f"{body}\n"
        f"--- End of copied text ---"
    )
    return display, backend


def prepare_clipboard_qimage_jpeg_b64(qimage) -> tuple[str, int, int]:
    """Convert a non-null Qt QImage from the clipboard into a resized JPEG base64 string."""
    if qimage is None or qimage.isNull():
        return "", 0, 0
    w, h = int(qimage.width()), int(qimage.height())
    if w <= 0 or h <= 0 or (w * h) > 36_000_000:
        return "", 0, 0
    from PySide6.QtCore import QBuffer, QIODevice
    qbuf = QBuffer()
    qbuf.open(QIODevice.WriteOnly)
    qimage.save(qbuf, "PNG")
    png_bytes = bytes(qbuf.data())
    qbuf.close()
    if not png_bytes or len(png_bytes) > 12 * 1024 * 1024:
        return "", 0, 0
    try:
        from PIL import Image
        with Image.open(io.BytesIO(png_bytes)) as img:
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.thumbnail((1600, 1600))
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=85, optimize=True)
            return base64.b64encode(out.getvalue()).decode("ascii"), w, h
    except Exception:
        jbuf = QBuffer()
        jbuf.open(QIODevice.WriteOnly)
        ok_jpg = qimage.save(jbuf, "JPEG", 85)
        jpg_bytes = bytes(jbuf.data())
        jbuf.close()
        if not ok_jpg or not jpg_bytes:
            return "", 0, 0
        return base64.b64encode(jpg_bytes).decode("ascii"), w, h
