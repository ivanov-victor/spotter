"""FastAPI daemon, session manager, file watcher, and security layer for Spotter."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse

from spotter.models import (
    AgentMessage,
    ApproveRequest,
    FeedbackRequest,
    OpenSessionRequest,
    PollEvent,
    SayRequest,
    SentBatch,
    SessionSettingsRequest,
    SessionState,
)

ASSETS_DIR = Path(__file__).resolve().parent / "assets"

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

_BODY_CLOSE_RE = re.compile(r"</body>", re.IGNORECASE)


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
        return float(raw)
    except ValueError:
        return default


class _ArtifactScriptCounter(HTMLParser):
    """Count executable script tags, inline event handlers, and javascript: URLs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._inspect(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._inspect(tag, attrs)

    def _inspect(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            self.count += 1
        for name, value in attrs:
            lower_name = name.lower()
            if lower_name.startswith("on"):
                self.count += 1
            elif lower_name in ("href", "src", "action") and value:
                if value.strip().lower().startswith("javascript:"):
                    self.count += 1


def count_artifact_scripts(html_text: str) -> int:
    """Count scripts/inline handlers in an HTML artifact without false positives in text."""
    parser = _ArtifactScriptCounter()
    with contextlib.suppress(Exception):
        parser.feed(html_text)
        parser.close()
    return parser.count


def _build_artifact_csp(port: int, *, allow_local_js: bool, nonce: str | None) -> str:
    """Build local-only CSP for sandboxed iframe (explicit loopback origins, not 'self')."""
    local_origins = f"http://127.0.0.1:{port} http://localhost:{port}"
    if allow_local_js:
        script_src = f"script-src {local_origins} 'unsafe-inline'"
    else:
        script_src = f"script-src 'nonce-{nonce}'"
    return (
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


def _merge_choices(events: list[PollEvent]) -> list[dict[str, Any]]:
    """Merge selected choices across events, keeping latest pick per radio group."""
    merged: list[dict[str, Any]] = []
    index_by_key: dict[tuple[str, ...], int] = {}
    for ev in events:
        for choice in ev.choices:
            group = (choice.get("group") or "").strip()
            question = (choice.get("question") or "").strip()
            label = (choice.get("label") or "").strip()
            value = (choice.get("value") or "").strip()
            if not label:
                continue
            key: tuple[str, ...]
            if group:
                key = ("group", group, question)
            else:
                key = ("item", question, label, value)
            if key in index_by_key:
                merged[index_by_key[key]] = choice
            else:
                index_by_key[key] = len(merged)
                merged.append(choice)
    return merged


def _inject_script_into_html(html_text: str, script_js: str, *, nonce: str | None = None) -> str:
    """Inline inject.js into HTML before the last </body> tag or at EOF."""
    safe_js = script_js.replace("</script", "<\\/script")
    nonce_attr = f' nonce="{nonce}"' if nonce else ""
    tag = f"<script data-spotter-injected{nonce_attr}>\n{safe_js}\n</script>"
    matches = list(_BODY_CLOSE_RE.finditer(html_text))
    if matches:
        last_match = matches[-1]
        idx = last_match.start()
        return f"{html_text[:idx]}{tag}\n{html_text[idx:]}"
    return f"{html_text}\n{tag}\n"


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

    sessions: dict[str, SessionState] = {}
    last_activity: dict[str, float] = {"ts": time.monotonic()}
    allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

    def touch_activity() -> None:
        last_activity["ts"] = time.monotonic()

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

    def verify_sse_auth(request: Request, token_param: str = Query(..., alias="token")) -> None:
        check_origin(request)
        if not token_param or not hmac.compare_digest(token_param, token):
            raise HTTPException(status_code=401, detail="Invalid or missing token")
        touch_activity()

    def get_session_or_404(session_id: str) -> SessionState:
        session = sessions.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        return session

    def broadcast_status(session: SessionState) -> None:
        _broadcast(session, "agent_status", {"status": session.agent_status()})

    def _read_script_count(session: SessionState) -> int:
        try:
            text = session.file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return 0
        return count_artifact_scripts(text)

    def drain_pending_events(session: SessionState) -> dict[str, Any] | None:
        """Drain queued events, merging consecutive feedback batches cleanly."""
        if not session.pending_events:
            session.event_signal.clear()
            return None

        events = list(session.pending_events)
        session.pending_events.clear()
        session.event_signal.clear()

        approved_events = [ev for ev in events if ev.event_type == "approved"]
        feedback_events = [ev for ev in events if ev.event_type == "feedback"]
        closed_events = [ev for ev in events if ev.event_type == "closed"]

        if approved_events:
            combined_events = [ev for ev in events if ev.event_type in ("feedback", "approved")]
            messages = [ev.general_message.strip() for ev in combined_events if ev.general_message.strip()]
            annotations = [ann for ev in combined_events for ann in ev.annotations]
            choices = _merge_choices(combined_events)
            session.last_feedback_delivered_at = time.time()
            return {
                "status": "approved",
                "file": str(session.file_path),
                "general_message": "\n\n".join(messages),
                "annotations": annotations,
                "choices": choices,
            }

        if feedback_events:
            if closed_events:
                # Preserve tab-close notification for the next poll cycle after feedback is handled.
                session.pending_events.append(closed_events[-1])
                session.event_signal.set()
            messages = [ev.general_message.strip() for ev in feedback_events if ev.general_message.strip()]
            annotations = [ann for ev in feedback_events for ann in ev.annotations]
            choices = _merge_choices(feedback_events)
            session.last_feedback_delivered_at = time.time()
            return {
                "status": "feedback",
                "file": str(session.file_path),
                "general_message": "\n\n".join(messages),
                "annotations": annotations,
                "choices": choices,
            }

        if closed_events:
            return {
                "status": "closed",
                "file": str(session.file_path),
            }

        return None

    async def file_watcher_loop() -> None:
        while True:
            await asyncio.sleep(max(0.05, resolved_watch_interval))
            for session in list(sessions.values()):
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
                    session.last_mtime_ns = stat_result.st_mtime_ns
                    session.last_size = stat_result.st_size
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
        check_interval = min(60.0, max(0.5, resolved_idle_timeout / 4.0))
        while True:
            await asyncio.sleep(check_interval)
            if resolved_idle_timeout <= 0:
                continue
            has_viewers = any(len(s.sse_queues) > 0 for s in sessions.values())
            has_pollers = any(s.active_poll_id is not None for s in sessions.values())
            if not has_viewers and not has_pollers:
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
            watcher_task.cancel()
            idle_task.cancel()
            for session in list(sessions.values()):
                if session.close_timer is not None and not session.close_timer.done():
                    session.close_timer.cancel()
            await asyncio.gather(watcher_task, idle_task, return_exceptions=True)

    app = FastAPI(title="Spotter Daemon", lifespan=lifespan)

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "pid": os.getpid(), "port": port}

    @app.post("/api/sessions/open", dependencies=[Depends(verify_api_auth)])
    async def open_session(req: OpenSessionRequest) -> dict[str, Any]:
        resolved = Path(req.path).expanduser().resolve()
        if not resolved.exists() or not resolved.is_file():
            raise HTTPException(status_code=404, detail=f"File not found: {resolved}")

        sid = compute_session_id(resolved)
        stat_result = os.stat(resolved)
        session = sessions.get(sid)
        if session is None:
            session = SessionState(
                session_id=sid,
                file_path=resolved,
                last_mtime_ns=stat_result.st_mtime_ns,
                last_size=stat_result.st_size,
            )
            sessions[sid] = session
        else:
            session.file_path = resolved
            session.last_mtime_ns = stat_result.st_mtime_ns
            session.last_size = stat_result.st_size
            session.pending_events = [
                ev for ev in session.pending_events if ev.event_type != "closed"
            ]
            if not session.pending_events:
                session.event_signal.clear()

        return {
            "session_id": sid,
            "file": str(resolved),
            "url": f"http://127.0.0.1:{port}/view/{sid}",
            "has_active_viewers": len(session.sse_queues) > 0,
        }

    @app.get("/view/{session_id}")
    async def view_session(session_id: str) -> HTMLResponse:
        session = get_session_or_404(session_id)
        touch_activity()
        shell_html = (ASSETS_DIR / "shell.html").read_text(encoding="utf-8")
        bootstrap = {
            "sessionId": session.session_id,
            "fileName": session.file_path.name,
            "filePath": str(session.file_path),
            "token": token,
            "initialStatus": session.agent_status(),
            "allowLocalJs": session.allow_local_js,
            "scriptCount": _read_script_count(session),
            "agentMessages": [asdict(m) for m in session.agent_messages],
            "sentHistory": [asdict(b) for b in session.sent_history],
        }
        bootstrap_json = json.dumps(bootstrap, ensure_ascii=False).replace("</", "<\\/")
        rendered = shell_html.replace("__SPOTTER_BOOTSTRAP_DATA__", bootstrap_json, 1)
        return HTMLResponse(content=rendered, headers={"Cache-Control": "no-store"})

    @app.get("/raw/{session_id}")
    async def raw_redirect(session_id: str, request: Request) -> RedirectResponse:
        get_session_or_404(session_id)
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(url=f"/raw/{session_id}/{query}", status_code=307)

    @app.get("/raw/{session_id}/")
    async def raw_html(session_id: str) -> HTMLResponse:
        session = get_session_or_404(session_id)
        if not session.file_path.is_file():
            raise HTTPException(status_code=404, detail="Artifact file not found on disk")

        html_text = session.file_path.read_text(encoding="utf-8", errors="replace")
        inject_js = (ASSETS_DIR / "inject.js").read_text(encoding="utf-8")
        nonce = None if session.allow_local_js else secrets.token_urlsafe(16)
        rendered = _inject_script_into_html(html_text, inject_js, nonce=nonce)
        csp = _build_artifact_csp(port, allow_local_js=session.allow_local_js, nonce=nonce)
        return HTMLResponse(
            content=rendered,
            headers={
                "Content-Security-Policy": csp,
                "Cache-Control": "no-store",
            },
        )

    @app.get("/raw/{session_id}/{asset_path:path}")
    async def raw_asset(session_id: str, asset_path: str) -> FileResponse:
        session = get_session_or_404(session_id)
        if not asset_path or asset_path.startswith("/") or "\\" in asset_path:
            raise HTTPException(status_code=403, detail="Invalid asset path")

        parts = Path(asset_path).parts
        if not parts or any(part in ("", ".", "..") or part.startswith(".") for part in parts):
            raise HTTPException(status_code=403, detail="Forbidden asset path")

        base_dir = session.file_path.parent.resolve()
        candidate = (base_dir / asset_path).resolve()
        if not candidate.is_relative_to(base_dir):
            raise HTTPException(status_code=403, detail="Path escapes artifact directory")

        if candidate.suffix.lower() not in ALLOWED_ASSET_EXTENSIONS:
            raise HTTPException(status_code=403, detail="Disallowed asset file type")

        if not candidate.is_file():
            raise HTTPException(status_code=404, detail="Asset not found")

        return FileResponse(
            path=candidate,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "frame-ancestors 'self';",
            },
        )

    @app.get("/events/{session_id}", dependencies=[Depends(verify_sse_auth)])
    async def events_stream(session_id: str, request: Request) -> StreamingResponse:
        session = get_session_or_404(session_id)
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=128)
        session.sse_queues.add(queue)
        session.had_viewer = True

        if session.close_timer is not None and not session.close_timer.done():
            session.close_timer.cancel()
            session.close_timer = None

        session.pending_events = [
            ev for ev in session.pending_events if ev.event_type != "closed"
        ]
        if not session.pending_events:
            session.event_signal.clear()

        async def _schedule_close_if_empty() -> None:
            try:
                await asyncio.sleep(max(0.0, resolved_close_grace))
                if len(session.sse_queues) == 0 and session.had_viewer:
                    session.had_viewer = False
                    session.pending_events.append(PollEvent(event_type="closed"))
                    session.event_signal.set()
            except asyncio.CancelledError:
                return

        async def event_generator() -> AsyncIterator[str]:
            try:
                yield _format_sse("agent_status", {"status": session.agent_status()})
                yield _format_sse(
                    "settings",
                    {
                        "allow_local_js": session.allow_local_js,
                        "script_count": _read_script_count(session),
                    },
                )
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event_name, payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield _format_sse(event_name, payload)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
            finally:
                session.sse_queues.discard(queue)
                if len(session.sse_queues) == 0 and session.had_viewer:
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

    @app.post("/api/sessions/{session_id}/settings", dependencies=[Depends(verify_api_auth)])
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

    @app.post("/api/sessions/{session_id}/feedback", dependencies=[Depends(verify_api_auth)])
    async def submit_feedback(session_id: str, req: FeedbackRequest) -> dict[str, Any]:
        session = get_session_or_404(session_id)
        general_message = req.general_message.strip()
        annotations = [item.model_dump() for item in req.annotations]
        choices = [item.model_dump() for item in req.choices]
        if not general_message and not annotations and not choices:
            raise HTTPException(status_code=400, detail="Empty feedback batch")

        batch = SentBatch(
            kind="feedback",
            general_message=general_message,
            annotations=annotations,
            choices=choices,
        )
        session.sent_history.append(batch)
        session.pending_events.append(
            PollEvent(
                event_type="feedback",
                general_message=general_message,
                annotations=annotations,
                choices=choices,
            )
        )
        session.event_signal.set()
        return {"ok": True, "batch": asdict(batch)}

    @app.post("/api/sessions/{session_id}/approve", dependencies=[Depends(verify_api_auth)])
    async def approve_session(session_id: str, req: ApproveRequest) -> dict[str, Any]:
        session = get_session_or_404(session_id)
        message = req.message.strip()
        annotations = [item.model_dump() for item in req.annotations]
        choices = [item.model_dump() for item in req.choices]

        batch = SentBatch(
            kind="approved",
            general_message=message,
            annotations=annotations,
            choices=choices,
        )
        session.sent_history.append(batch)
        session.pending_events.append(
            PollEvent(
                event_type="approved",
                general_message=message,
                annotations=annotations,
                choices=choices,
            )
        )
        session.event_signal.set()
        return {"ok": True, "batch": asdict(batch)}

    @app.get("/api/sessions/{session_id}/poll", dependencies=[Depends(verify_api_auth)])
    async def poll_session(session_id: str, timeout: float = 75.0) -> dict[str, Any]:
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

        try:
            if cancel_event.is_set():
                return {"status": "superseded", "file": str(session.file_path)}

            immediate = drain_pending_events(session)
            if immediate is not None:
                return immediate

            wait_timeout = None if timeout <= 0 else timeout
            deadline = None if wait_timeout is None else (time.monotonic() + wait_timeout)

            while True:
                if cancel_event.is_set():
                    return {"status": "superseded", "file": str(session.file_path)}

                drained = drain_pending_events(session)
                if drained is not None:
                    return drained

                remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
                if remaining is not None and remaining <= 0.0:
                    return {"status": "waiting", "file": str(session.file_path)}

                event_wait = asyncio.create_task(session.event_signal.wait())
                cancel_wait = asyncio.create_task(cancel_event.wait())
                try:
                    done, pending = await asyncio.wait(
                        {event_wait, cancel_wait},
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for task in (event_wait, cancel_wait):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(event_wait, cancel_wait, return_exceptions=True)

                if not done:
                    return {"status": "waiting", "file": str(session.file_path)}

                if cancel_event.is_set():
                    return {"status": "superseded", "file": str(session.file_path)}
        finally:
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
        session.agent_messages.append(msg)
        _broadcast(session, "agent_message", {"text": msg.text, "ts": msg.ts})
        return {"ok": True}

    @app.post("/api/shutdown", dependencies=[Depends(verify_api_auth)])
    async def shutdown() -> dict[str, Any]:
        if shutdown_callback is not None:
            loop = asyncio.get_running_loop()
            loop.call_soon(shutdown_callback)
        return {"ok": True}

    return app


def _write_daemon_json_atomic(path: Path, payload: dict[str, Any]) -> None:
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


def run_daemon() -> None:
    """Start the background uvicorn daemon and publish ~/.spotter/daemon.json."""
    spotter_home = get_spotter_home()
    spotter_home.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(spotter_home, 0o700)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    sock.setblocking(False)
    port = int(sock.getsockname()[1])
    token = secrets.token_urlsafe(32)

    server_ref: dict[str, uvicorn.Server] = {}

    def trigger_shutdown() -> None:
        server = server_ref.get("server")
        if server is not None:
            server.should_exit = True

    app = create_app(token=token, port=port, shutdown_callback=trigger_shutdown)
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        access_log=False,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    server_ref["server"] = server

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

    try:
        asyncio.run(server.serve(sockets=[sock]))
    finally:
        try:
            if info_path.exists():
                existing = json.loads(info_path.read_text(encoding="utf-8"))
                if existing.get("pid") == os.getpid():
                    info_path.unlink()
        except Exception:
            pass
        with contextlib.suppress(OSError):
            sock.close()


if __name__ == "__main__":
    run_daemon()
