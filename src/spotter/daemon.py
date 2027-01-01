"""FastAPI daemon, session manager, file watcher, and security layer for Spotter."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import socket
import sqlite3
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)

from spotter import compute_code_hash, ensure_private_home
from spotter.history import History
from spotter.models import (
    AgentMessage,
    ApproveRequest,
    ClearHistoryRequest,
    FeedbackRequest,
    HistoryRequest,
    OpenSessionRequest,
    PollEvent,
    ReplyRequest,
    SayRequest,
    SentBatch,
    SessionSettingsRequest,
    SessionState,
)

ASSETS_DIR = Path(__file__).resolve().parent / "assets"

ALLOWED_HTML_EXTENSIONS: frozenset[str] = frozenset({".html", ".htm", ".xhtml"})
_VIEW_COOKIE_PREFIX = "spotter_session_"
_LAUNCH_KEY_TTL = 120.0
_MAX_BROWSER_SESSIONS = 64
_EXECUTABLE_SCRIPT_TYPES: frozenset[str] = frozenset(
    {
        "",
        "module",
        "application/ecmascript",
        "application/javascript",
        "application/x-ecmascript",
        "application/x-javascript",
        "text/ecmascript",
        "text/javascript",
        "text/javascript1.0",
        "text/javascript1.1",
        "text/javascript1.2",
        "text/javascript1.3",
        "text/javascript1.4",
        "text/javascript1.5",
        "text/jscript",
        "text/livescript",
        "text/x-ecmascript",
        "text/x-javascript",
    }
)
_URL_C0_AND_SPACE = "".join(chr(c) for c in range(0x21))
_URL_STRIP_RE = re.compile(r"[\t\r\n]+")
_EVENT_HANDLER_ATTRS: frozenset[str] = frozenset(
    {
        "onabort",
        "onafterprint",
        "onanimationcancel",
        "onanimationend",
        "onanimationiteration",
        "onanimationstart",
        "onauxclick",
        "onbeforeinput",
        "onbeforematch",
        "onbeforeprint",
        "onbeforetoggle",
        "onbeforeunload",
        "onbeforexrselect",
        "onbegin",
        "onblur",
        "onbounce",
        "oncancel",
        "oncanplay",
        "oncanplaythrough",
        "onchange",
        "onclick",
        "onclose",
        "oncommand",
        "oncontentvisibilityautostatechange",
        "oncontextlost",
        "oncontextmenu",
        "oncontextrestored",
        "oncopy",
        "oncuechange",
        "oncut",
        "ondblclick",
        "ondrag",
        "ondragend",
        "ondragenter",
        "ondragleave",
        "ondragover",
        "ondragstart",
        "ondrop",
        "ondurationchange",
        "onemptied",
        "onend",
        "onended",
        "onerror",
        "onfinish",
        "onfocus",
        "onfocusin",
        "onfocusout",
        "onformdata",
        "onfullscreenchange",
        "onfullscreenerror",
        "ongotpointercapture",
        "onhashchange",
        "oninput",
        "oninvalid",
        "onkeydown",
        "onkeypress",
        "onkeyup",
        "onlanguagechange",
        "onload",
        "onloadeddata",
        "onloadedmetadata",
        "onloadstart",
        "onlostpointercapture",
        "onmessage",
        "onmessageerror",
        "onmousedown",
        "onmouseenter",
        "onmouseleave",
        "onmousemove",
        "onmouseout",
        "onmouseover",
        "onmouseup",
        "onmousewheel",
        "onoffline",
        "ononline",
        "onpagehide",
        "onpagereveal",
        "onpageshow",
        "onpageswap",
        "onpaste",
        "onpause",
        "onplay",
        "onplaying",
        "onpointercancel",
        "onpointerdown",
        "onpointerenter",
        "onpointerleave",
        "onpointerlockchange",
        "onpointerlockerror",
        "onpointermove",
        "onpointerout",
        "onpointerover",
        "onpointerrawupdate",
        "onpointerup",
        "onpopstate",
        "onprogress",
        "onratechange",
        "onrejectionhandled",
        "onrepeat",
        "onreset",
        "onresize",
        "onscroll",
        "onscrollend",
        "onscrollsnapchange",
        "onscrollsnapchanging",
        "onsearch",
        "onsecuritypolicyviolation",
        "onseeked",
        "onseeking",
        "onselect",
        "onselectionchange",
        "onselectstart",
        "onslotchange",
        "onstalled",
        "onstart",
        "onstorage",
        "onsubmit",
        "onsuspend",
        "ontimeupdate",
        "ontoggle",
        "ontouchcancel",
        "ontouchend",
        "ontouchmove",
        "ontouchstart",
        "ontransitioncancel",
        "ontransitionend",
        "ontransitionrun",
        "ontransitionstart",
        "onunhandledrejection",
        "onunload",
        "onvolumechange",
        "onwaiting",
        "onwebkitanimationend",
        "onwebkitanimationiteration",
        "onwebkitanimationstart",
        "onwebkitfullscreenchange",
        "onwebkitfullscreenerror",
        "onwebkittransitionend",
        "onwheel",
    }
)

ALLOWED_ASSET_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".svg",
        ".ico",
        ".css",
        ".js",
        ".woff2",
        ".woff",
        ".ttf",
        ".otf",
    }
)

_SAFE_CDATA_ELEMENTS = (
    "script",
    "style",
    "textarea",
    "title",
    "xmp",
    "iframe",
    "noembed",
    "noframes",
    "noscript",
)


def get_spotter_home() -> Path:
    """Return the Spotter state directory (supports SPOTTER_HOME override)."""
    return Path(os.environ.get("SPOTTER_HOME", str(Path.home() / ".spotter")))


def daemon_json_path() -> Path:
    """Return path to daemon.json inside Spotter home."""
    return get_spotter_home() / "daemon.json"


def compute_session_id(resolved_path: Path) -> str:
    """Compute deterministic 12-char session identifier from canonical file path."""
    return hashlib.sha256(str(resolved_path).encode("utf-8")).hexdigest()[:12]


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return val if math.isfinite(val) else default


def _is_javascript_url(value: str) -> bool:
    normalized = _URL_STRIP_RE.sub("", value).lstrip(_URL_C0_AND_SPACE)
    return normalized.lower().startswith("javascript:")


class _ArtifactScriptCounter(HTMLParser):
    """Count executable script tags, inline event handlers, and javascript: URLs."""

    CDATA_CONTENT_ELEMENTS = _SAFE_CDATA_ELEMENTS

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.count = 0
        self._inert_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower_tag = tag.lower()
        if lower_tag in ("template", "noscript"):
            self._inert_depth += 1
            return
        if self._inert_depth > 0:
            return
        self._inspect(lower_tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("template", "noscript") and self._inert_depth > 0:
            self._inert_depth -= 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._inert_depth > 0:
            return
        self._inspect(tag.lower(), attrs)

    def _inspect(self, lower_tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if lower_tag == "script":
            script_type = ""
            for name, value in attrs:
                if name.lower() == "type" and value:
                    script_type = value.split(";", 1)[0].strip().lower()
                    break
            if script_type in _EXECUTABLE_SCRIPT_TYPES:
                self.count += 1
        elif lower_tag == "iframe" and any(name.lower() == "srcdoc" for name, _value in attrs):
            self.count += 1
        for name, value in attrs:
            lower_name = name.lower()
            if lower_name in _EVENT_HANDLER_ATTRS or (
                lower_name in ("href", "xlink:href", "src", "action", "formaction")
                and value
                and _is_javascript_url(value)
            ):
                self.count += 1


def count_artifact_scripts(html_text: str) -> int:
    """Count scripts/inline handlers in an HTML artifact without false positives in text."""
    parser = _ArtifactScriptCounter()
    with contextlib.suppress(Exception):
        parser.feed(html_text)
        parser.close()
    return parser.count


def _compute_line_starts(text: str) -> list[int]:
    """Return 1-indexed line start offsets matching HTMLParser ('\\n' only)."""
    starts = [0]
    pos = text.find("\n")
    while pos != -1:
        starts.append(pos + 1)
        pos = text.find("\n", pos + 1)
    return starts


class _MetaRefreshLocator(HTMLParser):
    """Locate <meta http-equiv="refresh"> start tags outside comments/CDATA."""

    CDATA_CONTENT_ELEMENTS = _SAFE_CDATA_ELEMENTS

    def __init__(self, html_text: str) -> None:
        super().__init__(convert_charrefs=True)
        self._html_text = html_text
        self._line_starts = _compute_line_starts(html_text)
        self.spans: list[tuple[int, int]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._inspect(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._inspect(tag, attrs)

    def _inspect(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta":
            return
        is_refresh = any(
            name.lower() == "http-equiv" and (value or "").strip().lower() == "refresh"
            for name, value in attrs
        )
        if not is_refresh:
            return
        raw_tag = self.get_starttag_text()
        if not raw_tag:
            return
        lineno, col = self.getpos()
        if lineno < 1 or lineno > len(self._line_starts):
            return
        start = self._line_starts[lineno - 1] + col
        end = start + len(raw_tag)
        if self._html_text[start:end] == raw_tag:
            self.spans.append((start, end))


def _neutralize_meta_refresh(html_text: str) -> str:
    """Neutralize <meta http-equiv='refresh'> tags without touching disk files."""
    locator = _MetaRefreshLocator(html_text)
    with contextlib.suppress(Exception):
        locator.feed(html_text)
        locator.close()
    if not locator.spans:
        return html_text
    rendered = html_text
    for start, end in reversed(locator.spans):
        rendered = f"{rendered[:start]}<!-- spotter: blocked meta refresh -->{rendered[end:]}"
    return rendered


class _BodyCloseLocator(HTMLParser):
    """Find the last real </body> closing tag outside comments, CDATA, and inert/foreign elements."""

    CDATA_CONTENT_ELEMENTS = _SAFE_CDATA_ELEMENTS

    def __init__(self, html_text: str) -> None:
        super().__init__(convert_charrefs=True)
        self._html_text = html_text
        self._line_starts = _compute_line_starts(html_text)
        self._inert_depth = 0
        self.last_body_close: int | None = None

    def handle_starttag(self, tag: str, _attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in ("template", "noscript", "svg", "math"):
            self._inert_depth += 1

    def handle_startendtag(self, _tag: str, _attrs: list[tuple[str, str | None]]) -> None:
        return

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in ("template", "noscript", "svg", "math") and self._inert_depth > 0:
            self._inert_depth -= 1
            return
        if self._inert_depth > 0 or lower != "body":
            return
        lineno, col = self.getpos()
        if lineno < 1 or lineno > len(self._line_starts):
            return
        offset = self._line_starts[lineno - 1] + col
        snippet = self._html_text[offset : offset + 64]
        if snippet.lower().startswith("</body"):
            end_idx = snippet.find(">")
            if end_idx != -1 and snippet[6:end_idx].strip() == "":
                self.last_body_close = offset


class _HeadOpenLocator(HTMLParser):
    """Locate insertion point for inject.js before <head> contents, scripts, or inline handlers."""

    CDATA_CONTENT_ELEMENTS = _SAFE_CDATA_ELEMENTS

    def __init__(self, html_text: str) -> None:
        super().__init__(convert_charrefs=True)
        self._html_text = html_text
        self._line_starts = _compute_line_starts(html_text)
        self._inert_depth = 0
        self._foreign_depth = 0
        self._foreign_root_pos: int | None = None
        self.head_insert_pos: int | None = None
        self.first_script_pos: int | None = None
        self.first_handler_pos: int | None = None

    def _tag_span(self) -> tuple[int, int] | None:
        raw_tag = self.get_starttag_text()
        if not raw_tag:
            return None
        lineno, col = self.getpos()
        if 1 <= lineno <= len(self._line_starts):
            start = self._line_starts[lineno - 1] + col
            end = start + len(raw_tag)
            if self._html_text[start:end] == raw_tag:
                return start, end
        return None

    def _safe_exec_pos(self, start: int) -> int:
        if self._foreign_depth > 0 and self._foreign_root_pos is not None:
            return self._foreign_root_pos
        return start

    def _record_handler_if_any(self, attrs: list[tuple[str, str | None]], start: int) -> None:
        if self.first_handler_pos is not None:
            return
        if any(name.lower() in _EVENT_HANDLER_ATTRS for name, _value in attrs):
            self.first_handler_pos = self._safe_exec_pos(start)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in ("template", "noscript"):
            self._inert_depth += 1
            return
        if self._inert_depth > 0:
            return
        span = self._tag_span()
        if span is None:
            if lower in ("svg", "math"):
                self._foreign_depth += 1
            return
        start, end = span
        self._record_handler_if_any(attrs, start)
        if lower in ("svg", "math"):
            if self._foreign_depth == 0:
                self._foreign_root_pos = start
            self._foreign_depth += 1
            return
        if lower == "script":
            if self.first_script_pos is None:
                self.first_script_pos = self._safe_exec_pos(start)
            return
        if self._foreign_depth > 0:
            return
        if lower == "head" and self.head_insert_pos is None:
            self.head_insert_pos = end

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._inert_depth > 0:
            return
        span = self._tag_span()
        if span is None:
            return
        start, _end = span
        self._record_handler_if_any(attrs, start)
        if tag.lower() == "script" and self.first_script_pos is None:
            self.first_script_pos = self._safe_exec_pos(start)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in ("template", "noscript"):
            if self._inert_depth > 0:
                self._inert_depth -= 1
        elif lower in ("svg", "math") and self._foreign_depth > 0:
            self._foreign_depth -= 1
            if self._foreign_depth == 0:
                self._foreign_root_pos = None


def _build_artifact_csp(port: int, *, allow_local_js: bool, nonce: str | None) -> str:
    """Build local-only CSP for sandboxed iframe (explicit loopback origins, not 'self')."""
    local_origins = f"http://127.0.0.1:{port} http://localhost:{port}"
    if allow_local_js:
        script_src = f"script-src {local_origins} 'unsafe-inline'"
    else:
        script_src = f"script-src 'nonce-{nonce}'"
    return (
        "sandbox allow-scripts allow-popups; "
        "default-src 'none'; "
        f"style-src {local_origins} 'unsafe-inline'; "
        f"img-src {local_origins} data:; "
        f"font-src {local_origins} data:; "
        "connect-src 'none'; "
        "form-action 'none'; "
        "base-uri 'none'; "
        "object-src 'none'; "
        f"frame-ancestors {local_origins}; "
        f"{script_src};"
    )


def _build_asset_csp(port: int) -> str:
    """Build strict sandboxed CSP for static assets (including .svg)."""
    local_origins = f"http://127.0.0.1:{port} http://localhost:{port}"
    return (
        "sandbox; "
        "default-src 'none'; "
        "script-src 'none'; "
        "connect-src 'none'; "
        "style-src 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src 'self' data:; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'none'; "
        f"frame-ancestors {local_origins};"
    )


def _build_shell_csp(port: int) -> str:
    """Build CSP for the trusted /view/{session_id} review shell."""
    local_origins = f"http://127.0.0.1:{port} http://localhost:{port}"
    return (
        "default-src 'none'; "
        "script-src 'unsafe-inline'; "
        "style-src 'unsafe-inline'; "
        f"connect-src {local_origins}; "
        f"frame-src {local_origins}; "
        "img-src 'self' data:; "
        "base-uri 'none'; "
        "form-action 'none'; "
        "object-src 'none'; "
        "frame-ancestors 'none';"
    )


def _artifact_revision(path: Path) -> str | None:
    try:
        contents = path.read_bytes()
    except OSError:
        return None
    return hashlib.sha256(contents).hexdigest() if contents else None


def _merge_choices(events: list[PollEvent]) -> list[dict[str, Any]]:
    """Merge selected choices across events, keeping latest pick per radio group."""
    merged: list[dict[str, Any]] = []
    index_by_key: dict[tuple[str, ...], int] = {}
    for ev in events:
        for choice in ev.choices:
            group = (choice.get("group") or "").strip()
            form_id = choice.get("form_id") or ""
            question = (choice.get("question") or "").strip()
            label = (choice.get("label") or "").strip()
            value = (choice.get("value") or "").strip()
            kind = (choice.get("kind") or "").strip().lower()
            if not label:
                continue
            key: tuple[str, ...]
            if kind == "checkbox":
                key = ("checkbox", form_id, group, question, label, value)
            elif group:
                key = ("group", form_id, group)
            else:
                key = ("item", form_id, question, label, value)
            if key in index_by_key:
                merged[index_by_key[key]] = choice
            else:
                index_by_key[key] = len(merged)
                merged.append(choice)
    return merged


def _inject_script_into_html(
    html_text: str,
    script_js: str,
    *,
    nonce: str | None = None,
    prefer_head: bool = False,
) -> str:
    """Inline inject.js right after <head> (if prefer_head) or before last real </body>."""
    safe_js = script_js.replace("</script", "<\\/script")
    nonce_attr = f' nonce="{nonce}"' if nonce else ""
    tag = f"<script data-spotter-injected{nonce_attr}>\n{safe_js}\n</script>"
    if prefer_head:
        head_locator = _HeadOpenLocator(html_text)
        with contextlib.suppress(Exception):
            head_locator.feed(html_text)
            head_locator.close()
        exec_candidates = [
            pos
            for pos in (head_locator.first_script_pos, head_locator.first_handler_pos)
            if pos is not None
        ]
        earliest_exec = min(exec_candidates) if exec_candidates else None
        if earliest_exec is not None and (
            head_locator.head_insert_pos is None or earliest_exec < head_locator.head_insert_pos
        ):
            idx = earliest_exec
            return f"{html_text[:idx]}{tag}\n{html_text[idx:]}"
        if head_locator.head_insert_pos is not None:
            idx = head_locator.head_insert_pos
            return f"{html_text[:idx]}\n{tag}\n{html_text[idx:]}"
    locator = _BodyCloseLocator(html_text)
    with contextlib.suppress(Exception):
        locator.feed(html_text)
        locator.close()
    if locator.last_body_close is not None:
        idx = locator.last_body_close
        return f"{html_text[:idx]}{tag}\n{html_text[idx:]}"
    return f"{html_text}\n{tag}\n"


async def _wait_for_disconnect(request: Request) -> None:
    """Wait until the ASGI server signals client disconnect."""
    while True:
        message = await request.receive()
        if message.get("type") == "http.disconnect":
            return


def _extract_html_title(html_text: str, fallback: str) -> str:
    """Extract normalized title from first <title>, falling back to first <h1> or filename."""

    class _TitleExtractor(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self._in_title = False
            self._in_h1 = False
            self.title_parts: list[str] = []
            self.h1_parts: list[str] = []
            self.title_done = False
            self.h1_done = False

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            lower = tag.lower()
            if lower == "title" and not self.title_done:
                self._in_title = True
            elif lower == "h1" and not self.h1_done:
                self._in_h1 = True

        def handle_endtag(self, tag: str) -> None:
            lower = tag.lower()
            if lower == "title" and self._in_title:
                self._in_title = False
                if "".join(self.title_parts).strip():
                    self.title_done = True
            elif lower == "h1" and self._in_h1:
                self._in_h1 = False
                if "".join(self.h1_parts).strip():
                    self.h1_done = True

        def handle_data(self, data: str) -> None:
            if self._in_title:
                self.title_parts.append(data)
            elif self._in_h1:
                self.h1_parts.append(data)

    parser = _TitleExtractor()
    with contextlib.suppress(Exception):
        parser.feed(html_text)
        parser.close()

    for candidate in ("".join(parser.title_parts), "".join(parser.h1_parts)):
        cleaned = " ".join(candidate.split())
        if cleaned:
            return cleaned[:140]
    return fallback


def _read_html_title(path: Path, max_bytes: int = 65536) -> str:
    """Read at most the leading prefix of an HTML file and extract its title."""
    fallback = path.stem or path.name
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes)
    except OSError:
        return fallback
    return _extract_html_title(raw.decode("utf-8", errors="replace"), fallback)


def _broadcast(session: SessionState, event_name: str, payload: dict[str, Any]) -> None:
    """Push an SSE event to all connected viewer queues for a session."""
    for queue in list(session.sse_queues):
        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait((event_name, payload))


def _format_sse(event_name: str, payload: dict[str, Any]) -> str:
    data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event_name}\ndata: {data}\n\n"


def create_app(
    token: str,
    port: int,
    *,
    idle_timeout: float | None = None,
    watch_interval: float | None = None,
    close_grace_seconds: float | None = None,
    shutdown_callback: Callable[[], None] | None = None,
    shutdown_event: asyncio.Event | None = None,
) -> FastAPI:
    """Create the configured FastAPI application for the Spotter daemon."""
    resolved_idle_timeout = (
        _env_float("SPOTTER_IDLE_TIMEOUT", 1800.0) if idle_timeout is None else idle_timeout
    )
    resolved_watch_interval = (
        _env_float("SPOTTER_WATCH_INTERVAL", 0.3) if watch_interval is None else watch_interval
    )
    resolved_close_grace = (
        _env_float("SPOTTER_CLOSE_GRACE_SECONDS", 15.0)
        if close_grace_seconds is None
        else close_grace_seconds
    )

    local_shutdown_event = shutdown_event if shutdown_event is not None else asyncio.Event()
    daemon_code_hash = compute_code_hash()
    daemon_instance_id = uuid.uuid4().hex
    cached_shell_html = (ASSETS_DIR / "shell.html").read_text(encoding="utf-8")
    cached_inject_js = (ASSETS_DIR / "inject.js").read_text(encoding="utf-8")
    viewer_token = secrets.token_urlsafe(32)
    view_cookie_name = f"{_VIEW_COOKIE_PREFIX}{port}"
    sessions: dict[str, SessionState] = {}
    history_home = get_spotter_home()
    history: History | None = None
    history_init = asyncio.Lock()

    async def run_history(
        operation: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        # Lazy setup keeps health checks available even when SQLite cannot open.
        nonlocal history
        if history is None:
            async with history_init:
                if history is None:
                    try:
                        history = await asyncio.to_thread(History, history_home)
                    except OSError as exc:
                        raise sqlite3.OperationalError("Cannot secure history files") from exc
        return await asyncio.to_thread(operation, history, *args, **kwargs)

    launch_keys: dict[str, tuple[str, float]] = {}
    browser_sessions: deque[str] = deque(maxlen=_MAX_BROWSER_SESSIONS)
    last_activity: dict[str, float] = {"ts": time.monotonic()}
    allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    def touch_activity() -> None:
        last_activity["ts"] = time.monotonic()

    def _prune_launch_keys() -> None:
        now = time.monotonic()
        expired = [k for k, (_sid, exp) in launch_keys.items() if exp < now]
        for k in expired:
            launch_keys.pop(k, None)

    def _has_valid_viewer_auth(request: Request) -> bool:
        provided = request.headers.get("x-spotter-token", "")
        if provided and hmac.compare_digest(provided, token):
            return True
        cookie_val = request.cookies.get(view_cookie_name, "")
        return bool(cookie_val) and any(
            hmac.compare_digest(cookie_val, existing) for existing in browser_sessions
        )

    def require_viewer_auth(request: Request) -> None:
        if not _has_valid_viewer_auth(request):
            raise HTTPException(status_code=403, detail="Forbidden")

    def check_origin(request: Request) -> None:
        origin = request.headers.get("origin")
        if origin is not None and origin not in allowed_origins:
            raise HTTPException(status_code=403, detail="Forbidden origin")

    def verify_api_auth(request: Request) -> None:
        check_origin(request)
        provided = request.headers.get("x-spotter-token", "")
        if not provided or not hmac.compare_digest(provided, token):
            raise HTTPException(status_code=401, detail="Invalid or missing token")
        touch_activity()

    def verify_viewer_api_auth(request: Request) -> None:
        check_origin(request)
        provided = request.headers.get("x-spotter-token", "")
        if not provided or not (
            hmac.compare_digest(provided, viewer_token) or hmac.compare_digest(provided, token)
        ):
            raise HTTPException(status_code=401, detail="Invalid or missing token")
        touch_activity()

    def verify_sse_auth(
        request: Request,
        token_param: str | None = Query(default=None, alias="token"),
    ) -> None:
        check_origin(request)
        cookie_val = request.cookies.get(view_cookie_name, "")
        has_cookie = bool(cookie_val) and any(
            hmac.compare_digest(cookie_val, existing) for existing in browser_sessions
        )
        has_token = bool(token_param) and (
            hmac.compare_digest(token_param, token)
            or hmac.compare_digest(token_param, viewer_token)
        )
        if not (has_cookie or has_token):
            raise HTTPException(status_code=401, detail="Invalid or missing token")
        touch_activity()

    def get_session_or_404(session_id: str) -> SessionState:
        session = sessions.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        return session

    def broadcast_status(session: SessionState) -> None:
        status = session.agent_status()
        session.last_broadcast_status = status
        _broadcast(session, "agent_status", {"status": status})

    def _read_script_count(session: SessionState) -> int:
        try:
            text = session.file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return 0
        return count_artifact_scripts(text)

    async def _is_disconnected(
        request: Request, disconnect_task: asyncio.Task[None] | None
    ) -> bool:
        if disconnect_task is not None:
            return disconnect_task.done()
        return await request.is_disconnected()

    async def _expire_stale_locked(
        session: SessionState, current_revision: str
    ) -> list[int]:
        if not current_revision:
            return []
        stale_ids = await run_history(
            History.expire_stale, session, current_revision
        )
        if stale_ids:
            _broadcast(session, "history_stale", {"ids": stale_ids})
        return stale_ids

    async def drain_pending_events(
        session: SessionState,
        request: Request,
        cancel: asyncio.Event,
        disconnect_task: asyncio.Task[None] | None,
    ) -> dict[str, Any] | None:
        async with session.history_lock:
            if local_shutdown_event.is_set():
                return {"status": "closed", "file": str(session.file_path)}
            if cancel.is_set():
                return {"status": "superseded", "file": str(session.file_path)}
            if await _is_disconnected(request, disconnect_task):
                return {"status": "disconnected", "file": str(session.file_path)}
            return await drain_locked(session, request, cancel, disconnect_task)

    async def drain_locked(
        session: SessionState,
        request: Request,
        cancel: asyncio.Event,
        disconnect_task: asyncio.Task[None] | None,
    ) -> dict[str, Any] | None:
        """Drain queued events from SQLite, merging consecutive feedback batches cleanly."""
        current_revision = _artifact_revision(session.file_path)
        await _expire_stale_locked(session, current_revision)
        actions = await run_history(
            History.pending_events, session, daemon_id=daemon_instance_id
        )

        # Re-check liveness after SQLite reads and right before committing delivery.
        if local_shutdown_event.is_set():
            return {"status": "closed", "file": str(session.file_path)}
        if cancel.is_set():
            return {"status": "superseded", "file": str(session.file_path)}
        if await _is_disconnected(request, disconnect_task):
            return {"status": "disconnected", "file": str(session.file_path)}

        if actions:
            # Re-check artifact revision right before committing delivery.
            latest_revision = _artifact_revision(session.file_path)
            if not latest_revision:
                actions = [ev for ev in actions if not ev.revision]
            elif latest_revision != current_revision:
                current_revision = latest_revision
                await _expire_stale_locked(session, current_revision)
                actions = [
                    ev
                    for ev in actions
                    if not ev.revision or ev.revision == current_revision
                ]

        if actions:
            last = actions[-1]
            batches = [
                {
                    "batch_id": ev.batch_id,
                    "kind": ev.event_type,
                    "ts": ev.ts,
                    "general_message": ev.general_message,
                    "items": ev.items,
                }
                for ev in actions
            ]
            flat_items = [item for batch in batches for item in batch["items"]]
            result: dict[str, Any] = {
                "status": "feedback",
                "file": str(session.file_path),
                "general_message": "\n\n".join(
                    ev.general_message.strip()
                    for ev in actions
                    if ev.general_message.strip()
                ),
                "annotations": [ann for ev in actions for ann in ev.annotations],
                "batches": batches,
                "items": flat_items,
            }
            if batches[-1]["batch_id"]:
                result["batch_id"] = batches[-1]["batch_id"]
            feedback_choice_events = [
                ev
                for ev in actions
                if ev.event_type == "feedback" and not ev.expired_approval and ev.choices
            ]
            feedback_choices = _merge_choices(feedback_choice_events)
            if last.event_type == "approved":
                if current_revision and last.revision == current_revision:
                    # A correction or a version change starts a fresh set of decisions.
                    approvals = []
                    for ev in reversed(actions):
                        if ev.event_type != "approved" or ev.revision != current_revision:
                            break
                        approvals.append(ev)
                    current_fb_choices = [
                        ev
                        for ev in feedback_choice_events
                        if ev.revision == current_revision
                    ]
                    choice_sources = (
                        current_fb_choices + approvals[::-1]
                        if current_fb_choices
                        else approvals[::-1]
                    )
                    result.update(
                        status="approved",
                        revision=current_revision,
                        choices=_merge_choices(choice_sources),
                    )
                else:
                    result.update(
                        approval_invalidated="artifact_changed",
                        approved_revision=last.revision,
                        revision=current_revision,
                    )
                    if feedback_choices:
                        result["choices"] = feedback_choices
            else:
                if any(ev.event_type == "approved" for ev in actions):
                    result["approval_invalidated"] = "later_feedback"
                elif any(ev.expired_approval for ev in actions):
                    result["approval_invalidated"] = "daemon_restarted"
                if feedback_choices:
                    result["choices"] = feedback_choices
            # Build the result before committing. On failure the queue stays retryable.
            await run_history(History.delivered, actions)
            delivered_ids = [
                ev.history_id for ev in actions if ev.history_id is not None
            ]
            if delivered_ids:
                _broadcast(session, "history_delivered", {"ids": delivered_ids})
            session.last_feedback_delivered_at = time.time()
            if result["status"] == "approved":
                session.pending_close = False
            if session.pending_close:
                session.event_signal.set()
            else:
                session.event_signal.clear()
            return result

        if session.pending_close:
            session.pending_close = False
            session.event_signal.clear()
            return {"status": "closed", "file": str(session.file_path)}

        session.event_signal.clear()
        return None

    async def file_watcher_loop() -> None:
        while not local_shutdown_event.is_set():
            await asyncio.sleep(max(0.05, resolved_watch_interval))
            for session in list(sessions.values()):
                if session.sse_queues:
                    cur_status = session.agent_status()
                    if (
                        session.last_broadcast_status is not None
                        and cur_status != session.last_broadcast_status
                    ):
                        broadcast_status(session)

                try:
                    stat_result = os.stat(session.file_path)
                except FileNotFoundError:
                    continue
                except OSError:
                    continue

                if (
                    session.last_mtime_ns is not None
                    and session.last_size is not None
                    and (
                        stat_result.st_mtime_ns != session.last_mtime_ns
                        or stat_result.st_size != session.last_size
                    )
                ):
                    if stat_result.st_size == 0:
                        continue
                    session.last_mtime_ns = stat_result.st_mtime_ns
                    session.last_size = stat_result.st_size
                    with contextlib.suppress(sqlite3.Error):
                        async with session.history_lock:
                            current_revision = _artifact_revision(session.file_path)
                            if current_revision:
                                await _expire_stale_locked(session, current_revision)
                    _broadcast(
                        session,
                        "reload",
                        {
                            "ts": time.time(),
                            "script_count": _read_script_count(session),
                            "allow_local_js": session.allow_local_js,
                        },
                    )
                elif session.last_mtime_ns is None:
                    session.last_mtime_ns = stat_result.st_mtime_ns
                    session.last_size = stat_result.st_size

    async def idle_shutdown_loop() -> None:
        if resolved_idle_timeout <= 0:
            return
        check_interval = min(60.0, max(0.5, resolved_idle_timeout / 4.0))
        while True:
            await asyncio.sleep(check_interval)
            has_viewers = any(len(s.sse_queues) > 0 for s in sessions.values())
            has_pollers = any(s.active_poll_id is not None for s in sessions.values())
            if has_viewers or has_pollers:
                touch_activity()
                continue
            if (time.monotonic() - last_activity["ts"]) > resolved_idle_timeout:
                if shutdown_callback is not None:
                    shutdown_callback()
                return

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        watcher_task = asyncio.create_task(file_watcher_loop())
        idle_task = asyncio.create_task(idle_shutdown_loop())
        try:
            yield
        finally:
            local_shutdown_event.set()
            watcher_task.cancel()
            idle_task.cancel()
            for session in list(sessions.values()):
                if session.close_timer is not None and not session.close_timer.done():
                    session.close_timer.cancel()
            await asyncio.gather(watcher_task, idle_task, return_exceptions=True)

    app = FastAPI(title="Spotter Daemon", lifespan=lifespan)

    @app.exception_handler(sqlite3.Error)
    async def history_error(_request: Request, _exc: sqlite3.Error) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": "History database unavailable. Please retry."},
        )

    @app.middleware("http")
    async def validate_host(request: Request, call_next: Callable[[Request], Any]) -> Any:
        host = request.headers.get("host", "").strip().lower()
        if host not in allowed_hosts:
            return JSONResponse({"detail": "Forbidden host"}, status_code=403)
        return await call_next(request)

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "pid": os.getpid(), "port": port, "code_hash": daemon_code_hash}

    @app.post("/api/sessions/open", dependencies=[Depends(verify_api_auth)])
    async def open_session(req: OpenSessionRequest) -> dict[str, Any]:
        if not req.path.strip() or "\x00" in req.path:
            raise HTTPException(status_code=400, detail="Invalid file path")
        if (req.project and "\x00" in req.project) or (
            req.conversation_id and "\x00" in req.conversation_id
        ):
            raise HTTPException(status_code=400, detail="Invalid dialog metadata")
        project = (req.project or "").strip()
        conversation_id = (req.conversation_id or "").strip()
        try:
            resolved = Path(req.path).expanduser().resolve()
            exists_and_file = resolved.exists() and resolved.is_file()
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="Permission denied") from exc
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=403, detail="Invalid file path") from exc
        if not exists_and_file:
            raise HTTPException(status_code=404, detail=f"File not found: {resolved}")
        if resolved.suffix.lower() not in ALLOWED_HTML_EXTENSIONS:
            raise HTTPException(
                status_code=403,
                detail="Only HTML artifact files (.html, .htm, .xhtml) are allowed",
            )

        sid = compute_session_id(resolved)
        try:
            stat_result = os.stat(resolved)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"File not found: {resolved}") from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="Permission denied") from exc
        except OSError as exc:
            raise HTTPException(status_code=403, detail="Invalid file path") from exc
        session = sessions.get(sid)
        if session is None:
            session = SessionState(
                session_id=sid,
                file_path=resolved,
                last_mtime_ns=stat_result.st_mtime_ns,
                last_size=stat_result.st_size,
                raw_secret=secrets.token_urlsafe(24),
                channel_token=secrets.token_urlsafe(24),
            )
            if await run_history(History.pending_ids, session):
                session.event_signal.set()
            # A concurrent open may already have published the live queue.
            session = sessions.setdefault(sid, session)
        else:
            changed = (
                session.last_mtime_ns is not None
                and session.last_size is not None
                and (
                    stat_result.st_mtime_ns != session.last_mtime_ns
                    or stat_result.st_size != session.last_size
                )
            )
            session.file_path = resolved
            session.last_mtime_ns = stat_result.st_mtime_ns
            session.last_size = stat_result.st_size
            if not session.raw_secret:
                session.raw_secret = secrets.token_urlsafe(24)
            if not session.channel_token:
                session.channel_token = secrets.token_urlsafe(24)
            if session.close_timer is not None and not session.close_timer.done():
                session.close_timer.cancel()
                session.close_timer = None
            if not session.sse_queues:
                session.had_viewer = False
            session.pending_close = False
            if changed:
                async with session.history_lock:
                    current_revision = _artifact_revision(session.file_path)
                    if current_revision:
                        await _expire_stale_locked(session, current_revision)
            if changed and session.sse_queues:
                _broadcast(
                    session,
                    "reload",
                    {
                        "ts": time.time(),
                        "script_count": _read_script_count(session),
                        "allow_local_js": session.allow_local_js,
                    },
                )

        if not req.restore:
            report_title = await asyncio.to_thread(_read_html_title, resolved)

            async with session.history_lock:
                await run_history(
                    History.register_report,
                    session,
                    title=report_title,
                    project=project,
                )
                if req.tool and conversation_id:
                    await run_history(
                        History.link_dialog,
                        session,
                        project=project,
                        tool=req.tool,
                        conversation_id=conversation_id,
                    )

        _prune_launch_keys()
        launch_key = secrets.token_urlsafe(32)
        launch_keys[launch_key] = (sid, time.monotonic() + _LAUNCH_KEY_TTL)

        return {
            "session_id": sid,
            "file": str(resolved),
            "url": f"http://127.0.0.1:{port}/view/{sid}?k={launch_key}",
            "has_active_viewers": len(session.sse_queues) > 0,
        }

    @app.get("/api/reports", dependencies=[Depends(verify_api_auth)])
    async def list_reports_api(
        project: str | None = Query(default=None),
        q: str | None = Query(default=None),
        limit: int = Query(default=50),
    ) -> dict[str, Any]:
        clamped = max(1, min(limit, 500))
        reports = await run_history(
            History.list_reports,
            project=project,
            query=q,
            limit=clamped,
        )
        return {"reports": reports}

    @app.get("/api/sessions/{session_id}/dialogs", dependencies=[Depends(verify_api_auth)])
    async def read_dialogs(session_id: str) -> dict[str, Any]:
        session = get_session_or_404(session_id)
        dialogs = await run_history(History.dialogs, session)
        return {"file": str(session.file_path), "dialogs": dialogs}

    @app.get("/view/{session_id}")
    async def view_session(
        session_id: str,
        request: Request,
        k: str | None = Query(default=None),
    ) -> Any:
        session = get_session_or_404(session_id)
        if k is not None:
            _prune_launch_keys()
            entry = launch_keys.get(k)
            if entry is None or entry[0] != session_id or entry[1] < time.monotonic():
                if _has_valid_viewer_auth(request):
                    touch_activity()
                    return RedirectResponse(url=f"/view/{session_id}", status_code=303)
                raise HTTPException(status_code=403, detail="Invalid or expired launch key")
            launch_keys.pop(k, None)
            touch_activity()
            cookie_val = request.cookies.get(view_cookie_name, "")
            has_valid_cookie = bool(cookie_val) and any(
                hmac.compare_digest(cookie_val, existing) for existing in browser_sessions
            )
            resp = RedirectResponse(url=f"/view/{session_id}", status_code=303)
            if not has_valid_cookie:
                browser_token = secrets.token_urlsafe(32)
                browser_sessions.append(browser_token)
                resp.set_cookie(
                    key=view_cookie_name,
                    value=browser_token,
                    httponly=True,
                    samesite="strict",
                    path="/",
                )
            return resp

        require_viewer_auth(request)
        touch_activity()
        shell_html = cached_shell_html
        initial_status = session.agent_status()
        session.last_broadcast_status = initial_status
        async with session.history_lock:
            current_revision = _artifact_revision(session.file_path)
            if current_revision:
                await _expire_stale_locked(session, current_revision)
            records = await run_history(History.entries, session)
            pending_ids = await run_history(History.pending_ids, session)
            item_replies = await run_history(History.replies, session)
        bootstrap = {
            "sessionId": session.session_id,
            "rawBasePath": f"/raw-s/{session.session_id}/{session.raw_secret}/",
            "fileName": session.file_path.name,
            "filePath": str(session.file_path),
            "token": viewer_token,
            "channelToken": session.channel_token,
            "initialStatus": initial_status,
            "allowLocalJs": session.allow_local_js,
            "scriptCount": _read_script_count(session),
            "agentMessages": [r for r in records if r["kind"] == "agent"],
            "sentHistory": [r for r in records if r["kind"] != "agent"],
            "pendingIds": pending_ids,
            "itemReplies": item_replies,
        }
        bootstrap_json = json.dumps(bootstrap, ensure_ascii=False).replace("<", "\\u003c")
        rendered = shell_html.replace("__SPOTTER_BOOTSTRAP_DATA__", bootstrap_json, 1)
        return HTMLResponse(
            content=rendered,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": _build_shell_csp(port),
                "X-Content-Type-Options": "nosniff",
                "X-DNS-Prefetch-Control": "off",
                "Referrer-Policy": "no-referrer",
            },
        )

    def _serve_raw_html(session: SessionState) -> HTMLResponse:
        try:
            is_file = session.file_path.is_file()
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="Permission denied") from exc
        except OSError as exc:
            raise HTTPException(status_code=404, detail="Artifact file not found on disk") from exc
        if not is_file:
            raise HTTPException(status_code=404, detail="Artifact file not found on disk")

        touch_activity()
        try:
            contents = session.file_path.read_bytes()
            html_text = contents.decode("utf-8", errors="replace")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Artifact file not found on disk") from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="Permission denied") from exc
        except OSError as exc:
            raise HTTPException(status_code=404, detail="Artifact file not found on disk") from exc
        html_text = _neutralize_meta_refresh(html_text)
        inject_js = cached_inject_js.replace(
            '"__SPOTTER_CHANNEL_TOKEN__"',
            json.dumps(session.channel_token),
            1,
        ).replace("__SPOTTER_REVISION__", hashlib.sha256(contents).hexdigest(), 1)
        nonce = None if session.allow_local_js else secrets.token_urlsafe(16)
        rendered = _inject_script_into_html(
            html_text,
            inject_js,
            nonce=nonce,
            prefer_head=True,
        )
        csp = _build_artifact_csp(port, allow_local_js=session.allow_local_js, nonce=nonce)
        return HTMLResponse(
            content=rendered,
            headers={
                "Content-Security-Policy": csp,
                "X-Content-Type-Options": "nosniff",
                "X-DNS-Prefetch-Control": "off",
                "Referrer-Policy": "no-referrer",
                "Cache-Control": "no-store",
            },
        )

    def _serve_raw_asset(session: SessionState, asset_path: str) -> FileResponse:
        if not asset_path or "\x00" in asset_path or asset_path.startswith("/") or "\\" in asset_path:
            raise HTTPException(status_code=403, detail="Invalid asset path")

        parts = Path(asset_path).parts
        if not parts or any(part in ("", ".", "..") or part.startswith(".") for part in parts):
            raise HTTPException(status_code=403, detail="Forbidden asset path")

        try:
            base_dir = session.file_path.parent.resolve()
            candidate = (base_dir / asset_path).resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=403, detail="Invalid asset path") from exc
        if not candidate.is_relative_to(base_dir):
            raise HTTPException(status_code=403, detail="Path escapes artifact directory")

        rel_parts = candidate.relative_to(base_dir).parts
        if not rel_parts or any(part in ("", ".", "..") or part.startswith(".") for part in rel_parts):
            raise HTTPException(status_code=403, detail="Forbidden asset path")

        if candidate.suffix.lower() not in ALLOWED_ASSET_EXTENSIONS:
            raise HTTPException(status_code=403, detail="Disallowed asset file type")

        try:
            is_regular = candidate.is_file()
        except OSError as exc:
            raise HTTPException(status_code=403, detail="Invalid asset path") from exc
        if not is_regular:
            raise HTTPException(status_code=404, detail="Asset not found")

        return FileResponse(
            path=candidate,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": _build_asset_csp(port),
                "X-Content-Type-Options": "nosniff",
                "X-DNS-Prefetch-Control": "off",
                "Referrer-Policy": "no-referrer",
            },
        )

    @app.get("/raw/{session_id}")
    async def raw_redirect(session_id: str, request: Request) -> RedirectResponse:
        get_session_or_404(session_id)
        require_viewer_auth(request)
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(url=f"/raw/{session_id}/{query}", status_code=307)

    @app.get("/raw-s/{session_id}/{raw_secret}")
    async def raw_redirect_secret(
        session_id: str,
        raw_secret: str,
        request: Request,
    ) -> RedirectResponse:
        session = get_session_or_404(session_id)
        if not session.raw_secret or not hmac.compare_digest(raw_secret, session.raw_secret):
            raise HTTPException(status_code=403, detail="Forbidden")
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(url=f"/raw-s/{session_id}/{raw_secret}/{query}", status_code=307)

    @app.get("/raw-s/{session_id}/{raw_secret}/")
    async def raw_html_secret(session_id: str, raw_secret: str) -> HTMLResponse:
        session = get_session_or_404(session_id)
        if not session.raw_secret or not hmac.compare_digest(raw_secret, session.raw_secret):
            raise HTTPException(status_code=403, detail="Forbidden")
        return _serve_raw_html(session)

    @app.get("/raw-s/{session_id}/{raw_secret}/{asset_path:path}")
    async def raw_asset_secret(session_id: str, raw_secret: str, asset_path: str) -> FileResponse:
        session = get_session_or_404(session_id)
        if not session.raw_secret or not hmac.compare_digest(raw_secret, session.raw_secret):
            raise HTTPException(status_code=403, detail="Forbidden")
        return _serve_raw_asset(session, asset_path)

    @app.get("/raw/{session_id}/")
    async def raw_html(session_id: str, request: Request) -> HTMLResponse:
        session = get_session_or_404(session_id)
        require_viewer_auth(request)
        return _serve_raw_html(session)

    @app.get("/raw/{session_id}/{asset_path:path}")
    async def raw_asset(session_id: str, asset_path: str, request: Request) -> FileResponse:
        session = get_session_or_404(session_id)
        require_viewer_auth(request)
        return _serve_raw_asset(session, asset_path)

    @app.get("/events/{session_id}", dependencies=[Depends(verify_sse_auth)])
    async def events_stream(session_id: str, request: Request) -> StreamingResponse:
        session = get_session_or_404(session_id)
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=128)

        async def _schedule_close_if_empty() -> None:
            try:
                await asyncio.sleep(max(0.0, resolved_close_grace))
                if len(session.sse_queues) == 0 and session.had_viewer:
                    session.had_viewer = False
                    session.pending_close = True
                    session.event_signal.set()
            except asyncio.CancelledError:
                return

        async def event_generator() -> AsyncIterator[str]:
            session.sse_queues.add(queue)
            session.had_viewer = True
            if session.close_timer is not None and not session.close_timer.done():
                session.close_timer.cancel()
                session.close_timer = None
            session.pending_close = False

            try:
                initial_status = session.agent_status()
                session.last_broadcast_status = initial_status
                yield _format_sse("agent_status", {"status": initial_status})
                yield _format_sse(
                    "settings",
                    {
                        "allow_local_js": session.allow_local_js,
                        "script_count": _read_script_count(session),
                    },
                )
                while not local_shutdown_event.is_set():
                    if await request.is_disconnected():
                        break
                    queue_wait = asyncio.create_task(queue.get())
                    shutdown_wait = asyncio.create_task(local_shutdown_event.wait())
                    try:
                        done, _pending = await asyncio.wait(
                            {queue_wait, shutdown_wait},
                            timeout=15.0,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        for task in (queue_wait, shutdown_wait):
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(queue_wait, shutdown_wait, return_exceptions=True)

                    if local_shutdown_event.is_set():
                        break
                    if queue_wait in done and not queue_wait.cancelled():
                        event_name, payload = queue_wait.result()
                        yield _format_sse(event_name, payload)
                    elif not done:
                        yield ": ping\n\n"
            finally:
                session.sse_queues.discard(queue)
                touch_activity()
                if (
                    not local_shutdown_event.is_set()
                    and len(session.sse_queues) == 0
                    and session.had_viewer
                ):
                    if session.close_timer is not None and not session.close_timer.done():
                        session.close_timer.cancel()
                    session.close_timer = asyncio.create_task(_schedule_close_if_empty())

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/sessions/{session_id}/settings", dependencies=[Depends(verify_viewer_api_auth)])
    async def update_settings(session_id: str, req: SessionSettingsRequest) -> dict[str, Any]:
        session = get_session_or_404(session_id)
        session.allow_local_js = bool(req.allow_local_js)
        script_count = _read_script_count(session)
        payload = {
            "allow_local_js": session.allow_local_js,
            "script_count": script_count,
        }
        _broadcast(session, "settings", payload)
        return {"ok": True, **payload}

    @app.get("/api/sessions/{session_id}/history", dependencies=[Depends(verify_api_auth)])
    async def read_history(session_id: str) -> dict[str, Any]:
        return await document_history(get_session_or_404(session_id), clear=False)

    @app.post("/api/sessions/{session_id}/history/clear", dependencies=[Depends(verify_viewer_api_auth)])
    async def clear_history(
        session_id: str, req: ClearHistoryRequest | None = None
    ) -> dict[str, Any]:
        return await document_history(
            get_session_or_404(session_id),
            clear=True,
            through=req.through if req is not None else None,
        )

    @app.post("/api/history", dependencies=[Depends(verify_api_auth)])
    async def history_by_path(req: HistoryRequest) -> dict[str, Any]:
        path = Path(req.path)
        if not path.is_absolute() or "\x00" in req.path:
            raise HTTPException(status_code=400, detail="Expected an absolute history path")
        sid = compute_session_id(path)
        # Never register removed documents as viewable sessions.
        session = sessions.get(sid)
        if session is None or session.file_path != path:
            session = SessionState(session_id=sid, file_path=path)
        return await document_history(session, clear=req.clear)

    async def document_history(
        session: SessionState, *, clear: bool, through: int | None = None
    ) -> dict[str, Any]:
        if not clear:
            entries = await run_history(History.entries, session)
            pending_ids = await run_history(History.pending_ids, session)
            replies = await run_history(History.replies, session)
            return {
                "file": str(session.file_path),
                "entries": entries,
                "pending_ids": pending_ids,
                "replies": replies,
            }
        async with session.history_lock:
            cleared_through, cleared_pending = await run_history(
                History.clear, session, through=through
            )
            has_remaining = bool(await run_history(History.pending_ids, session))
            if not session.pending_close and not has_remaining:
                session.event_signal.clear()
        _broadcast(session, "history_cleared", {"through": cleared_through})
        return {"through": cleared_through, "cleared_pending": cleared_pending}

    async def enqueue_batch(session: SessionState, batch: SentBatch) -> dict[str, Any]:
        async with session.history_lock:
            try:
                record = await run_history(
                    History.append, session, batch, daemon_id=daemon_instance_id
                )
            except asyncio.CancelledError:
                # If the worker thread committed SQLite just as this task was cancelled,
                # wake any waiting poller so it re-checks SQLite immediately.
                session.event_signal.set()
                raise
            session.event_signal.set()
        return {"ok": True, "batch": record}

    @app.post("/api/sessions/{session_id}/feedback", dependencies=[Depends(verify_viewer_api_auth)])
    async def submit_feedback(session_id: str, req: FeedbackRequest) -> dict[str, Any]:
        session = get_session_or_404(session_id)
        general_message = req.general_message.strip()
        annotations = [item.model_dump() for item in req.annotations]
        choices = [item.model_dump() for item in req.choices]
        if not general_message and not annotations and not choices:
            raise HTTPException(status_code=400, detail="Empty feedback batch")
        revision = _artifact_revision(session.file_path)
        if not revision or (req.revision is not None and req.revision != revision):
            raise HTTPException(
                status_code=409,
                detail="Artifact changed. Review it again before sending feedback.",
            )

        batch = SentBatch(
            kind="feedback",
            general_message=general_message,
            annotations=annotations,
            choices=choices,
            revision=revision,
        )
        return await enqueue_batch(session, batch)

    @app.post("/api/sessions/{session_id}/approve", dependencies=[Depends(verify_viewer_api_auth)])
    async def approve_session(session_id: str, req: ApproveRequest) -> dict[str, Any]:
        session = get_session_or_404(session_id)
        revision = _artifact_revision(session.file_path)
        # Older API clients omit revision. Bind those approvals at submission time.
        if not revision or (req.revision is not None and req.revision != revision):
            raise HTTPException(status_code=409, detail="Artifact changed. Review it again before approving.")
        message = req.message.strip()
        annotations = [item.model_dump() for item in req.annotations]
        choices = [item.model_dump() for item in req.choices]

        batch = SentBatch(
            kind="approved",
            general_message=message,
            annotations=annotations,
            choices=choices,
            revision=revision,
        )
        return await enqueue_batch(session, batch)

    @app.get("/api/sessions/{session_id}/poll", dependencies=[Depends(verify_api_auth)])
    async def poll_session(
        session_id: str,
        request: Request,
        timeout: float = 75.0,
    ) -> dict[str, Any]:
        if not math.isfinite(timeout) or timeout < 0:
            raise HTTPException(status_code=400, detail="Invalid timeout")
        session = get_session_or_404(session_id)

        if session.active_poll_id is not None:
            prev_cancel = session.poll_cancel_events.get(session.active_poll_id)
            if prev_cancel is not None:
                prev_cancel.set()

        poll_id = uuid.uuid4().hex
        cancel_event = asyncio.Event()
        session.active_poll_id = poll_id
        session.poll_cancel_events[poll_id] = cancel_event
        broadcast_status(session)
        disconnect_task: asyncio.Task[None] | None = None

        try:
            if cancel_event.is_set():
                return {"status": "superseded", "file": str(session.file_path)}

            if await request.is_disconnected():
                return {"status": "disconnected", "file": str(session.file_path)}

            if cancel_event.is_set():
                return {"status": "superseded", "file": str(session.file_path)}

            immediate = await drain_pending_events(
                session, request, cancel_event, disconnect_task
            )
            if immediate is not None:
                return immediate

            wait_timeout = None if timeout <= 0 else timeout
            deadline = None if wait_timeout is None else (time.monotonic() + wait_timeout)
            disconnect_task = asyncio.create_task(_wait_for_disconnect(request))

            while True:
                if local_shutdown_event.is_set():
                    return {"status": "closed", "file": str(session.file_path)}

                if disconnect_task.done():
                    return {"status": "disconnected", "file": str(session.file_path)}

                if cancel_event.is_set():
                    return {"status": "superseded", "file": str(session.file_path)}

                drained = await drain_pending_events(
                    session, request, cancel_event, disconnect_task
                )
                if drained is not None:
                    return drained

                remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
                if remaining is not None and remaining <= 0.0:
                    return {"status": "waiting", "file": str(session.file_path)}

                event_wait = asyncio.create_task(session.event_signal.wait())
                cancel_wait = asyncio.create_task(cancel_event.wait())
                shutdown_wait = asyncio.create_task(local_shutdown_event.wait())
                try:
                    done, _pending = await asyncio.wait(
                        {event_wait, cancel_wait, disconnect_task, shutdown_wait},
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for task in (event_wait, cancel_wait, shutdown_wait):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(
                        event_wait, cancel_wait, shutdown_wait, return_exceptions=True
                    )

                if local_shutdown_event.is_set():
                    return {"status": "closed", "file": str(session.file_path)}

                if disconnect_task.done():
                    return {"status": "disconnected", "file": str(session.file_path)}

                if cancel_event.is_set():
                    return {"status": "superseded", "file": str(session.file_path)}

                if not done:
                    return {"status": "waiting", "file": str(session.file_path)}
        finally:
            if disconnect_task is not None:
                if not disconnect_task.done():
                    disconnect_task.cancel()
                await asyncio.gather(disconnect_task, return_exceptions=True)
            session.poll_cancel_events.pop(poll_id, None)
            if session.active_poll_id == poll_id:
                session.active_poll_id = None
            broadcast_status(session)
            touch_activity()

    @app.post("/api/sessions/{session_id}/say", dependencies=[Depends(verify_api_auth)])
    async def say_to_session(session_id: str, req: SayRequest) -> dict[str, Any]:
        session = get_session_or_404(session_id)
        text = req.message.strip()
        if not text:
            raise HTTPException(status_code=400, detail="Message cannot be empty")
        msg = AgentMessage(text=text, ts=time.time())
        async with session.history_lock:
            record = await run_history(History.append, session, msg)
        _broadcast(session, "agent_message", record)
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/reply", dependencies=[Depends(verify_api_auth)])
    async def reply_to_item(session_id: str, req: ReplyRequest) -> dict[str, Any]:
        session = get_session_or_404(session_id)
        item_id = req.item_id.strip()
        text = req.message.strip()
        if not item_id:
            raise HTTPException(status_code=400, detail="Item ID cannot be empty")
        if not text:
            raise HTTPException(status_code=400, detail="Message cannot be empty")
        for raw_target in req.changed_targets:
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_target):
                raise HTTPException(
                    status_code=400, detail="Changed target ID contains invalid control characters"
                )
        async with session.history_lock:
            try:
                reply = await run_history(
                    History.add_reply,
                    session,
                    item_id=item_id,
                    message=text,
                    status=req.status,
                    changed_targets=req.changed_targets,
                )
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not reply["duplicate"]:
            _broadcast(session, "item_reply", reply)
        return {"ok": True, "reply": reply}

    @app.post("/api/shutdown", dependencies=[Depends(verify_api_auth)])
    async def shutdown() -> dict[str, Any]:
        if shutdown_callback is not None:
            loop = asyncio.get_running_loop()
            loop.call_soon(shutdown_callback)
        return {"ok": True}

    return app


def _daemon_json_lock_path(spotter_home: Path) -> Path:
    return spotter_home / "daemon_json.lock"


def _write_daemon_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    lock_path = _daemon_json_lock_path(path.parent)
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, indent=2)
                    handle.write("\n")
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, path)
            except BaseException:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
                raise
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def run_daemon() -> None:
    """Start the background uvicorn daemon and publish ~/.spotter/daemon.json."""
    spotter_home = get_spotter_home()
    ensure_private_home(spotter_home)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    sock.setblocking(False)
    port = int(sock.getsockname()[1])
    token = secrets.token_urlsafe(32)

    info_path = daemon_json_path()
    _write_daemon_json_atomic(
        info_path,
        {
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": port,
            "token": token,
            "started_at": int(time.time()),
        },
    )

    async def _serve() -> None:
        loop = asyncio.get_running_loop()
        shutdown_event = asyncio.Event()
        server_ref: dict[str, uvicorn.Server] = {}

        def trigger_shutdown() -> None:
            shutdown_event.set()
            server = server_ref.get("server")
            if server is not None:
                server.should_exit = True

        app = create_app(
            token=token,
            port=port,
            shutdown_callback=trigger_shutdown,
            shutdown_event=shutdown_event,
        )
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            access_log=False,
            log_level="warning",
            timeout_graceful_shutdown=2.0,
        )
        server = uvicorn.Server(config)
        orig_handle_exit = server.handle_exit

        def _handle_exit(sig: int, frame: Any) -> None:
            orig_handle_exit(sig, frame)
            loop.call_soon_threadsafe(shutdown_event.set)

        server.handle_exit = _handle_exit  # type: ignore[method-assign]
        server_ref["server"] = server
        await server.serve(sockets=[sock])

    try:
        asyncio.run(_serve())
    finally:
        lock_path = _daemon_json_lock_path(spotter_home)
        with (
            contextlib.suppress(OSError, ValueError, AttributeError),
            open(lock_path, "a+", encoding="utf-8") as lock_file,
        ):
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                if info_path.exists():
                    existing = json.loads(info_path.read_text(encoding="utf-8"))
                    if existing.get("pid") == os.getpid():
                        info_path.unlink()
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            sock.close()


if __name__ == "__main__":
    run_daemon()
