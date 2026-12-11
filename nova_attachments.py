r"""Safe file & image attachment loader for Glass Nova Chat drag-and-drop.

Supports text/code files, PDFs, and images (.png/.jpg/.webp/.bmp/.gif) with
size caps, secret-file blocking (.env/.pem/.key), and Pillow JPEG normalization.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import io
from pathlib import Path
import re


MAX_TEXT_FILE_BYTES = 2 * 1024 * 1024     # 2 MB
MAX_IMAGE_FILE_BYTES = 12 * 1024 * 1024   # 12 MB
MAX_PDF_FILE_BYTES = 15 * 1024 * 1024     # 15 MB
MAX_EXTRACTED_CHARS = 12000

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"})
PDF_EXTENSIONS = frozenset({".pdf"})
TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".csv",
    ".html", ".htm", ".css", ".xml", ".yaml", ".yml", ".ini", ".cfg",
    ".toml", ".log", ".bat", ".ps1", ".sh", ".sql", ".java", ".c", ".cpp",
    ".h", ".hpp", ".cs", ".go", ".rs", ".rb", ".php",
})
BLOCKED_FILENAMES = frozenset({".env", ".env.local", ".env.production", "id_rsa", "id_ed25519"})
BLOCKED_EXTENSIONS = frozenset({".pem", ".key", ".pfx", ".p12", ".kdbx", ".exe", ".dll", ".msi"})
_SECRET_REDACT_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")


def _redact_attachment_text(text: str) -> str:
    redacted = _SECRET_REDACT_RE.sub("[REDACTED_API_KEY]", str(text or ""))
    try:
        from permissions import redact_sensitive_text
        redacted = redact_sensitive_text(redacted)
    except Exception:
        pass
    return redacted


@dataclass(frozen=True)
class PreparedAttachment:
    ok: bool
    kind: str = ""          # "image" | "text" | "pdf"
    filename: str = ""
    size_bytes: int = 0
    extracted_text: str = ""
    image_b64: str = ""
    mime_type: str = ""
    error: str = ""


def format_attachment_size(size_bytes: int) -> str:
    n = max(0, int(size_bytes or 0))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _extract_pdf_text(path: Path) -> str:
    # 1. Try pypdf if available
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        chunks = [(page.extract_text() or "").strip() for page in reader.pages[:30]]
        joined = "\n\n".join(c for c in chunks if c)
        if joined.strip():
            return joined
    except Exception:
        pass
    # 2. Try PyMuPDF (fitz) if available
    try:
        import fitz
        with fitz.open(str(path)) as doc:
            chunks = [doc[i].get_text("text").strip() for i in range(min(30, len(doc)))]
        joined = "\n\n".join(c for c in chunks if c)
        if joined.strip():
            return joined
    except Exception:
        pass
    # 3. Lightweight fallback for uncompressed PDF text tokens
    try:
        raw = path.read_bytes()[:2 * 1024 * 1024].decode("latin-1", errors="ignore")
        pieces = re.findall(r"\(([^()\\]{2,200})\)\s*Tj", raw)
        joined = " ".join(p.strip() for p in pieces if p.strip())
        if len(joined) >= 20:
            return joined
    except Exception:
        pass
    return ""


def _load_image_jpeg_b64(path: Path) -> tuple[str, str]:
    try:
        from PIL import Image
        with Image.open(path) as img:
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")
            img.thumbnail((1600, 1600))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=85, optimize=True)
            return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"
    except Exception:
        raw = path.read_bytes()
        valid_magic = (
            raw.startswith(b"\x89PNG\r\n\x1a\n")
            or raw.startswith(b"\xff\xd8\xff")
            or raw.startswith((b"GIF87a", b"GIF89a"))
            or raw.startswith(b"BM")
            or (raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")
        )
        if not valid_magic:
            raise ValueError("File is not a valid image.")
        ext = path.suffix.lower().lstrip(".")
        mime = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext or 'png'}"
        return base64.b64encode(raw).decode("ascii"), mime


def prepare_attachment(file_path: str | Path) -> PreparedAttachment:
    """Validate and prepare a dropped/selected local file for Glass Nova chat."""
    try:
        p = Path(file_path)
        if not p.is_file():
            return PreparedAttachment(ok=False, error="File not found.")
    except (OSError, ValueError):
        return PreparedAttachment(ok=False, error="Invalid or inaccessible file path.")

    name = p.name
    low_name = name.lower()
    ext = p.suffix.lower()

    if low_name in BLOCKED_FILENAMES or low_name.startswith(".env.") or ext in BLOCKED_EXTENSIONS:
        return PreparedAttachment(
            ok=False,
            filename=name,
            error=f"Blocked for safety: '{name}' looks like a secret/key or executable file.",
        )

    try:
        size = p.stat().st_size
    except OSError as exc:
        return PreparedAttachment(ok=False, filename=name, error=f"Could not inspect '{name}': {exc}")
    if size <= 0:
        return PreparedAttachment(ok=False, filename=name, error=f"'{name}' is empty.")

    if ext in IMAGE_EXTENSIONS:
        if size > MAX_IMAGE_FILE_BYTES:
            return PreparedAttachment(ok=False, filename=name, error=f"Image '{name}' is too large (max 12 MB).")
        try:
            b64, mime = _load_image_jpeg_b64(p)
        except Exception as exc:
            return PreparedAttachment(ok=False, filename=name, error=f"Could not read image '{name}': {exc}")
        return PreparedAttachment(
            ok=True,
            kind="image",
            filename=name,
            size_bytes=size,
            image_b64=b64,
            mime_type=mime,
        )

    if ext in PDF_EXTENSIONS:
        if size > MAX_PDF_FILE_BYTES:
            return PreparedAttachment(ok=False, filename=name, error=f"PDF '{name}' is too large (max 15 MB).")
        text = _extract_pdf_text(p)
        if not text:
            return PreparedAttachment(
                ok=False,
                filename=name,
                error=f"Could not extract readable text from '{name}' (it may be scanned or encrypted).",
            )
        text = _redact_attachment_text(text)
        if len(text) > MAX_EXTRACTED_CHARS:
            text = text[:MAX_EXTRACTED_CHARS] + "\n...[truncated]..."
        return PreparedAttachment(
            ok=True,
            kind="pdf",
            filename=name,
            size_bytes=size,
            extracted_text=text,
            mime_type="application/pdf",
        )

    if ext in TEXT_EXTENSIONS:
        if size > MAX_TEXT_FILE_BYTES:
            return PreparedAttachment(ok=False, filename=name, error=f"Text file '{name}' is too large (max 2 MB).")
        try:
            raw = p.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            return PreparedAttachment(ok=False, filename=name, error=f"Could not read '{name}': {exc}")
        text = _redact_attachment_text(raw).strip()
        if not text:
            return PreparedAttachment(ok=False, filename=name, error=f"'{name}' has no readable text.")
        if len(text) > MAX_EXTRACTED_CHARS:
            text = text[:MAX_EXTRACTED_CHARS] + "\n...[truncated]..."
        return PreparedAttachment(
            ok=True,
            kind="text",
            filename=name,
            size_bytes=size,
            extracted_text=text,
            mime_type="text/plain",
        )

    return PreparedAttachment(
        ok=False,
        filename=name,
        error=f"Unsupported file type '{ext or name}'. Supported: images (PNG/JPG/WEBP), PDFs, and text/code files.",
    )


def build_attachment_prompt(user_prompt: str, att: PreparedAttachment) -> tuple[str, str]:
    """Return (display_text_for_chat, backend_prompt_text) for a prepared attachment."""
    clean_prompt = str(user_prompt or "").strip()
    if att.kind == "image":
        if not clean_prompt:
            clean_prompt = "Describe and explain what is in this image."
        display = f"[🖼 {att.filename}] {clean_prompt}"
        return display, clean_prompt

    if not clean_prompt:
        clean_prompt = f"Summarize and explain the attached file ({att.filename})."
    display = f"[📎 {att.filename}] {clean_prompt}"
    backend_text = (
        f"{clean_prompt}\n\n"
        f"--- Attached file: {att.filename} ---\n"
        f"{att.extracted_text}\n"
        f"--- End of attached file ---"
    )
    return display, backend_text
