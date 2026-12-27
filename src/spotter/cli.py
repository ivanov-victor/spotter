"""Stdlib-only CLI entrypoint for Spotter."""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import http.client
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from spotter import compute_code_hash, ensure_private_home, skill


def _spotter_home() -> Path:
    return Path(os.environ.get("SPOTTER_HOME", str(Path.home() / ".spotter")))


def _daemon_json_path() -> Path:
    return _spotter_home() / "daemon.json"


def _compute_session_id(resolved_path: Path) -> str:
    return hashlib.sha256(str(resolved_path).encode("utf-8")).hexdigest()[:12]


def _read_daemon_info() -> dict[str, Any] | None:
    path = _daemon_json_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not all(k in data for k in ("host", "port", "token", "pid")):
        return None
    return data


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(
    method: str,
    url: str,
    *,
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float | None = 5.0,
) -> tuple[int, dict[str, Any]]:
    headers: dict[str, str] = {}
    body: bytes | None = None
    if token is not None:
        headers["X-Spotter-Token"] = token
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            err_body = json.loads(raw)
        except ValueError:
            err_body = {"detail": raw or str(exc)}
        return exc.code, err_body


def _is_daemon_healthy(
    info: dict[str, Any],
    timeout: float = 0.5,
    *,
    check_code_hash: bool = False,
) -> bool:
    host = info.get("host")
    port = info.get("port")
    if not isinstance(host, str) or host not in ("127.0.0.1", "localhost"):
        return False
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        return False
    url = f"http://{host}:{port}/api/health"
    try:
        status, data = _http_json("GET", url, timeout=timeout)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, TypeError):
        return False
    if not (status == 200 and data.get("ok") is True and data.get("pid") == info.get("pid")):
        return False
    return not check_code_hash or data.get("code_hash") == compute_code_hash()


_DAEMON_LOG_MAX_BYTES = 5 * 1024 * 1024


def _rotate_log_if_needed(log_path: Path, max_bytes: int = _DAEMON_LOG_MAX_BYTES) -> None:
    with contextlib.suppress(OSError):
        if log_path.exists() and log_path.stat().st_size > max_bytes:
            os.replace(log_path, log_path.with_name(f"{log_path.name}.1"))


def _unlink_daemon_json_locked(home: Path) -> None:
    lock_path = home / "daemon_json.lock"
    with (
        contextlib.suppress(OSError),
        open(lock_path, "a+", encoding="utf-8") as lock_file,
    ):
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            with contextlib.suppress(OSError):
                _daemon_json_path().unlink()
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _ensure_daemon() -> dict[str, Any]:
    home = ensure_private_home(_spotter_home())
    existing = _read_daemon_info()
    if existing is not None and _is_daemon_healthy(existing, timeout=0.5, check_code_hash=True):
        return existing

    lock_path = home / "lifecycle.lock"
    log_path = home / "daemon.log"

    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            existing = _read_daemon_info()
            if existing is not None and _is_daemon_healthy(existing, timeout=0.5, check_code_hash=True):
                return existing
            if existing is not None:
                _stop_daemon_from_info(existing, home)
            elif _daemon_json_path().exists():
                _unlink_daemon_json_locked(home)

            _rotate_log_if_needed(log_path)
            with open(log_path, "ab") as log_handle:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "spotter.daemon"],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=log_handle,
                    close_fds=True,
                )

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                info = _read_daemon_info()
                if (
                    info is not None
                    and info.get("pid") == proc.pid
                    and _is_daemon_healthy(info, timeout=0.5, check_code_hash=True)
                ):
                    return info
                if proc.poll() is not None:
                    raise RuntimeError(
                        f"Spotter daemon exited early (code {proc.returncode}). Check {log_path}"
                    )
                time.sleep(0.05)

            with contextlib.suppress(OSError):
                proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=1.0)
            raise RuntimeError(f"Timed out waiting for Spotter daemon startup. Check {log_path}")
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _base_url(info: dict[str, Any]) -> str:
    return f"http://{info['host']}:{info['port']}"


def _resolve_existing_file(path_arg: str) -> Path:
    resolved = Path(path_arg).expanduser().resolve()
    if not resolved.exists() or not resolved.is_file():
        print(f"error: file not found: {resolved}", file=sys.stderr)
        raise SystemExit(1)
    return resolved


def _detect_dialog(environ: Mapping[str, str] | None = None) -> tuple[str, str] | None:
    env = os.environ if environ is None else environ
    codex_id = (env.get("CODEX_THREAD_ID") or "").strip()
    agy_id = (
        (env.get("ANTIGRAVITY_ROOT_CONVERSATION_ID") or "").strip()
        or (env.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
    )
    if codex_id and agy_id:
        if (env.get("ANTIGRAVITY_AGENT") or "").strip():
            return ("agy", agy_id)
        return ("codex", codex_id)
    if codex_id:
        return ("codex", codex_id)
    if agy_id:
        return ("agy", agy_id)
    return None


def _find_git_root(start: Path) -> Path | None:
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _detect_project_root(file_path: Path, cwd: Path | None = None) -> Path:
    resolved_file = file_path.expanduser().resolve()
    home = _spotter_home().expanduser().resolve()
    if not resolved_file.is_relative_to(home):
        file_root = _find_git_root(resolved_file.parent)
        if file_root is not None:
            return file_root
    start = (cwd if cwd is not None else Path.cwd()).resolve()
    return _find_git_root(start) or start


def _open_session(
    info: dict[str, Any],
    file_path: Path,
    include_dialog: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"path": str(file_path)}
    if include_dialog:
        detected = _detect_dialog()
        if detected is not None:
            tool, conv_id = detected
            payload["project"] = str(_detect_project_root(file_path))
            payload["tool"] = tool
            payload["conversation_id"] = conv_id
    status, data = _http_json(
        "POST",
        f"{_base_url(info)}/api/sessions/open",
        token=info["token"],
        payload=payload,
        timeout=5.0,
    )
    if status != 200:
        raise RuntimeError(f"Failed to open session ({status}): {data.get('detail', data)}")
    return data


def _format_annotations_lines(annotations: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    if not annotations:
        return lines
    lines.append(f"Annotations ({len(annotations)}):")
    for idx, ann in enumerate(annotations, start=1):
        kind = ann.get("kind", "element")
        heading = (ann.get("heading") or "").strip()
        quote = (ann.get("quote") or "").strip()
        selector = (ann.get("selector") or "").strip()
        html_snippet = (ann.get("html_snippet") or "").strip()
        comment = (ann.get("comment") or "").strip()

        header = f"{idx}. [{kind}]"
        if heading:
            header += f' Section: "{heading}"'
        lines.append(header)
        if quote:
            label = "Quote" if kind == "text" else "Text"
            lines.append(f'   {label}: "{quote}"')
        if selector:
            lines.append(f"   Selector: {selector}")
        if html_snippet:
            lines.append(f"   HTML: {html_snippet}")
        lines.append(f"   Comment: {comment}")
        if idx < len(annotations):
            lines.append("")
    return lines


def _format_choices_lines(choices: list[dict[str, Any]]) -> list[str]:
    if not choices:
        return []
    lines = [f"Selected choices ({len(choices)}):"]
    for item in choices:
        question = (item.get("question") or "").strip()
        label = (item.get("label") or "").strip()
        value = (item.get("value") or "").strip()
        prefix = f"[{question}] " if question else ""
        suffix = ""
        if value and value.lower() != "on" and value != label:
            suffix = f" (value: {value})"
        lines.append(f"- {prefix}{label}{suffix}")
    return lines


def _format_poll_output(data: dict[str, Any], file_path: Path) -> str:
    status = data.get("status", "waiting")
    abs_file = data.get("file") or str(file_path)

    if status == "waiting":
        return (
            "status: waiting\n"
            f"message: No user feedback submitted yet. Call `spotter poll {shlex.quote(str(abs_file))}` again to keep waiting."
        )

    if status == "closed":
        return (
            "status: closed\n"
            f"file: {abs_file}\n"
            "message: User closed the review tab. Stop polling unless asked to reopen."
        )

    if status == "superseded":
        return (
            "status: superseded\n"
            f"file: {abs_file}\n"
            "message: Another spotter poll took over this session."
        )

    lines = [f"status: {status}", f"file: {abs_file}"]
    if data.get("approval_invalidated") == "artifact_changed":
        lines.append(
            "message: Artifact changed since approval. Request approval of the current version."
        )
    elif data.get("approval_invalidated") == "later_feedback":
        lines.append(
            "message: Later feedback revoked approval. Request approval again."
        )
    elif data.get("approval_invalidated") == "daemon_restarted":
        lines.append("message: Approval expired on restart. Request approval again.")
    general_message = (data.get("general_message") or "").strip()
    choices = data.get("choices") or []
    annotations = data.get("annotations") or []

    if general_message:
        lines.extend(["", "General message:", general_message])
    if choices:
        lines.append("")
        lines.extend(_format_choices_lines(choices))
    if annotations:
        lines.append("")
        lines.extend(_format_annotations_lines(annotations))
    if status == "approved":
        lines.extend(["", "message: User approved the artifact. Review complete."])

    return "\n".join(lines)


def _cmd_open(args: argparse.Namespace) -> int:
    file_path = _resolve_existing_file(args.file)
    info = _ensure_daemon()
    session_data = _open_session(info, file_path, True)
    url = session_data["url"]
    has_viewers = bool(session_data.get("has_active_viewers"))

    try:
        status = skill.manage(_spotter_home(), "open")
        if status and status != "unchanged":
            print(f"skill: {status}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - Skill sync must not prevent review.
        print(f"warning: skill sync skipped: {exc}", file=sys.stderr)

    if not args.no_browser and (args.force_open or not has_viewers):
        webbrowser.open(url)

    print(
        "\n".join(
            [
                "status: opened",
                f"file: {file_path}",
                f"url: {url}",
                f"next: Run `spotter poll {shlex.quote(str(file_path))}` to wait for user feedback.",
            ]
        )
    )
    return 0


def _cmd_poll(args: argparse.Namespace) -> int:
    file_path = _resolve_existing_file(args.file)
    timeout_val = float(args.timeout)
    if not math.isfinite(timeout_val) or timeout_val < 0:
        print(f"error: invalid timeout: {args.timeout}", file=sys.stderr)
        return 1
    info = _ensure_daemon()
    sid = _compute_session_id(file_path)
    query = urllib.parse.urlencode({"timeout": str(timeout_val)})
    poll_url = f"{_base_url(info)}/api/sessions/{sid}/poll?{query}"
    http_timeout = None if timeout_val <= 0 else timeout_val + 15.0

    status, data = _http_json("GET", poll_url, token=info["token"], timeout=http_timeout)
    if status == 404:
        _open_session(info, file_path)
        status, data = _http_json("GET", poll_url, token=info["token"], timeout=http_timeout)

    if status != 200:
        print(f"error: poll failed ({status}): {data.get('detail', data)}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(_format_poll_output(data, file_path))
    return 0


def _cmd_history(args: argparse.Namespace) -> int:
    path = Path(args.file).expanduser().resolve(strict=False)
    info = _ensure_daemon()
    status, data = _http_json(
        "POST",
        f"{_base_url(info)}/api/history",
        token=info["token"],
        payload={"path": str(path), "clear": args.clear},
    )
    if status != 200:
        raise RuntimeError(f"history failed ({status}): {data.get('detail', data)}")
    if args.clear:
        cleared_pending = int(data.get("cleared_pending") or 0)
        if cleared_pending > 0:
            print(f"History and {cleared_pending} queued submission(s) cleared for {path}.")
        else:
            print(f"History cleared for {path}.")
        return 0
    print(f"History: {path} ({len(data['entries'])} entries)")
    for entry in data["entries"]:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry["ts"]))
        kind = entry["kind"]
        if kind == "approved":
            kind = "past approval, not authorization"
        print(f"\n[{stamp}] {kind}")
        message = entry.get("text") or entry.get("general_message")
        if message:
            print(message)
        for line in _format_annotations_lines(entry.get("annotations", [])):
            print(line)
        for line in _format_choices_lines(entry.get("choices", [])):
            print(line)
    return 0


def _cmd_say(args: argparse.Namespace) -> int:
    file_path = _resolve_existing_file(args.file)
    info = _ensure_daemon()
    sid = _compute_session_id(file_path)
    say_url = f"{_base_url(info)}/api/sessions/{sid}/say"

    status, data = _http_json(
        "POST",
        say_url,
        token=info["token"],
        payload={"message": args.message},
        timeout=5.0,
    )
    if status == 404:
        _open_session(info, file_path)
        status, data = _http_json(
            "POST",
            say_url,
            token=info["token"],
            payload={"message": args.message},
            timeout=5.0,
        )

    if status != 200:
        print(f"error: say failed ({status}): {data.get('detail', data)}", file=sys.stderr)
        return 1

    print("status: sent")
    return 0


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno != errno.ESRCH
    return True


def _is_spotter_daemon_pid(pid: int) -> bool:
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            check=False,
            capture_output=True,
            text=True,
            timeout=1.0,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    return bool(re.search(r"(?:^|\s)-m\s+spotter\.daemon(?:\s|$)", proc.stdout))


def _wait_for_exit(pid: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _is_pid_alive(pid)


def _stop_daemon_from_info(info: dict[str, Any], home: Path) -> bool:
    try:
        pid = int(info["pid"])
    except (KeyError, TypeError, ValueError):
        pid = -1
    if pid <= 0:
        _unlink_daemon_json_locked(home)
        return True

    verified_daemon = _is_daemon_healthy(info, timeout=0.5, check_code_hash=False)
    is_daemon = verified_daemon or (_is_pid_alive(pid) and _is_spotter_daemon_pid(pid))

    if verified_daemon:
        with contextlib.suppress(urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
            _http_json(
                "POST",
                f"{_base_url(info)}/api/shutdown",
                token=info["token"],
                timeout=1.5,
            )
        _wait_for_exit(pid, 1.5)

    if is_daemon and _is_pid_alive(pid):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
        _wait_for_exit(pid, 1.5)

    if is_daemon and _is_pid_alive(pid):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        _wait_for_exit(pid, 1.0)

    if is_daemon and _is_pid_alive(pid):
        return False

    _unlink_daemon_json_locked(home)
    return True


def _cmd_stop(_args: argparse.Namespace) -> int:
    home = ensure_private_home(_spotter_home())

    lock_path = home / "lifecycle.lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            info = _read_daemon_info()
            if info is None:
                if _daemon_json_path().exists():
                    _unlink_daemon_json_locked(home)
                print("status: stopped")
                return 0

            if not _stop_daemon_from_info(info, home):
                print(f"error: failed to stop Spotter daemon (pid {info.get('pid')})", file=sys.stderr)
                return 1

            print("status: stopped")
            return 0
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _cmd_skill(args: argparse.Namespace) -> int:
    status = skill.manage(_spotter_home(), args.skill_action, auto_update=args.auto_update)
    print(f"status: {status}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="spotter",
        description="Local visual review loop for agent-generated HTML artifacts.",
        epilog="Run 'spotter skill install' to install the shared agent skill for all projects and enable automatic updates.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    open_p = subparsers.add_parser("open", help="Open an HTML artifact in the Spotter review shell")
    open_p.add_argument("file", help="Path to the HTML file")
    open_p.add_argument("--no-browser", action="store_true", help="Do not launch a browser tab")
    open_p.add_argument("--force-open", action="store_true", help="Open a new tab even if one is active")
    open_p.set_defaults(func=_cmd_open)

    poll_p = subparsers.add_parser("poll", help="Wait for user feedback on an HTML artifact")
    poll_p.add_argument("file", help="Path to the HTML file")
    poll_p.add_argument(
        "--timeout",
        type=float,
        default=75.0,
        help="Long-poll timeout in seconds (default: 75; 0 = wait indefinitely)",
    )
    poll_p.add_argument("--json", action="store_true", help="Output raw JSON response")
    poll_p.set_defaults(func=_cmd_poll)

    history_p = subparsers.add_parser("history", help="Read a document's history without consuming feedback")
    history_p.add_argument("file", help="Path to the HTML file")
    history_p.add_argument("--clear", action="store_true", help="Clear this history and any queued pending feedback")
    history_p.set_defaults(func=_cmd_history)

    say_p = subparsers.add_parser("say", help="Send a short status message to the review sidebar")
    say_p.add_argument("file", help="Path to the HTML file")
    say_p.add_argument("message", help="Status message to display")
    say_p.set_defaults(func=_cmd_say)

    stop_p = subparsers.add_parser("stop", help="Stop the background Spotter daemon")
    stop_p.set_defaults(func=_cmd_stop)

    skill_p = subparsers.add_parser("skill", help="Manage the shared spotter agent skill")
    actions = skill_p.add_subparsers(dest="skill_action", required=True)
    actions.add_parser("install", help="Install the skill and enable automatic updates")
    actions.add_parser("update", help="Sync the installed skill once from this Spotter package")
    auto = actions.add_parser("auto-update", help="Turn automatic skill updates on or off")
    auto.add_argument("auto_update", choices=("on", "off"), help="Sync on future opens or keep manual updates only")
    skill_p.set_defaults(func=_cmd_skill, auto_update=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except BrokenPipeError:
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
