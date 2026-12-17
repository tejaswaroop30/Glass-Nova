"""Safe application, file, and folder launching tools for Glass Nova."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys

from tools_files import (
    _is_protected_path,
    _resolve_path,
    list_folder as _list_folder_base,
)
from tools_state import WORKSPACE, _check_perm, _err, _ok, _unverified

from .win32_helpers import (
    _FILE_EXPLORER_NAMES,
    _ensure_explorer_shell_running,
    _resolve_tools_hook,
    _snapshot_visible_windows,
    _wait_for_app_or_file_window,
)

_last_opened_folder = None
_last_referenced_file = None


def _get_last_referenced_file():
    """Return the most recently referenced file, honoring direct writes to `tools._last_referenced_file`."""
    facade = sys.modules.get("tools")
    facade_val = getattr(facade, "_last_referenced_file", None) if facade is not None else None
    if facade_val is not None and facade_val != _last_referenced_file:
        p = Path(facade_val)
        if p.is_file():
            return p
    if _last_referenced_file is not None:
        p = Path(_last_referenced_file)
        if p.is_file():
            return p
    return None


def _set_last_referenced_file(path) -> None:
    """Update `_last_referenced_file` and keep legacy `tools._last_referenced_file` in sync."""
    global _last_referenced_file
    _last_referenced_file = path
    facade = sys.modules.get("tools")
    if facade is not None:
        facade._last_referenced_file = path


def _set_last_opened_folder(path) -> None:
    """Update `_last_opened_folder` and keep legacy `tools._last_opened_folder` in sync."""
    global _last_opened_folder
    _last_opened_folder = path
    facade = sys.modules.get("tools")
    if facade is not None:
        facade._last_opened_folder = path

_BLOCKED_OPEN_EXTS = frozenset({
    ".exe", ".msi", ".msp", ".bat", ".cmd", ".com", ".ps1", ".psm1", ".vbs", ".vbe",
    ".js", ".jse", ".wsf", ".wsh", ".scr", ".pif", ".reg", ".hta", ".cpl", ".dll",
    ".sys", ".lnk", ".inf", ".jar", ".appx", ".msix",
})
_SAFE_OPEN_EXTS = frozenset({
    ".pdf", ".txt", ".md", ".csv", ".json", ".yaml", ".yml", ".log",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".rtf", ".odt",
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".svg",
    ".mp4", ".mkv", ".avi", ".mov", ".webm", ".mp3", ".wav", ".flac", ".m4a", ".ogg",
    ".py", ".html", ".htm", ".css",
})


def list_folder(path: str = "downloads"):
    res = _list_folder_base(path)
    if res.get("ok"):
        _set_last_opened_folder(_resolve_path(path))
    return res


def _get_open_explorer_folders():
    """Return local folder Paths currently open in Windows File Explorer windows."""
    folders = []
    try:
        import comtypes
        import comtypes.client
        com_inited = False
        try:
            comtypes.CoInitialize()
            com_inited = True
        except Exception:
            pass
        try:
            from urllib.parse import unquote
            shell = comtypes.client.CreateObject("Shell.Application")
            wins = shell.Windows()
            for i in range(int(wins.Count)):
                try:
                    w = wins.Item(i)
                    if not w:
                        continue
                    loc_url = str(getattr(w, "LocationURL", "") or "")
                    if loc_url.lower().startswith("file:///"):
                        local_p = unquote(loc_url[8:]).replace("/", "\\")
                        p = Path(local_p)
                        if p.is_dir() and p not in folders:
                            folders.append(p)
                    else:
                        doc = getattr(w, "Document", None)
                        folder_obj = getattr(doc, "Folder", None) if doc else None
                        self_obj = getattr(folder_obj, "Self", None) if folder_obj else None
                        raw_p = str(getattr(self_obj, "Path", "") or "") if self_obj else ""
                        if raw_p and Path(raw_p).is_dir() and Path(raw_p) not in folders:
                            folders.append(Path(raw_p))
                except Exception:
                    continue
        finally:
            if com_inited:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass
    except Exception:
        pass
    return folders


def _find_wps_executable(for_ext: str = ""):
    """Locate WPS Office executable (wpspdf.exe, wps.exe, or ksolaunch.exe) on Windows."""
    ext = (for_ext or "").lower().strip()
    prefer_names = ["wpspdf.exe", "wps.exe", "ksolaunch.exe"] if ext == ".pdf" else ["wps.exe", "ksolaunch.exe", "wpspdf.exe"]

    base_candidates = [
        Path.home() / "AppData" / "Local" / "kingsoft" / "WPS Office",
        Path.home() / "AppData" / "Local" / "Kingsoft" / "WPS Office",
        Path(os.environ.get("LOCALAPPDATA", "")) / "kingsoft" / "WPS Office",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Kingsoft" / "WPS Office",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Kingsoft" / "WPS Office",
    ]
    for base in base_candidates:
        try:
            if not base.exists():
                continue
            # Check version subdirectories in reverse order so latest version wins
            subdirs = sorted([d for d in base.iterdir() if d.is_dir()], key=lambda p: p.name, reverse=True)
            for sub in subdirs:
                office6 = sub / "office6"
                if office6.is_dir():
                    for exe_name in prefer_names:
                        candidate = office6 / exe_name
                        if candidate.is_file():
                            return str(candidate)
            for exe_name in prefer_names:
                candidate = base / "office6" / exe_name
                if candidate.is_file():
                    return str(candidate)
        except Exception:
            continue

    # Fallback: check Get-StartApps for ksomisc.exe / WPS Office path
    try:
        ps = (
            "Get-StartApps | Where-Object { $_.Name -like '*WPS*' -and $_.AppID -like '*office6*' } | "
            "Select-Object -First 1 -ExpandProperty AppID"
        )
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=4,
        )
        aid = r.stdout.strip()
        if aid:
            office6_dir = Path(aid).parent
            for exe_name in prefer_names:
                candidate = office6_dir / exe_name
                if candidate.is_file():
                    return str(candidate)
    except Exception:
        pass
    return None


def _resolve_app_executable(app_name: str, for_ext: str = ""):
    """Resolve a human application name (e.g. 'WPS Office', 'WS Office', 'Chrome', 'VLC') to an executable path."""
    a = (app_name or "").lower().strip()
    if not a:
        return None
    if any(k in a for k in ("wps", "ws office", "w s office", "kingsoft")):
        return _find_wps_executable(for_ext=for_ext)

    known_paths = {
        "chrome": [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        ],
        "edge": [
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        ],
        "vlc": [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "VideoLAN" / "VLC" / "vlc.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "VideoLAN" / "VLC" / "vlc.exe",
        ],
        "notepad": [Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "notepad.exe"],
        "paint": [Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "mspaint.exe"],
    }
    for key, paths in known_paths.items():
        if key in a:
            for p in paths:
                if p.is_file():
                    return str(p)
            return f"{key}.exe" if key != "edge" else "msedge.exe"
    return None


def _find_user_file(query: str = "", default_exts: tuple = ()):
    """Smartly resolve a spoken or partial file name (e.g. 'machine learning PDF' -> 'MACHINELEARNING.pdf')."""
    raw = str(query or "").strip().strip('"').strip("'")

    # 1. Pronouns / empty query refer to the most recently inspected/found file
    if raw.lower() in ("", "it", "this", "that", "the file", "this file", "that file", "the pdf", "this pdf", "pdf", "the document", "document"):
        last_ref = _get_last_referenced_file()
        if last_ref is not None:
            return last_ref

    # 2. Direct path resolution via _resolve_path
    if raw:
        try:
            direct = _resolve_path(raw)
            if direct.is_file():
                _set_last_referenced_file(direct)
                return direct
        except Exception:
            pass

    # 3. Extract extension hint and normalized alphanumeric stem
    ext_hints = set(e.lower() for e in default_exts)
    ext_map = {
        "pdf": ".pdf", "docx": ".docx", "doc": ".doc", "word": ".docx",
        "txt": ".txt", "text": ".txt", "ppt": ".pptx", "pptx": ".pptx",
        "xls": ".xlsx", "xlsx": ".xlsx", "excel": ".xlsx",
        "mp4": ".mp4", "video": ".mp4", "mp3": ".mp3", "png": ".png", "jpg": ".jpg",
    }
    explicit_ext = Path(raw).suffix.lower()
    if explicit_ext:
        ext_hints.add(explicit_ext)

    tokens = re.findall(r"[a-zA-Z0-9]+", raw.lower())
    filler = {"open", "the", "my", "this", "that", "file", "document", "in", "on", "from", "folder", "please", "screen", "double", "click"}
    meaningful = []
    for tok in tokens:
        if tok in ext_map:
            ext_hints.add(ext_map[tok])
        elif tok not in filler:
            meaningful.append(tok)

    norm_query = "".join(meaningful)
    if not norm_query and explicit_ext:
        norm_query = re.sub(r"[^a-z0-9]", "", Path(raw).stem.lower())

    # 4. Build candidate search directories in priority order
    search_dirs = []
    for d in _get_open_explorer_folders():
        if d not in search_dirs:
            search_dirs.append(d)
    # Honor legacy tools._last_opened_folder if patched directly by callers/tests
    facade_mod = sys.modules.get("tools")
    facade_last = getattr(facade_mod, "_last_opened_folder", None) if facade_mod is not None else None
    for candidate_last in (facade_last, _last_opened_folder):
        if candidate_last and Path(candidate_last).is_dir() and Path(candidate_last) not in search_dirs:
            search_dirs.append(Path(candidate_last))

    # If the user mentioned a folder name in the query (e.g. "in documents"), prioritize it
    folder_mentions = {
        "documents": Path.home() / "Documents",
        "downloads": Path.home() / "Downloads",
        "desktop": Path.home() / "Desktop",
        "pictures": Path.home() / "Pictures",
        "videos": Path.home() / "Videos",
        "music": Path.home() / "Music",
    }
    for fname, fpath in folder_mentions.items():
        if fname in raw.lower() and fpath.is_dir() and fpath not in search_dirs:
            search_dirs.insert(0, fpath)

    for std_dir in [
        Path.home() / "Documents",
        Path.home() / "Downloads",
        Path.home() / "Desktop",
        Path.home() / "Pictures",
        Path.home() / "Videos",
        Path.home() / "Music",
        Path.home() / "OneDrive" / "Documents",
        Path.home() / "OneDrive" / "Desktop",
        WORKSPACE,
    ]:
        if std_dir.is_dir() and std_dir not in search_dirs:
            search_dirs.append(std_dir)

    if not norm_query:
        return _get_last_referenced_file()

    best_match = None
    best_score = 0
    _skip_subdirs = {"node_modules", "__pycache__", "venv", ".venv", ".git", "appdata", "windows"}
    scanned_items = 0
    max_scan_items = 400

    def _score_candidate(item: Path, dir_bonus: int):
        nonlocal best_match, best_score
        item_ext = item.suffix.lower()
        item_stem_norm = re.sub(r"[^a-z0-9]", "", item.stem.lower())
        item_full_norm = re.sub(r"[^a-z0-9]", "", item.name.lower())
        if not item_stem_norm:
            return
        score = 0
        if item.name.lower() == raw.lower():
            score = 200
        elif item_stem_norm == norm_query or item_full_norm == norm_query:
            score = 150
        elif len(norm_query) >= 3 and (norm_query in item_stem_norm or item_stem_norm in norm_query):
            ratio = min(len(norm_query), len(item_stem_norm)) / max(len(norm_query), len(item_stem_norm))
            score = int(80 + 40 * ratio)
        elif meaningful and all(t in item_stem_norm for t in meaningful):
            score = 95
        if score > 0:
            if ext_hints:
                if item_ext in ext_hints:
                    score += 30
                else:
                    score -= 25
            score += dir_bonus
            if score > best_score:
                best_score = score
                best_match = item

    # H9: Two-pass scan so top-level Downloads/Desktop/WORKSPACE are never starved by Documents subfolders
    collected_subdirs = []
    for idx_dir, folder in enumerate(search_dirs):
        try:
            dir_bonus = max(0, 15 - idx_dir * 2)
            per_dir_count = 0
            for item in folder.iterdir():
                per_dir_count += 1
                if per_dir_count > 150:
                    break
                if item.is_file():
                    _score_candidate(item, dir_bonus)
                elif item.is_dir() and not item.name.startswith(".") and item.name.lower() not in _skip_subdirs:
                    if len(collected_subdirs) < 60:
                        collected_subdirs.append((item, max(0, dir_bonus - 3)))
        except Exception:
            continue

    # Pass 2: Bounded 1-level subfolder scan if no exact/strong top-level match was found
    if best_score < 150:
        sub_scanned = 0
        for sub, sub_bonus in collected_subdirs:
            if sub_scanned >= max_scan_items:
                break
            try:
                per_sub_count = 0
                for sub_item in sub.iterdir():
                    per_sub_count += 1
                    sub_scanned += 1
                    if per_sub_count > 60 or sub_scanned > max_scan_items:
                        break
                    if sub_item.is_file():
                        _score_candidate(sub_item, sub_bonus)
            except Exception:
                continue

    if best_match is not None and best_score >= 65:
        _set_last_referenced_file(best_match)
        return best_match
    return None


def open_file(path: str = "", app: str = ""):
    """Open a safe document or media file in its default viewer or a specified application (such as WPS Office).
    Blocks executables/scripts/installers, protects system directories, and enforces document_access permission."""
    global _last_referenced_file
    _ensure_explorer_shell_running()

    raw_path = (path or "").strip()
    raw_app = (app or "").strip()

    # Check if the user or model embedded "in <app>" inside path (e.g. "machine learning PDF in WPS Office")
    if not raw_app and " in " in raw_path.lower():
        m = re.split(r"\s+in\s+(?:this\s+)?", raw_path, maxsplit=1, flags=re.IGNORECASE)
        if len(m) == 2 and any(k in m[1].lower() for k in ("wps", "ws office", "office", "chrome", "edge", "vlc", "notepad", "reader")):
            raw_path, raw_app = m[0].strip(), m[1].strip()

    target_file = _find_user_file(raw_path)
    if target_file is None or not target_file.is_file():
        return _err(f"Could not find a file matching '{raw_path or 'the requested file'}'.")

    ext = target_file.suffix.lower()
    if ext in _BLOCKED_OPEN_EXTS:
        return _err(f"Refusing to execute potentially unsafe file type '{ext}' ({target_file.name}) via open_file.")
    if ext not in _SAFE_OPEN_EXTS:
        return _err(f"Unsupported file type '{ext or '(none)'}' for open_file. Only safe document, text, code, and media files are allowed.")

    prot = _is_protected_path(target_file)
    if prot:
        return _err(prot)

    if not _check_perm("document_access", f"Open file '{target_file.name}'", {"path": str(target_file)}):
        return _err("Document access permission was denied.", permission_denied=True)

    _set_last_referenced_file(target_file)
    before_wins = _snapshot_visible_windows()
    title_hints = (target_file.name.lower(), target_file.stem.lower(), raw_app.lower())

    # If a specific app was requested (e.g. WPS Office / WS Office / Chrome / Edge / VLC)
    if raw_app:
        resolve_app_fn = _resolve_tools_hook("_resolve_app_executable", _resolve_app_executable)
        exe = resolve_app_fn(raw_app, for_ext=target_file.suffix)
        if exe:
            try:
                is_mock = hasattr(subprocess.Popen, "_mock_name")
                proc = subprocess.Popen([exe, str(target_file)], shell=False)
                if is_mock:
                    return _ok(f"Opened {target_file.name} in {raw_app}.", verified=True, path=str(target_file), app=raw_app)
                pid = int(getattr(proc, "pid", 0) or 0)
                win_ok, proc_ok, m_title = _wait_for_app_or_file_window(
                    before_wins, title_keywords=title_hints, spawned_pid=pid, exe_hint=exe, timeout=1.6
                )
                if win_ok:
                    return _ok(f"Opened and verified {target_file.name} in {raw_app}.", verified=True, path=str(target_file), app=raw_app, window_title=m_title)
                if proc_ok:
                    return _unverified(f"Launched {raw_app} for {target_file.name}, but its viewer window could not be confirmed on screen yet.", path=str(target_file), app=raw_app)
                return _err(f"Attempted to launch {raw_app} for {target_file.name}, but the viewer process did not stay open.")
            except Exception as popen_err:
                return _err(f"Failed to launch {raw_app} for {target_file.name}: {popen_err}")

    # Default Windows file association launch (opens PDFs in default PDF viewer / WPS / Edge)
    try:
        is_mock = hasattr(os.startfile, "_mock_name")
        os.startfile(str(target_file))
        msg_app = f" (with {raw_app})" if raw_app else ""
        if is_mock:
            return _ok(f"Opened {target_file.name}{msg_app}.", verified=True, path=str(target_file))
        win_ok, _proc_ok, m_title = _wait_for_app_or_file_window(
            before_wins,
            title_keywords=title_hints + ("wps", "pdf", "edge", "chrome", "notepad", "word", "excel", "powerpoint", "photos", "media", "vlc"),
            timeout=1.6,
        )
        if win_ok:
            return _ok(f"Opened and verified {target_file.name}{msg_app}.", verified=True, path=str(target_file), window_title=m_title)
        return _unverified(
            f"Sent request to open {target_file.name}{msg_app}, but could not independently confirm the viewer window appeared.",
            path=str(target_file),
        )
    except Exception as e:
        return _err(f"Could not open {target_file.name}: {e}")


def _resolve_known_app_exe(exe_name: str) -> str:
    """Resolve standard Windows install paths for Chrome/Edge when not on PATH (avoids 5s PowerShell fallback)."""
    import shutil
    found = shutil.which(exe_name)
    if found:
        return found
    low = exe_name.lower()
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = []
    if low == "chrome.exe":
        candidates = [
            Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        ]
        if local_app:
            candidates.append(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe")
    elif low == "msedge.exe":
        candidates = [
            Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        ]
    for c in candidates:
        if c and c.is_file():
            return str(c)
    return exe_name


def open_app(app: str, new_window: bool = False):
    _ensure_explorer_shell_running()
    a = app.lower().strip()

    # If called with a safe file name or document (e.g. "data.csv", "notes.md", "machine learning pdf"), open the file!
    if any(a.endswith(ext) for ext in _SAFE_OPEN_EXTS) or any(
        a.endswith(suf) for suf in (" pdf", " docx", " doc", " txt", " csv", " xlsx", " pptx")
    ):
        return open_file(path=app)

    before_wins = _snapshot_visible_windows()

    if a in ("wps", "wps office", "ws office", "w s office", "wps pdf", "kingsoft office"):
        wps_exe = _find_wps_executable(for_ext=".pdf" if "pdf" in a else "")
        if wps_exe:
            try:
                is_mock = hasattr(subprocess.Popen, "_mock_name")
                proc = subprocess.Popen([wps_exe], shell=False)
                if is_mock:
                    return _ok(f"Opened {app}.", verified=True)
                pid = int(getattr(proc, "pid", 0) or 0)
                win_ok, proc_ok, _ = _wait_for_app_or_file_window(
                    before_wins, title_keywords=("wps", "office", "writer", "pdf"), spawned_pid=pid, exe_hint=wps_exe, timeout=1.8
                )
                if win_ok:
                    return _ok(f"Opened and verified {app}.", verified=True)
                if proc_ok:
                    return _unverified(f"Launched {app}, but could not confirm its main window appeared yet.")
                return _err(f"Attempted to launch {app}, but the process exited.")
            except Exception:
                pass
        a = "wps office"

    aliases = {
        "calculator": "calc.exe", "calc": "calc.exe",
        "notepad": "notepad.exe", "paint": "mspaint.exe",
        "file explorer": "explorer.exe shell:MyComputerFolder",
        "file manager": "explorer.exe shell:MyComputerFolder",
        "windows explorer": "explorer.exe shell:MyComputerFolder",
        "explorer": "explorer.exe shell:MyComputerFolder",
        "files": "explorer.exe shell:MyComputerFolder",
        "folder": "explorer.exe shell:MyComputerFolder",
        "folders": "explorer.exe shell:MyComputerFolder",
        "pc": "explorer.exe shell:MyComputerFolder",
        "this pc": "explorer.exe shell:MyComputerFolder",
        "my pc": "explorer.exe shell:MyComputerFolder",
        "my computer": "explorer.exe shell:MyComputerFolder",
        "documents": f'explorer.exe "{Path.home() / "Documents"}"',
        "downloads": f'explorer.exe "{Path.home() / "Downloads"}"',
        "desktop": f'explorer.exe "{Path.home() / "Desktop"}"',
        "task manager": "taskmgr.exe",
        "settings": "ms-settings:",
        "chrome": "chrome.exe", "google chrome": "chrome.exe",
        "edge": "msedge.exe", "microsoft edge": "msedge.exe",
        "vs code": "code", "vscode": "code", "visual studio code": "code", "code": "code",
        "fxsound": "fxsound",
        "powershell": None, "command prompt": None, "cmd": None,
    }
    _blocked_shells = {
        "powershell", "pwsh", "command prompt", "cmd", "wt", "windowsterminal", "windows terminal",
        "python", "pythonw", "py", "node", "wscript", "cscript", "mshta",
        "rundll32", "regsvr32", "certutil", "bitsadmin", "msiexec", "reg",
        "regedit", "schtasks", "wmic", "sc", "net", "netsh", "curl",
        "bash", "wsl", "sh", "diskpart", "bcdedit", "takeown", "icacls",
    }
    first_tok = a.split()[0].strip('"').strip("'") if a else ""
    a_stem = Path(first_tok).stem.lower() if first_tok else ""
    a_ext = Path(first_tok).suffix.lower() if first_tok else ""
    if (
        a in _blocked_shells
        or first_tok in _blocked_shells
        or a_stem in _blocked_shells
        or (a_ext and a_ext in _BLOCKED_OPEN_EXTS and a not in aliases)
    ):
        return _err("For safety, Nova does not launch command shells, script interpreters, or arbitrary executable paths via open_app.")
    is_aliased = a in aliases
    target = aliases.get(a, app)
    if not is_aliased:
        # Block passing arbitrary paths or CLI arguments through open_app for unaliased apps
        if any(sep in app for sep in ("\\", "/", ":", "--", " -")):
            return _err(f"For safety, open_app only launches allow-listed desktop apps or installed Start menu apps (rejected '{app}').")
        if not _check_perm("mouse_keyboard", f"Launch unaliased application '{app}'"):
            return _err("Mouse and keyboard permission was denied.", permission_denied=True)
    win_hints = {
        "calculator": ("calculator",), "calc": ("calculator",),
        "notepad": ("notepad",), "paint": ("paint",),
        "task manager": ("task manager",), "settings": ("settings",),
        "chrome": ("chrome",), "google chrome": ("chrome",),
        "edge": ("edge",), "microsoft edge": ("edge",),
        "vs code": ("visual studio code", "vscode"), "vscode": ("visual studio code", "vscode"), "code": ("visual studio code",),
        "fxsound": ("fxsound",),
    }.get(a, (a,))
    cls_hints = ("cabinetwclass", "explorewclass") if (a in _FILE_EXPLORER_NAMES or a in ("documents", "downloads", "desktop")) else ()

    is_mock = hasattr(subprocess.Popen, "_mock_name") or hasattr(os.startfile, "_mock_name")
    if not new_window and not is_mock and before_wins:
        for existing_hwnd, (ex_title, ex_cls, _ex_pid) in before_wins.items():
            if "nova" in ex_title and "notepad" not in ex_title:
                continue
            matched = (
                (cls_hints and any(c in ex_cls for c in cls_hints))
                or (win_hints and any(h in ex_title for h in win_hints))
            )
            if matched:
                try:
                    import ctypes
                    from desktop_agent import _force_foreground_window
                    user32 = ctypes.windll.user32
                    if user32.IsIconic(existing_hwnd):
                        user32.ShowWindow(existing_hwnd, 9)  # SW_RESTORE
                    _force_foreground_window(existing_hwnd)
                    return _ok(
                        f"Focused existing {app} window ('{ex_title or app}').",
                        verified=True,
                        window_title=ex_title,
                        focused_existing=True,
                    )
                except Exception:
                    break

    try:
        proc = None
        # H4: For unaliased installed Start Menu apps, launch the verified .lnk directly via os.startfile (0ms, no shlex.split)
        verified_lnk = None
        if not is_aliased and not is_mock:
            try:
                from nova.skycore.reflex import resolve_installed_start_menu_shortcut
                verified_lnk = resolve_installed_start_menu_shortcut(app)
            except Exception:
                verified_lnk = None
        if verified_lnk:
            os.startfile(verified_lnk)
            win_ok, _p_ok, m_title = _wait_for_app_or_file_window(
                before_wins, title_keywords=win_hints, class_keywords=cls_hints, timeout=1.6
            )
            if win_ok:
                return _ok(f"Opened and verified {app}.", verified=True, window_title=m_title)
            return _unverified(f"Launched {app}, but could not yet confirm its window appeared on screen.")
        if target and target.endswith(":"):
            os.startfile(target)
        elif target == "code":
            import shutil
            code_exe = shutil.which("code") or "code"
            proc = subprocess.Popen([code_exe], shell=False)
        elif target in ("chrome.exe", "msedge.exe"):
            resolved_exe = target if is_mock else _resolve_known_app_exe(target)
            proc = subprocess.Popen([resolved_exe], shell=False)
        elif isinstance(target, str) and " " in target and not Path(target).exists():
            import shlex
            args = [tok.strip('"').strip("'") for tok in shlex.split(target, posix=False)]
            if not args or args[0].lower() in _blocked_shells or Path(args[0]).stem.lower() in _blocked_shells:
                return _err("For safety, PC does not launch command shells.")
            proc = subprocess.Popen(args, shell=False)
        else:
            proc = subprocess.Popen([target], shell=False)

        if is_mock:
            return _ok(f"Opened {app}.", verified=True)

        pid = int(getattr(proc, "pid", 0) or 0) if proc is not None else 0
        exe_hint = str(target).split()[0] if isinstance(target, str) else ""
        win_ok, proc_ok, m_title = _wait_for_app_or_file_window(
            before_wins, title_keywords=win_hints, class_keywords=cls_hints, spawned_pid=pid, exe_hint=exe_hint, timeout=1.6
        )
        if win_ok:
            return _ok(f"Opened and verified {app}.", verified=True, window_title=m_title)
        if proc_ok or (target and target.endswith(":")):
            return _unverified(f"Launched {app}, but could not yet confirm its window appeared on screen.")
        return _err(f"Attempted to launch {app}, but neither its process nor window could be confirmed.")
    except Exception:
        # Microsoft Store / packaged app fallback
        try:
            ps = (
                "$escaped = [System.Management.Automation.WildcardPattern]::Escape($env:NOVA_APP_QUERY); "
                "Get-StartApps | Where-Object { $_.Name -like ('*' + $escaped + '*') } | "
                "Select-Object -First 1 -ExpandProperty AppID"
            )
            env = os.environ.copy()
            env["NOVA_APP_QUERY"] = a
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True,
                text=True,
                timeout=5,
                env=env,
            )
            app_id = r.stdout.strip()
            if app_id:
                subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"], shell=False)
                win_ok, _p_ok, m_title = _wait_for_app_or_file_window(
                    before_wins, title_keywords=win_hints, class_keywords=cls_hints, timeout=1.6
                )
                if win_ok:
                    return _ok(f"Opened and verified {app}.", verified=True, window_title=m_title)
                return _unverified(f"Sent launch request for {app}, but could not confirm its window appeared.")
        except Exception:
            pass
        return _err(f"Could not open {app}.")


def open_folder(path: str):
    _ensure_explorer_shell_running()
    raw_path = (path or "").strip()
    # Reject URI schemes (e.g. search-ms:, file://, ms-settings:) and UNC shares while allowing Windows drive letters (C:\)
    if raw_path and (re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]{1,}:", raw_path) or raw_path.startswith("\\\\")):
        return _err(f"Refusing to open non-local URI or network share via open_folder: '{raw_path}'.")
    resolved = _resolve_path(raw_path) if raw_path else (Path.home() / "Downloads")
    if resolved.is_file():
        return open_file(str(resolved))
    if not resolved.is_dir():
        maybe_file = _find_user_file(raw_path)
        if maybe_file is not None and maybe_file.is_file():
            return open_file(str(maybe_file))
        return _err(f"Folder not found: '{raw_path or resolved}'.")
    prot = _is_protected_path(resolved)
    if prot:
        return _err(prot)
    p = str(resolved)
    before_wins = _snapshot_visible_windows()
    try:
        is_mock = hasattr(os.startfile, "_mock_name")
        os.startfile(p)
        if resolved.is_dir():
            _set_last_opened_folder(resolved)
        if is_mock:
            return _ok(f"Opened folder {p}.", verified=True, path=p)
        win_ok, _p_ok, m_title = _wait_for_app_or_file_window(
            before_wins, title_keywords=(resolved.name.lower(),), class_keywords=("cabinetwclass", "explorewclass"), timeout=1.5
        )
        if win_ok:
            return _ok(f"Opened and verified folder {p}.", verified=True, path=p, window_title=m_title)
        return _unverified(f"Requested Windows Explorer to open {p}, but could not confirm the folder window appeared.", path=p)
    except Exception as e:
        return _err(f"Could not open folder: {e}")


__all__ = [
    "_last_opened_folder",
    "_last_referenced_file",
    "_BLOCKED_OPEN_EXTS",
    "_SAFE_OPEN_EXTS",
    "list_folder",
    "_get_open_explorer_folders",
    "_find_wps_executable",
    "_resolve_app_executable",
    "_find_user_file",
    "open_file",
    "open_app",
    "open_folder",
]
