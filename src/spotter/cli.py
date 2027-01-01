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
import shutil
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


_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)


def _sanitize_terminal_text(raw: str) -> str:
    stripped = _ANSI_RE.sub("", raw)
    cleaned = "".join(
        " " if (ord(ch) < 32 or 127 <= ord(ch) <= 159) else ch
        for ch in stripped
    )
    return " ".join(cleaned.split())


def _slugify(raw: str, *, default: str) -> str:
    full_slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    truncated = len(full_slug) > 40
    slug = full_slug[:40].strip("-")
    has_non_ascii_alnum = any(ch.isalnum() and not ch.isascii() for ch in raw)
    if slug and (has_non_ascii_alnum or truncated):
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:4]
        return f"{slug[:35].strip('-')}-{digest}"
    if slug:
        return slug
    return f"{default}-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:6]}"


def _default_report_path(
    name: str,
    *,
    project_root: Path | None = None,
    home: Path | None = None,
) -> Path:
    base_home = ensure_private_home(home if home is not None else _spotter_home())
    root = (
        project_root
        if project_root is not None
        else _detect_project_root(base_home / "reports" / "placeholder.html")
    ).resolve()
    proj_slug = _slugify(root.name, default="project")
    proj_hash = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:4]
    stem = re.sub(r"\.(?:xhtml|html|htm)$", "", name.strip(), flags=re.IGNORECASE)
    report_slug = _slugify(stem, default="report")
    return base_home / "reports" / f"{proj_slug}-{proj_hash}" / report_slug / f"{report_slug}.html"


def _shorten_home(path_str: str) -> str:
    try:
        home_str = str(Path.home())
    except RuntimeError:
        return path_str
    if path_str == home_str:
        return "~"
    prefix = home_str + os.sep
    if path_str.startswith(prefix):
        return "~/" + path_str[len(prefix) :]
    return path_str


def _tool_label(tool: str | None) -> str:
    if tool == "codex":
        return "Codex"
    if tool == "agy":
        return "agy"
    return "—"


_AGENT_TOOLS: tuple[tuple[str, str], ...] = (("codex", "Codex"), ("agy", "agy"))
_AGENT_ENV_VARS = (
    "CODEX_THREAD_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_ROOT_CONVERSATION_ID",
    "ANTIGRAVITY_AGENT",
)


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _clean_agent_launch_env() -> dict[str, str]:
    env = os.environ.copy()
    for var in _AGENT_ENV_VARS:
        env.pop(var, None)
    return env


def _resolve_launch_cwd(project: str | None) -> Path | None:
    clean = (project or "").strip()
    if not clean:
        return Path.cwd()
    candidate = Path(clean)
    try:
        if candidate.is_dir():
            return candidate
    except OSError:
        pass
    return None


def _is_valid_conversation_id(conversation_id: str) -> bool:
    cid = conversation_id.strip()
    return bool(cid) and not cid.startswith("-") and not any(
        ord(ch) < 32 or ord(ch) == 127 for ch in cid
    )


def _valid_dialogs(report: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for dialog in report.get("dialogs") or []:
        tool = dialog.get("tool")
        conv_id = str(dialog.get("conversation_id") or "")
        if tool in ("codex", "agy") and _is_valid_conversation_id(conv_id):
            result.append(dialog)
    return result


def _build_resume_command(tool: str, conversation_id: str) -> list[str]:
    if tool not in ("codex", "agy"):
        raise ValueError(f"Unsupported agent tool: {tool}")
    if not _is_valid_conversation_id(conversation_id):
        raise ValueError(f"Invalid conversation ID: {conversation_id!r}")
    cid = conversation_id.strip()
    if tool == "codex":
        return ["codex", "resume", cid]
    return ["agy", "--conversation", cid]


def _build_new_dialog_command(tool: str, file_path: Path) -> list[str]:
    if tool not in ("codex", "agy"):
        raise ValueError(f"Unsupported agent tool: {tool}")
    prompt = f"Work on this Spotter HTML report: {file_path}"
    if tool == "codex":
        return ["codex", prompt]
    return ["agy", "--prompt-interactive", prompt]


def _launch_agent_cli(cmd: list[str], *, cwd: Path) -> int:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=_clean_agent_launch_env(),
            check=False,
        )
    except FileNotFoundError:
        print(f"error: CLI not found in PATH: {cmd[0]}", file=sys.stderr)
        return 127
    except OSError as exc:
        print(f"error: failed to start {cmd[0]}: {exc}", file=sys.stderr)
        return 1
    return int(proc.returncode)


def _prompt_fallback_new_dialog() -> str | None:
    if not sys.stdin.isatty():
        return None
    print(
        "Start a new dialog for this report instead? [c] Codex / [a] agy / [q] Cancel: ",
        end="",
        flush=True,
    )
    answer = sys.stdin.readline().strip().lower()
    if answer in ("c", "codex"):
        return "codex"
    if answer in ("a", "agy"):
        return "agy"
    return None


class _ReportsPickerState:
    """Interactive selection and live search state for `spotter reports`."""

    def __init__(
        self,
        all_reports: list[dict[str, Any]],
        *,
        current_project: str,
        show_all: bool = False,
        query: str = "",
        limit: int | None = None,
    ) -> None:
        self.all_reports = all_reports
        self.current_project = current_project
        self.show_all = show_all
        self.query = query
        self.limit = limit
        self.search_mode = False
        self.selected_index = 0
        self.mode = "list"
        self.active_report: dict[str, Any] | None = None
        self.dialog_choices: list[dict[str, Any]] = []
        self.dialog_index = 0
        self.tool_index = 0
        self.tool_notice = ""

    def visible_reports(self) -> list[dict[str, Any]]:
        needle = self.query.strip().casefold()
        items: list[dict[str, Any]] = []
        for report in self.all_reports:
            if not self.show_all and self.current_project and report.get("project") != self.current_project:
                continue
            if needle and not (
                needle in (report.get("title") or "").casefold()
                or needle in (report.get("path") or "").casefold()
                or needle in (report.get("project") or "").casefold()
            ):
                continue
            items.append(report)
            if self.limit is not None and len(items) >= self.limit:
                break
        return items

    def _clamp(self, count: int) -> None:
        if count <= 0:
            self.selected_index = 0
        else:
            self.selected_index = max(0, min(self.selected_index, count - 1))

    def _reset_to_list(self) -> None:
        self.mode = "list"
        self.active_report = None
        self.dialog_choices = []
        self.dialog_index = 0
        self.tool_index = 0
        self.tool_notice = ""

    def handle_key(self, key: str) -> tuple[str, dict[str, Any] | None]:
        if key == "CTRL_C":
            return ("quit", None)

        if self.mode == "choose_dialog":
            count = len(self.dialog_choices)
            if count > 0:
                self.dialog_index = max(0, min(self.dialog_index, count - 1))
            if key in ("UP", "k"):
                if count > 0:
                    self.dialog_index = max(0, self.dialog_index - 1)
                return ("continue", None)
            if key in ("DOWN", "j"):
                if count > 0:
                    self.dialog_index = min(count - 1, self.dialog_index + 1)
                return ("continue", None)
            if key == "ENTER" and count > 0 and self.active_report is not None:
                return (
                    "resume",
                    {
                        "report": self.active_report,
                        "dialog": self.dialog_choices[self.dialog_index],
                    },
                )
            if key in ("n", "N") and self.active_report is not None:
                self.mode = "choose_tool"
                self.tool_index = 0
                self.tool_notice = ""
                return ("continue", None)
            if key in ("ESC", "q"):
                self._reset_to_list()
                return ("continue", None)
            return ("continue", None)

        if self.mode == "choose_tool":
            count = len(_AGENT_TOOLS)
            self.tool_index = max(0, min(self.tool_index, count - 1))
            if key in ("UP", "k"):
                self.tool_index = max(0, self.tool_index - 1)
                return ("continue", None)
            if key in ("DOWN", "j"):
                self.tool_index = min(count - 1, self.tool_index + 1)
                return ("continue", None)
            if key == "1" and self.active_report is not None:
                return ("new_dialog", {"report": self.active_report, "tool": _AGENT_TOOLS[0][0]})
            if key == "2" and self.active_report is not None:
                return ("new_dialog", {"report": self.active_report, "tool": _AGENT_TOOLS[1][0]})
            if key == "ENTER" and self.active_report is not None:
                return (
                    "new_dialog",
                    {"report": self.active_report, "tool": _AGENT_TOOLS[self.tool_index][0]},
                )
            if key in ("ESC", "q"):
                self._reset_to_list()
                return ("continue", None)
            return ("continue", None)

        items = self.visible_reports()
        self._clamp(len(items))

        if key == "ENTER":
            if items:
                return ("open", items[self.selected_index])
            return ("continue", None)
        if key == "UP":
            self.selected_index -= 1
            self._clamp(len(items))
            return ("continue", None)
        if key == "DOWN":
            self.selected_index += 1
            self._clamp(len(items))
            return ("continue", None)
        if key == "ESC":
            if self.search_mode or self.query:
                self.search_mode = False
                self.query = ""
                self.selected_index = 0
                return ("continue", None)
            return ("quit", None)

        if self.search_mode:
            if key == "BACKSPACE":
                self.query = self.query[:-1]
                self.selected_index = 0
            elif key == "TAB":
                self.show_all = not self.show_all
                self.selected_index = 0
            elif len(key) == 1 and key.isprintable():
                self.query += key
                self.selected_index = 0
            return ("continue", None)

        if key == "q":
            return ("quit", None)
        if key in ("TAB", "a"):
            self.show_all = not self.show_all
            self.selected_index = 0
            return ("continue", None)
        if key == "/":
            self.search_mode = True
            return ("continue", None)
        if key in ("r", "R"):
            if not items:
                return ("continue", None)
            report = items[self.selected_index]
            dialogs = _valid_dialogs(report)
            if len(dialogs) == 1:
                return ("resume", {"report": report, "dialog": dialogs[0]})
            if len(dialogs) >= 2:
                self.mode = "choose_dialog"
                self.active_report = report
                self.dialog_choices = dialogs
                self.dialog_index = 0
                return ("continue", None)
            self.mode = "choose_tool"
            self.active_report = report
            self.tool_index = 0
            self.tool_notice = "No linked dialog saved for this report. Start a new dialog:"
            return ("continue", None)
        if key in ("n", "N"):
            if not items:
                return ("continue", None)
            self.mode = "choose_tool"
            self.active_report = items[self.selected_index]
            self.tool_index = 0
            self.tool_notice = ""
            return ("continue", None)
        if key == "k":
            self.selected_index -= 1
            self._clamp(len(items))
            return ("continue", None)
        if key == "j":
            self.selected_index += 1
            self._clamp(len(items))
            return ("continue", None)
        return ("continue", None)


def _format_report_row(report: dict[str, Any]) -> str:
    raw_title = (report.get("title") or Path(report["path"]).stem).strip()
    title = _sanitize_terminal_text(raw_title) or "—"
    project = report.get("project") or ""
    proj_name = _sanitize_terminal_text(Path(project).name) if project else "—"
    tool = _tool_label(report.get("tool"))
    dialogs = _valid_dialogs(report)
    if len(dialogs) > 1:
        tool = f"{tool} (+{len(dialogs) - 1})"
    ts = report.get("last_opened_at")
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""
    missing = " [missing]" if not report.get("exists", True) else ""
    short_path = _sanitize_terminal_text(_shorten_home(report["path"]))
    return f"{title}{missing}  ·  {proj_name}  ·  {tool}  ·  {stamp}\n    {short_path}"


def _truncate_terminal_line(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return text[: width - 1] + "…"


def _render_reports_screen(
    state: _ReportsPickerState,
    *,
    max_lines: int | None = None,
    max_cols: int | None = None,
) -> str:
    term_size = shutil.get_terminal_size((80, 24))
    term_lines = max_lines if max_lines is not None else term_size.lines
    term_cols = max_cols if max_cols is not None else term_size.columns
    line_width = max(1, term_cols - 1)

    if state.mode == "choose_dialog":
        report = state.active_report or {}
        raw_title = (report.get("title") or Path(report.get("path", "")).stem).strip()
        title = _sanitize_terminal_text(raw_title) or "—"
        lines = [
            f"Resume dialog  ·  {title}",
            "↑/↓ move  Enter resume  n new dialog  Esc back",
            "",
        ]
        choices = state.dialog_choices
        page_size = max(1, term_lines - 4)
        if len(choices) > page_size:
            start = max(0, min(state.dialog_index - page_size // 2, len(choices) - page_size))
            end = min(len(choices), start + page_size)
        else:
            start, end = 0, len(choices)
        for idx in range(start, end):
            dialog = choices[idx]
            marker = "> " if idx == state.dialog_index else "  "
            tool = _tool_label(dialog.get("tool"))
            creator = " [creator]" if dialog.get("is_creator") else ""
            conv_id = _sanitize_terminal_text(str(dialog.get("conversation_id") or ""))
            ts = dialog.get("last_opened_at")
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""
            lines.append(f"{marker}{tool}{creator}  ·  {conv_id}  ·  {stamp}")
        if len(choices) > page_size:
            lines.append(f"  Showing {start + 1}-{end} of {len(choices)}")
        return "\n".join(_truncate_terminal_line(line, line_width) for line in lines)

    if state.mode == "choose_tool":
        report = state.active_report or {}
        raw_title = (report.get("title") or Path(report.get("path", "")).stem).strip()
        title = _sanitize_terminal_text(raw_title) or "—"
        lines = [
            f"New dialog  ·  {title}",
            "↑/↓ move  Enter start  1 Codex  2 agy  Esc back",
            "",
        ]
        if state.tool_notice:
            lines.append(f"  {_sanitize_terminal_text(state.tool_notice)}")
        for idx, (_tool_id, label) in enumerate(_AGENT_TOOLS):
            marker = "> " if idx == state.tool_index else "  "
            lines.append(f"{marker}{idx + 1}. {label}")
        return "\n".join(_truncate_terminal_line(line, line_width) for line in lines)

    items = state.visible_reports()
    state._clamp(len(items))
    proj_label = _sanitize_terminal_text(Path(state.current_project).name or state.current_project)
    scope = "All projects" if state.show_all else f"Project: {proj_label}"
    safe_query = _sanitize_terminal_text(state.query)
    search_label = (
        f"/{safe_query}_" if state.search_mode else (f"/{safe_query}" if safe_query else "/ search")
    )
    lines = [
        f"Spotter Reports  [{scope}]  {search_label}",
        "↑/↓ move  Enter open  r resume  n new  / search  a/Tab all  q quit",
        "",
    ]
    if not items:
        hint = "No reports match." if state.show_all or state.query else "No reports in this project yet. Press 'a' or Tab to view all projects."
        lines.append(f"  {hint}")
        return "\n".join(_truncate_terminal_line(line, line_width) for line in lines)

    page_size = max(1, (term_lines - 4) // 2)
    if len(items) > page_size:
        start = max(0, min(state.selected_index - page_size // 2, len(items) - page_size))
        end = min(len(items), start + page_size)
    else:
        start, end = 0, len(items)

    for idx in range(start, end):
        item = items[idx]
        marker = "> " if idx == state.selected_index else "  "
        row_lines = _format_report_row(item).splitlines()
        lines.append(f"{marker}{row_lines[0]}")
        for extra in row_lines[1:]:
            lines.append(f"  {extra}")

    if len(items) > page_size:
        lines.append(f"  Showing {start + 1}-{end} of {len(items)}")
    return "\n".join(_truncate_terminal_line(line, line_width) for line in lines)


def _read_picker_key(fd: int) -> str:
    raw = os.read(fd, 1)
    if not raw:
        return "CTRL_C"
    if raw == b"\x03":
        return "CTRL_C"
    if raw in (b"\r", b"\n"):
        return "ENTER"
    if raw in (b"\x7f", b"\x08"):
        return "BACKSPACE"
    if raw == b"\t":
        return "TAB"
    if raw == b"\x1b":
        import select

        if select.select([fd], [], [], 0.05)[0]:
            seq = os.read(fd, 2)
            if seq == b"[A":
                return "UP"
            if seq == b"[B":
                return "DOWN"
        return "ESC"
    first = raw[0]
    if first >= 0xC0:
        needed = 1 if first < 0xE0 else (2 if first < 0xF0 else 3)
        raw += os.read(fd, needed)
    return raw.decode("utf-8", errors="ignore")


def _run_reports_picker(state: _ReportsPickerState) -> tuple[str, dict[str, Any]] | None:
    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        while True:
            screen = _render_reports_screen(state).replace("\n", "\r\n")
            sys.stdout.write("\x1b[2J\x1b[H" + screen + "\r\n")
            sys.stdout.flush()
            key = _read_picker_key(fd)
            action, selected = state.handle_key(key)
            if action == "quit":
                return None
            if action in ("open", "resume", "new_dialog") and selected is not None:
                return (action, selected)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.flush()


def _open_session(
    info: dict[str, Any],
    file_path: Path,
    include_dialog: bool = False,
    project_override: str | None = None,
    restore: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"path": str(file_path)}
    if restore:
        payload["restore"] = True
    else:
        payload["project"] = (
            project_override.strip()
            if (project_override and project_override.strip())
            else str(_detect_project_root(file_path))
        )
    if include_dialog:
        detected = _detect_dialog()
        if detected is not None:
            tool, conv_id = detected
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
        target_id = (ann.get("target_id") or "").strip()
        html_snippet = (ann.get("html_snippet") or "").strip()
        comment = (ann.get("comment") or "").strip()

        item_id = (ann.get("item_id") or "").strip()
        header = f"{idx}. [{item_id}] [{kind}]" if item_id else f"{idx}. [{kind}]"
        if heading:
            header += f' Section: "{heading}"'
        lines.append(header)
        if quote:
            label = "Quote" if kind == "text" else "Text"
            lines.append(f'   {label}: "{quote}"')
        if target_id:
            lines.append(f"   Block ID: {target_id}")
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
        item_id = (item.get("item_id") or "").strip()
        question = (item.get("question") or "").strip()
        label = (item.get("label") or "").strip()
        value = (item.get("value") or "").strip()
        id_prefix = f"[{item_id}] " if item_id else ""
        prefix = f"[{question}] " if question else ""
        suffix = ""
        if value and value.lower() != "on" and value != label:
            suffix = f" (value: {value})"
        lines.append(f"- {id_prefix}{prefix}{label}{suffix}")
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
    batch_ids = [
        str(b.get("batch_id"))
        for b in (data.get("batches") or [])
        if b.get("batch_id")
    ]
    if len(batch_ids) == 1:
        lines.append(f"batch: {batch_ids[0]}")
    elif len(batch_ids) > 1:
        lines.append(f"batches: {', '.join(batch_ids)}")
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
    general_items = [
        item
        for item in (data.get("items") or [])
        if item.get("kind") == "general" and (item.get("comment") or "").strip()
    ]
    choices = data.get("choices") or []
    annotations = data.get("annotations") or []

    if general_items:
        lines.extend(["", "General message:"])
        for item in general_items:
            item_id = (item.get("item_id") or "").strip()
            comment = (item.get("comment") or "").strip()
            prefix = f"[{item_id}] " if item_id else ""
            lines.append(f"{prefix}{comment}")
    elif general_message:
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


def _open_and_show(
    file_path: Path,
    *,
    no_browser: bool,
    force_open: bool,
    project: str | None = None,
    link_dialog: bool = True,
) -> int:
    info = _ensure_daemon()
    session_data = _open_session(info, file_path, link_dialog, project)
    url = session_data["url"]
    has_viewers = bool(session_data.get("has_active_viewers"))

    try:
        status = skill.manage(_spotter_home(), "open")
        if status and status != "unchanged":
            print(f"skill: {status}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - Skill sync must not prevent review.
        print(f"warning: skill sync skipped: {exc}", file=sys.stderr)

    if not no_browser and (force_open or not has_viewers):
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


def _cmd_open(args: argparse.Namespace) -> int:
    file_path = _resolve_existing_file(args.file)
    return _open_and_show(file_path, no_browser=args.no_browser, force_open=args.force_open)


def _cmd_path(args: argparse.Namespace) -> int:
    target = _default_report_path(args.name)
    if args.mkdir:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    print(target)
    return 0


def _handle_report_action(action: str, payload: dict[str, Any]) -> int:
    if action == "open":
        target = Path(payload["path"])
        if not _safe_is_file(target):
            print(f"error: file not found: {target}", file=sys.stderr)
            return 1
        return _open_and_show(
            target,
            no_browser=False,
            force_open=False,
            project=payload.get("project") or None,
            link_dialog=False,
        )

    if action == "resume":
        report = payload["report"]
        dialog = payload["dialog"]
        target = Path(report["path"])
        if not _safe_is_file(target):
            print(f"error: file not found: {target}", file=sys.stderr)
            return 1
        project = report.get("project") or dialog.get("project") or None
        _open_and_show(
            target,
            no_browser=False,
            force_open=False,
            project=project,
            link_dialog=False,
        )
        tool = dialog["tool"]
        launch_project = dialog.get("project") or report.get("project") or None
        cwd = _resolve_launch_cwd(launch_project)
        if cwd is None:
            print(
                f"error: project directory not found or inaccessible: {launch_project}; "
                "report remains open in the browser.",
                file=sys.stderr,
            )
            return 1
        try:
            cmd = _build_resume_command(tool, dialog["conversation_id"])
            rc = _launch_agent_cli(cmd, cwd=cwd)
        except ValueError as exc:
            print(f"warning: {exc}", file=sys.stderr)
            rc = 1
        if rc == 0:
            return 0
        print(
            f"warning: failed to resume {_tool_label(tool)} dialog (exit {rc}); report remains open in the browser.",
            file=sys.stderr,
        )
        interactive_fallback = sys.stdin.isatty()
        fallback_tool = _prompt_fallback_new_dialog()
        if fallback_tool is not None:
            fallback_project = report.get("project") or None
            fallback_cwd = _resolve_launch_cwd(fallback_project)
            if fallback_cwd is None:
                print(
                    f"error: project directory not found or inaccessible: {fallback_project}; "
                    "report remains open in the browser.",
                    file=sys.stderr,
                )
                return 1
            new_cmd = _build_new_dialog_command(fallback_tool, target)
            return _launch_agent_cli(new_cmd, cwd=fallback_cwd)
        return 0 if interactive_fallback else rc

    if action == "new_dialog":
        report = payload["report"]
        tool = payload["tool"]
        target = Path(report["path"])
        if not _safe_is_file(target):
            print(f"error: file not found: {target}", file=sys.stderr)
            return 1
        launch_project = report.get("project") or None
        _open_and_show(
            target,
            no_browser=False,
            force_open=False,
            project=launch_project,
            link_dialog=False,
        )
        cwd = _resolve_launch_cwd(launch_project)
        if cwd is None:
            print(
                f"error: project directory not found or inaccessible: {launch_project}; "
                "report remains open in the browser.",
                file=sys.stderr,
            )
            return 1
        cmd = _build_new_dialog_command(tool, target)
        return _launch_agent_cli(cmd, cwd=cwd)

    print(f"error: unknown report action: {action}", file=sys.stderr)
    return 1


def _cmd_reports(args: argparse.Namespace) -> int:
    from spotter.history import History

    if args.limit <= 0:
        print(f"error: invalid limit: {args.limit}", file=sys.stderr)
        return 1

    home = ensure_private_home(_spotter_home())
    history = History(home)
    current_project = str(_detect_project_root(home / "reports" / "placeholder.html"))
    interactive = not args.no_interactive and not args.json and sys.stdin.isatty() and sys.stdout.isatty()

    if interactive:
        all_reports = history.list_reports(project=None, query=None, limit=None)
        state = _ReportsPickerState(
            all_reports,
            current_project=current_project,
            show_all=args.all,
            query=args.query or "",
            limit=args.limit,
        )
        result = _run_reports_picker(state)
        if result is None:
            return 0
        if isinstance(result, tuple):
            action, payload = result
        else:
            action, payload = "open", result
        return _handle_report_action(action, payload)

    reports = history.list_reports(
        project=None if args.all else current_project,
        query=args.query,
        limit=args.limit,
    )
    if args.json:
        print(json.dumps({"reports": reports}, ensure_ascii=False, indent=2))
        return 0
    if not reports:
        if not args.all and not args.query:
            print("No reports found for this project. Run `spotter reports --all` to list all projects.")
        else:
            print("No reports found.")
        return 0
    for report in reports:
        print(_format_report_row(report))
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
        _open_session(info, file_path, False, None, True)
        status, data = _http_json("GET", poll_url, token=info["token"], timeout=http_timeout)

    if status != 200:
        print(f"error: poll failed ({status}): {data.get('detail', data)}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(_format_poll_output(data, file_path))
    return 0


def _format_changed_target(target_id: str) -> str:
    clean = str(target_id or "")
    if clean.startswith("data-spotter-id:"):
        return clean
    return f"#{clean}"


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
    pending_ids = set(data.get("pending_ids") or [])
    replies_by_item = data.get("replies") or {}
    print(f"History: {path} ({len(data['entries'])} entries)")
    for entry in data["entries"]:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry["ts"]))
        kind = entry["kind"]
        if kind == "approved":
            kind = "past approval, not authorization"
        batch_id = (entry.get("batch_id") or "").strip()
        batch_tag = f" [{batch_id}]" if batch_id else ""
        print(f"\n[{stamp}]{batch_tag} {kind}")
        entry_items = entry.get("items") or []
        if entry_items:
            for item in entry_items:
                item_id = str(item.get("item_id") or "")
                item_replies = replies_by_item.get(item_id) or []
                if entry.get("stale"):
                    item_status = "stale"
                elif item_replies:
                    item_status = str(item_replies[-1].get("status") or "answered")
                elif entry.get("id") in pending_ids:
                    item_status = "queued"
                else:
                    item_status = "received"
                item_kind = item.get("kind", "general")
                heading = (item.get("heading") or "").strip()
                quote = (item.get("quote") or "").strip()
                target_id = (item.get("target_id") or "").strip()
                selector = (item.get("selector") or "").strip()
                html_snippet = (item.get("html_snippet") or "").strip()
                label = f"[{item_id}] [{item_status}] [{item_kind}]"
                if heading:
                    label += f' Section: "{heading}"'
                print(label)
                if quote:
                    quote_label = "Quote" if item_kind == "text" else "Text"
                    print(f'{quote_label}: "{quote}"')
                if target_id:
                    print(f"Block ID: {target_id}")
                if selector:
                    print(f"Selector: {selector}")
                if html_snippet:
                    print(f"HTML: {html_snippet}")
                print(item.get("comment", ""))
                for rep in item_replies:
                    changed = [
                        _format_changed_target(t)
                        for t in (rep.get("changed_targets") or [])
                    ]
                    suffix = f" (changed: {', '.join(changed)})" if changed else ""
                    print(f"-> [{rep.get('status', 'answered')}] {rep.get('message', '')}{suffix}")
            if not any(it.get("kind") == "choice" for it in entry_items):
                for line in _format_choices_lines(entry.get("choices", [])):
                    print(line)
            continue
        message = entry.get("text") or entry.get("general_message")
        if message:
            print(message)
        for line in _format_annotations_lines(entry.get("annotations", [])):
            print(line)
        for line in _format_choices_lines(entry.get("choices", [])):
            print(line)
    return 0


def _cmd_reply(args: argparse.Namespace) -> int:
    if args.clarify and args.status == "answered":
        print("error: cannot combine --clarify with --status answered", file=sys.stderr)
        return 1
    reply_status = "needs_clarification" if args.clarify else (args.status or "answered")
    file_path = _resolve_existing_file(args.file)
    info = _ensure_daemon()
    sid = _compute_session_id(file_path)
    reply_url = f"{_base_url(info)}/api/sessions/{sid}/reply"
    payload: dict[str, Any] = {
        "item_id": args.to,
        "message": args.message,
        "status": reply_status,
    }
    if args.changed:
        payload["changed_targets"] = args.changed

    status, data = _http_json(
        "POST",
        reply_url,
        token=info["token"],
        payload=payload,
        timeout=5.0,
    )
    if status == 404 and data.get("detail") == "Session not found":
        _open_session(info, file_path, False, None, True)
        status, data = _http_json(
            "POST",
            reply_url,
            token=info["token"],
            payload=payload,
            timeout=5.0,
        )

    if status != 200:
        print(f"error: reply failed ({status}): {data.get('detail', data)}", file=sys.stderr)
        return 1

    reply = data.get("reply") or {}
    lines = [
        "status: replied",
        f"item_id: {reply.get('item_id', args.to)}",
        f"item_status: {reply.get('status', reply_status)}",
    ]
    if reply.get("changed_targets"):
        labels = [_format_changed_target(t) for t in reply["changed_targets"]]
        lines.append(f"changed: {', '.join(labels)}")
    if reply.get("duplicate"):
        lines.append("duplicate: true")
    print("\n".join(lines))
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
        _open_session(info, file_path, False, None, True)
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

    reply_p = subparsers.add_parser("reply", help="Reply to a specific feedback item ID")
    reply_p.add_argument("file", help="Path to the HTML file")
    reply_p.add_argument("--to", required=True, help="Target item ID (e.g. B1.1)")
    reply_p.add_argument("message", help="Reply text for the item")
    reply_p.add_argument(
        "--clarify",
        action="store_true",
        help="Mark the item as needing clarification instead of answered",
    )
    reply_p.add_argument(
        "--status",
        choices=("answered", "needs_clarification"),
        default=None,
        help="Explicit item status (default: answered)",
    )
    reply_p.add_argument(
        "--changed",
        action="append",
        default=[],
        metavar="BLOCK_ID",
        help="Link a created or updated HTML block ID to this reply (repeatable)",
    )
    reply_p.set_defaults(func=_cmd_reply)

    reports_p = subparsers.add_parser("reports", help="List, search, and open saved reports")
    reports_p.add_argument("--all", action="store_true", help="Show reports across all projects")
    reports_p.add_argument("-q", "--query", default="", help="Filter reports by title, path, or project")
    reports_p.add_argument("--limit", type=int, default=50, help="Maximum reports to show (default: 50)")
    reports_p.add_argument("--json", action="store_true", help="Output raw JSON response")
    reports_p.add_argument("--no-interactive", action="store_true", help="Print list without interactive picker")
    reports_p.set_defaults(func=_cmd_reports)

    path_p = subparsers.add_parser("path", help="Print the default ~/.spotter/reports/ path for a new report")
    path_p.add_argument("name", help="Report name (e.g. plan or architecture-review)")
    path_p.add_argument("--mkdir", action="store_true", help="Create the report directory")
    path_p.set_defaults(func=_cmd_path)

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
