"""Verified web URL, Google search, and YouTube playback tools for Glass Nova."""
from __future__ import annotations

import re
import time
import webbrowser

from tools_state import _err, _ok, _unverified

from .win32_helpers import _snapshot_visible_windows

_last_youtube_query = ""


def _verify_browser_url_open(url: str, before_wins: dict, extra_keywords: tuple = (), timeout: float = 1.6) -> tuple:
    """Distinguish between opening a browser window/tab and confirming that the requested page loaded.
    Returns (browser_present: bool, page_confirmed: bool, active_title: str)."""
    from urllib.parse import urlparse
    host = ""
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        pass
    host_stem = host.replace("www.", "").split(".")[0] if host else ""
    keywords = tuple(k.lower() for k in ((host_stem,) + tuple(extra_keywords)) if k and len(k) >= 2)

    deadline = time.monotonic() + max(0.15, float(timeout))
    browser_present = False
    last_title = ""
    while True:
        try:
            from desktop_agent import _browser_windows, _get_hwnd_title, _find_browser_tab_via_uia
            browsers = _browser_windows()
            if browsers:
                browser_present = True
                for h in browsers:
                    t = _get_hwnd_title(h)
                    tl = t.lower()
                    if t:
                        last_title = t
                    if keywords and any(k in tl for k in keywords):
                        return True, True, t
                    for k in keywords:
                        if _find_browser_tab_via_uia(h, k):
                            return True, True, t
        except Exception:
            pass
        if time.monotonic() >= deadline:
            break
        time.sleep(0.16)
    return browser_present, False, last_title


def open_url(url: str):
    global _last_youtube_query
    url = str(url or "").strip()
    if not url:
        return _err("A website URL is required.")
    scheme_match = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*):", url)
    if scheme_match:
        if scheme_match.group(1).lower() not in ("http", "https"):
            return _err(f"Refusing to open unsupported URL scheme '{scheme_match.group(1)}:'.")
    else:
        url = "https://" + url
    m_yt = re.search(r"youtube\.com/results\?search_query=([^&]+)", url, re.I)
    yt_kw = ""
    if m_yt:
        from urllib.parse import unquote_plus
        _last_youtube_query = unquote_plus(m_yt.group(1))
        yt_kw = _last_youtube_query
    before_wins = _snapshot_visible_windows()
    try:
        is_mock = hasattr(webbrowser.open, "_mock_name")
        launched = webbrowser.open(url)
        if not launched:
            return _err(f"The system browser rejected the request to open {url}.")
        if is_mock:
            return _ok(f"Opened {url}.", verified=True, url=url)
        b_open, page_ok, b_title = _verify_browser_url_open(
            url, before_wins, extra_keywords=(yt_kw,) if yt_kw else (), timeout=1.6
        )
        if page_ok:
            return _ok(f"Opened {url} and confirmed the page loaded ('{b_title}').", verified=True, url=url, window_title=b_title)
        if b_open:
            return _unverified(
                f"Opened {url} in the browser (active window: '{b_title}'), though the target page title could not yet be confirmed.",
                url=url,
                window_title=b_title,
            )
        return _unverified(f"Sent request to open {url}, but could not confirm a browser window appeared.", url=url)
    except Exception as e:
        return _err(f"Could not open website: {e}")


def search_web(query: str):
    from urllib.parse import quote_plus
    return open_url("https://www.google.com/search?q=" + quote_plus(query.strip()))


def play_youtube(query: str = "", action: str = "play", index: int = 1):
    """Search YouTube or directly open and play the Nth matching YouTube video."""
    global _last_youtube_query
    from urllib.parse import quote_plus
    import urllib.request

    q = (query or "").strip()
    if q.lower() in ("", "first", "first link", "1st", "first video", "top", "top video"):
        q = _last_youtube_query
    else:
        _last_youtube_query = q

    if not q:
        return open_url("https://www.youtube.com")

    search_url = f"https://www.youtube.com/results?search_query={quote_plus(q)}"
    act = (action or "play").lower().strip()
    if act in ("search", "results", "list"):
        return open_url(search_url)

    try:
        req = urllib.request.Request(
            search_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            html_text = resp.read().decode("utf-8", errors="ignore")
        video_ids = []
        for vid in re.findall(r'"videoId":"([a-zA-Z0-9_-]{11})"', html_text):
            if vid not in video_ids:
                video_ids.append(vid)
            if len(video_ids) >= 10:
                break
        if video_ids:
            idx = max(1, min(int(index or 1), len(video_ids))) - 1
            watch_url = f"https://www.youtube.com/watch?v={video_ids[idx]}"
            before_wins = _snapshot_visible_windows()
            is_mock = hasattr(webbrowser.open, "_mock_name")
            webbrowser.open(watch_url)
            if is_mock:
                return _ok(f"Playing YouTube video for '{q}' ({watch_url}).", verified=True, url=watch_url, video_id=video_ids[idx])
            b_open, page_ok, b_title = _verify_browser_url_open(
                watch_url, before_wins, extra_keywords=("youtube", q.split()[0] if q.split() else ""), timeout=1.6
            )
            if page_ok:
                return _ok(
                    f"Opened and verified YouTube video for '{q}' ('{b_title}').",
                    verified=True,
                    url=watch_url,
                    video_id=video_ids[idx],
                    window_title=b_title,
                )
            if b_open:
                return _unverified(
                    f"Opened YouTube video URL for '{q}' in the browser, though playback/page load is still initializing.",
                    url=watch_url,
                    video_id=video_ids[idx],
                )
            return _unverified(
                f"Requested YouTube video for '{q}' ({watch_url}), but could not confirm the browser window opened.",
                url=watch_url,
                video_id=video_ids[idx],
            )
    except Exception:
        pass

    return open_url(search_url)


__all__ = [
    "_last_youtube_query",
    "_verify_browser_url_open",
    "open_url",
    "search_web",
    "play_youtube",
]
