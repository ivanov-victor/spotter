"""End-to-end and security verification suite for Spotter."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest


def _session_id(path: Path) -> str:
    return hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:12]


def _cli_env(spotter_home: Path, **extra: str) -> dict[str, str]:
    env = os.environ.copy()
    env["SPOTTER_HOME"] = str(spotter_home)
    env.setdefault("SPOTTER_CLOSE_GRACE_SECONDS", "0.35")
    env.setdefault("SPOTTER_WATCH_INTERVAL", "0.1")
    env.update(extra)
    return env


def _run_cli(args: list[str], env: dict[str, str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "spotter.cli", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _read_daemon_info(spotter_home: Path) -> dict:
    return json.loads((spotter_home / "daemon.json").read_text(encoding="utf-8"))


@pytest.fixture()
def isolated_env(tmp_path: Path):
    spotter_home = tmp_path / "spotter_home"
    env = _cli_env(spotter_home)
    yield tmp_path, spotter_home, env
    _run_cli(["stop"], env, timeout=5.0)


def test_cli_stdlib_only_purity() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import spotter, spotter.cli, sys; "
                "assert 'fastapi' not in sys.modules; "
                "assert 'uvicorn' not in sys.modules; "
                "assert 'pydantic' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=5.0,
    )
    assert proc.returncode == 0, proc.stderr


def test_nonblocking_open_and_stop(isolated_env) -> None:
    tmp_path, spotter_home, env = isolated_env
    html = tmp_path / "plan.html"
    html.write_text("<html><body><h1>Plan</h1></body></html>", encoding="utf-8")

    started = time.monotonic()
    res = _run_cli(["open", str(html), "--no-browser"], env)
    elapsed = time.monotonic() - started

    assert res.returncode == 0, res.stderr
    assert elapsed < 3.0
    assert "status: opened" in res.stdout
    assert f"file: {html.resolve()}" in res.stdout
    assert "url: http://127.0.0.1:" in res.stdout

    daemon_json = spotter_home / "daemon.json"
    assert daemon_json.exists()
    assert stat.S_IMODE(daemon_json.stat().st_mode) == 0o600

    stop_res = _run_cli(["stop"], env)
    assert stop_res.returncode == 0
    assert "status: stopped" in stop_res.stdout
    assert not daemon_json.exists()


def test_poll_timeout_waiting(isolated_env) -> None:
    tmp_path, _spotter_home, env = isolated_env
    html = tmp_path / "wait.html"
    html.write_text("<html><body><p>Hello</p></body></html>", encoding="utf-8")

    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0

    started = time.monotonic()
    poll_res = _run_cli(["poll", str(html), "--timeout", "1.0"], env, timeout=5.0)
    elapsed = time.monotonic() - started

    assert poll_res.returncode == 0, poll_res.stderr
    assert elapsed >= 0.85
    assert "status: waiting" in poll_res.stdout


def test_feedback_roundtrip_and_batch_merging(isolated_env) -> None:
    tmp_path, spotter_home, env = isolated_env
    html = tmp_path / "review.html"
    html.write_text("<html><body><h1>Arch</h1><p>Redis cache</p></body></html>", encoding="utf-8")
    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0

    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    base = f"http://{info['host']}:{info['port']}"
    headers = {"X-Spotter-Token": info["token"]}

    # Submit two consecutive batches while poll is not running -> merged on next poll.
    r1 = httpx.post(
        f"{base}/api/sessions/{sid}/feedback",
        headers=headers,
        json={
            "general_message": "First batch note.",
            "annotations": [
                {
                    "kind": "text",
                    "quote": "Redis cache",
                    "heading": "Arch",
                    "selector": "p:nth-of-type(1)",
                    "html_snippet": "<p>Redis cache</p>",
                    "comment": "Clarify TTL",
                }
            ],
        },
        timeout=5.0,
    )
    assert r1.status_code == 200

    r2 = httpx.post(
        f"{base}/api/sessions/{sid}/feedback",
        headers=headers,
        json={
            "general_message": "Second batch note.",
            "annotations": [
                {
                    "kind": "element",
                    "quote": "Arch",
                    "heading": "Arch",
                    "selector": "h1",
                    "html_snippet": "<h1>Arch</h1>",
                    "comment": "Rename heading",
                }
            ],
        },
        timeout=5.0,
    )
    assert r2.status_code == 200

    poll_res = _run_cli(["poll", str(html), "--timeout", "5"], env)
    assert poll_res.returncode == 0
    assert "status: feedback" in poll_res.stdout
    assert "First batch note." in poll_res.stdout
    assert "Second batch note." in poll_res.stdout
    assert "Annotations (2):" in poll_res.stdout
    assert "Comment: Clarify TTL" in poll_res.stdout
    assert "Comment: Rename heading" in poll_res.stdout

    # Live wakeup test while poll is actively waiting.
    def _send_live() -> None:
        time.sleep(0.3)
        httpx.post(
            f"{base}/api/sessions/{sid}/feedback",
            headers=headers,
            json={"general_message": "Live wakeup", "annotations": []},
            timeout=5.0,
        )

    t = threading.Thread(target=_send_live, daemon=True)
    t.start()
    live_res = _run_cli(["poll", str(html), "--timeout", "5", "--json"], env)
    t.join(timeout=2.0)

    assert live_res.returncode == 0
    parsed = json.loads(live_res.stdout)
    assert parsed["status"] == "feedback"
    assert parsed["general_message"] == "Live wakeup"


def test_approve_supersede_and_tab_close(isolated_env) -> None:
    tmp_path, spotter_home, env = isolated_env
    html = tmp_path / "approve.html"
    html.write_text("<html><body><h1>Doc</h1></body></html>", encoding="utf-8")
    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0

    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    base = f"http://{info['host']}:{info['port']}"
    headers = {"X-Spotter-Token": info["token"]}

    # 1. Approve flow
    r_app = httpx.post(
        f"{base}/api/sessions/{sid}/approve",
        headers=headers,
        json={"message": "Looks great!", "annotations": []},
        timeout=5.0,
    )
    assert r_app.status_code == 200
    app_poll = _run_cli(["poll", str(html), "--timeout", "2"], env)
    assert app_poll.returncode == 0
    assert "status: approved" in app_poll.stdout
    assert "Looks great!" in app_poll.stdout

    # 2. Poll superseding
    p1 = subprocess.Popen(
        [sys.executable, "-m", "spotter.cli", "poll", str(html), "--timeout", "5"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(0.25)
    p2 = subprocess.Popen(
        [sys.executable, "-m", "spotter.cli", "poll", str(html), "--timeout", "5"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out1, err1 = p1.communicate(timeout=5.0)
    assert p1.returncode == 0, err1
    assert "status: superseded" in out1

    httpx.post(
        f"{base}/api/sessions/{sid}/feedback",
        headers=headers,
        json={"general_message": "To second poller", "annotations": []},
        timeout=5.0,
    )
    out2, err2 = p2.communicate(timeout=5.0)
    assert p2.returncode == 0, err2
    assert "To second poller" in out2

    # 3. Tab close grace period + reconnect cancellation
    with httpx.stream("GET", f"{base}/events/{sid}?token={info['token']}", timeout=5.0) as stream:
        next(stream.iter_lines())

    # Reconnect immediately within grace period (<0.35s) -> should cancel close timer
    time.sleep(0.15)
    with httpx.stream("GET", f"{base}/events/{sid}?token={info['token']}", timeout=5.0) as stream2:
        lines2 = stream2.iter_lines()
        next(lines2)
        time.sleep(0.35)
        still_waiting = _run_cli(["poll", str(html), "--timeout", "0.2"], env)
        assert "status: waiting" in still_waiting.stdout

    # Now disconnected completely -> after grace period, poll receives status: closed
    time.sleep(0.55)
    closed_res = _run_cli(["poll", str(html), "--timeout", "2"], env)
    assert closed_res.returncode == 0
    assert "status: closed" in closed_res.stdout


def test_security_assets_say_and_file_watcher(isolated_env) -> None:
    tmp_path, spotter_home, env = isolated_env
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    html = artifact_dir / "report.html"
    original_html = "<html><head><link rel='stylesheet' href='style.css'></head><body><h1>Hi</h1></body></html>"
    html.write_text(original_html, encoding="utf-8")
    (artifact_dir / "style.css").write_text("body { color: #111; }", encoding="utf-8")
    (artifact_dir / ".env").write_text("SECRET=123", encoding="utf-8")
    (artifact_dir / "helper.py").write_text("print(1)", encoding="utf-8")
    (tmp_path / "outside.png").write_bytes(b"pngdata")

    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0
    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    base = f"http://{info['host']}:{info['port']}"
    headers = {"X-Spotter-Token": info["token"]}

    # Auth & Origin checks
    no_tok = httpx.post(f"{base}/api/sessions/{sid}/feedback", json={"general_message": "x"})
    assert no_tok.status_code == 401

    bad_tok = httpx.post(
        f"{base}/api/sessions/{sid}/feedback",
        headers={"X-Spotter-Token": "wrong"},
        json={"general_message": "x"},
    )
    assert bad_tok.status_code == 401

    null_origin = httpx.post(
        f"{base}/api/sessions/{sid}/feedback",
        headers={**headers, "Origin": "null"},
        json={"general_message": "x"},
    )
    assert null_origin.status_code == 403

    # /view/{id} & /raw/{id}/ security headers + untouched file on disk
    view_resp = httpx.get(f"{base}/view/{sid}", timeout=5.0)
    assert view_resp.status_code == 200
    assert "window.__SPOTTER_BOOTSTRAP__ = {" in view_resp.text
    assert "__SPOTTER_BOOTSTRAP_DATA__" not in view_resp.text
    assert 'sandbox="allow-scripts allow-popups"' in view_resp.text
    assert "allow-same-origin" not in view_resp.text

    raw_resp = httpx.get(f"{base}/raw/{sid}/", timeout=5.0)
    assert raw_resp.status_code == 200
    csp = raw_resp.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "connect-src 'none'" in csp
    assert "base-uri 'none'" in csp
    assert "script-src 'nonce-" in csp
    assert "<script data-spotter-injected nonce=" in raw_resp.text
    assert html.read_text(encoding="utf-8") == original_html

    # Sibling static asset allowed; dotfile, non-static, traversal blocked
    assert httpx.get(f"{base}/raw/{sid}/style.css", timeout=5.0).status_code == 200
    assert httpx.get(f"{base}/raw/{sid}/.env", timeout=5.0).status_code == 403
    assert httpx.get(f"{base}/raw/{sid}/helper.py", timeout=5.0).status_code == 403
    assert httpx.get(f"{base}/raw/{sid}/../outside.png", timeout=5.0).status_code in (403, 404)

    # SSE receives agent_message from `spotter say` and `reload` when HTML changes
    events_seen: list[str] = []

    def _listen_sse() -> None:
        with httpx.stream("GET", f"{base}/events/{sid}?token={info['token']}", timeout=5.0) as stream:
            for line in stream.iter_lines():
                if line:
                    events_seen.append(line)
                if any("event: reload" in x for x in events_seen) and any(
                    "event: agent_message" in x for x in events_seen
                ):
                    break

    sse_thread = threading.Thread(target=_listen_sse, daemon=True)
    sse_thread.start()
    time.sleep(0.2)

    say_res = _run_cli(["say", str(html), "Updated section 1"], env)
    assert say_res.returncode == 0
    assert "status: sent" in say_res.stdout

    time.sleep(0.15)
    html.write_text("<html><body><h1>Hi v2</h1></body></html>", encoding="utf-8")
    sse_thread.join(timeout=3.0)

    joined = "\n".join(events_seen)
    assert "event: agent_message" in joined
    assert "Updated section 1" in joined
    assert "event: reload" in joined


def test_strict_csp_nonce_and_js_toggle(isolated_env) -> None:
    tmp_path, spotter_home, env = isolated_env
    html = tmp_path / "with_js.html"
    html.write_text(
        "<html><body><code>&lt;script&gt;not real&lt;/script&gt;</code>"
        "<script>window.demo = 1;</script></body></html>",
        encoding="utf-8",
    )

    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0
    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    base = f"http://{info['host']}:{info['port']}"
    headers = {"X-Spotter-Token": info["token"]}

    view_resp = httpx.get(f"{base}/view/{sid}", timeout=5.0)
    assert view_resp.status_code == 200
    assert '"scriptCount": 1' in view_resp.text
    assert '"allowLocalJs": false' in view_resp.text

    # Strict CSP uses unique per-request nonce matching injected script tag.
    r1 = httpx.get(f"{base}/raw/{sid}/", timeout=5.0)
    r2 = httpx.get(f"{base}/raw/{sid}/", timeout=5.0)
    csp1 = r1.headers["content-security-policy"]
    csp2 = r2.headers["content-security-policy"]
    m1 = re.search(r"script-src 'nonce-([^']+)'", csp1)
    m2 = re.search(r"script-src 'nonce-([^']+)'", csp2)
    assert m1 and m2
    assert m1.group(1) != m2.group(1)
    assert f"img-src http://127.0.0.1:{info['port']}" in csp1
    assert "'unsafe-inline'" not in csp1.split("script-src", 1)[1]
    assert f'<script data-spotter-injected nonce="{m1.group(1)}">' in r1.text

    # /settings enforces auth & Origin checks
    assert httpx.post(f"{base}/api/sessions/{sid}/settings", json={"allow_local_js": True}).status_code == 401
    assert (
        httpx.post(
            f"{base}/api/sessions/{sid}/settings",
            headers={**headers, "Origin": "null"},
            json={"allow_local_js": True},
        ).status_code
        == 403
    )

    # Enabling local JS keeps network blocked (default-src 'none', connect-src 'none').
    on_res = httpx.post(
        f"{base}/api/sessions/{sid}/settings",
        headers=headers,
        json={"allow_local_js": True},
        timeout=5.0,
    )
    assert on_res.status_code == 200
    assert on_res.json()["allow_local_js"] is True
    assert on_res.json()["script_count"] == 1

    raw_on = httpx.get(f"{base}/raw/{sid}/", timeout=5.0)
    csp_on = raw_on.headers["content-security-policy"]
    assert "default-src 'none'" in csp_on
    assert "connect-src 'none'" in csp_on
    assert f"script-src http://127.0.0.1:{info['port']} http://localhost:{info['port']} 'unsafe-inline'" in csp_on
    assert "'nonce-" not in csp_on
    assert "<script data-spotter-injected>" in raw_on.text

    # Toggling back to Strict restores nonce CSP.
    off_res = httpx.post(
        f"{base}/api/sessions/{sid}/settings",
        headers=headers,
        json={"allow_local_js": False},
        timeout=5.0,
    )
    assert off_res.status_code == 200
    raw_off = httpx.get(f"{base}/raw/{sid}/", timeout=5.0)
    assert "script-src 'nonce-" in raw_off.headers["content-security-policy"]


def test_choices_roundtrip_and_approve(isolated_env) -> None:
    tmp_path, spotter_home, env = isolated_env
    html = tmp_path / "choices.html"
    html.write_text("<html><body><h1>Pick</h1></body></html>", encoding="utf-8")

    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0
    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    base = f"http://{info['host']}:{info['port']}"
    headers = {"X-Spotter-Token": info["token"]}

    # Feedback with empty message/annotations (even if caller passes choices) is rejected (400).
    r_empty = httpx.post(
        f"{base}/api/sessions/{sid}/feedback",
        headers=headers,
        json={
            "general_message": "",
            "annotations": [],
            "choices": [
                {
                    "question": "Security mode",
                    "label": "Variant 1: Strict + JS toggle",
                    "value": "v1",
                    "group": "sec-mode",
                }
            ],
        },
        timeout=5.0,
    )
    assert r_empty.status_code == 400

    # Feedback with a message ignores choices so tentative selections are not sent during discussion.
    r_fb = httpx.post(
        f"{base}/api/sessions/{sid}/feedback",
        headers=headers,
        json={
            "general_message": "Still discussing options",
            "annotations": [],
            "choices": [
                {
                    "question": "Security mode",
                    "label": "Variant 2: Strict forever",
                    "value": "v2",
                    "group": "sec-mode",
                }
            ],
        },
        timeout=5.0,
    )
    assert r_fb.status_code == 200

    poll_res = _run_cli(["poll", str(html), "--timeout", "2"], env)
    assert poll_res.returncode == 0
    assert "status: feedback" in poll_res.stdout
    assert "Still discussing options" in poll_res.stdout
    assert "Selected choices" not in poll_res.stdout

    # Approve delivers choices (and merges multiple queued approvals keeping latest per radio group).
    r_app1 = httpx.post(
        f"{base}/api/sessions/{sid}/approve",
        headers=headers,
        json={
            "message": "",
            "annotations": [],
            "choices": [
                {
                    "question": "Security mode",
                    "label": "Variant 2: Strict forever",
                    "value": "v2",
                    "group": "sec-mode",
                }
            ],
        },
        timeout=5.0,
    )
    assert r_app1.status_code == 200

    r_app2 = httpx.post(
        f"{base}/api/sessions/{sid}/approve",
        headers=headers,
        json={
            "message": "",
            "annotations": [],
            "choices": [
                {
                    "question": "Security mode",
                    "label": "Variant 1: Strict + JS toggle",
                    "value": "on",
                    "group": "sec-mode",
                }
            ],
        },
        timeout=5.0,
    )
    assert r_app2.status_code == 200

    app_poll = _run_cli(["poll", str(html), "--timeout", "2"], env)
    assert app_poll.returncode == 0
    assert "status: approved" in app_poll.stdout
    assert "Selected choices (1):" in app_poll.stdout
    assert "[Security mode] Variant 1: Strict + JS toggle" in app_poll.stdout
    assert "(value: on)" not in app_poll.stdout
