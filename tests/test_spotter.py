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
        check=False,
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


def test_cli_inherits_isolated_profile(tmp_path: Path) -> None:
    assert Path.home() == tmp_path / "home"
    assert Path(os.environ["SPOTTER_HOME"]) == tmp_path / "state"
    assert Path.cwd() == tmp_path

    spotter_home = tmp_path / "spotter_home"
    probe = """
from pathlib import Path
from spotter.cli import _spotter_home

print(Path.home())
print(_spotter_home())
print(Path.cwd())
"""
    result = subprocess.run(
        [sys.executable, "-c", probe],
        env=_cli_env(spotter_home),
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.stdout.splitlines() == [
        str(tmp_path / "home"),
        str(spotter_home),
        str(tmp_path),
    ]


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
        check=False,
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

    # /view/{id} & /raw/{id}/ require auth; check security headers + untouched file on disk
    assert httpx.get(f"{base}/view/{sid}", timeout=5.0).status_code == 403
    assert httpx.get(f"{base}/raw/{sid}/", timeout=5.0).status_code == 403
    assert httpx.get(f"{base}/raw/{sid}/style.css", timeout=5.0).status_code == 403

    view_resp = httpx.get(f"{base}/view/{sid}", headers=headers, timeout=5.0)
    assert view_resp.status_code == 200
    assert "window.__SPOTTER_BOOTSTRAP__ = {" in view_resp.text
    assert "__SPOTTER_BOOTSTRAP_DATA__" not in view_resp.text
    assert 'sandbox="allow-scripts allow-popups"' in view_resp.text
    assert "allow-same-origin" not in view_resp.text

    raw_resp = httpx.get(f"{base}/raw/{sid}/", headers=headers, timeout=5.0)
    assert raw_resp.status_code == 200
    csp = raw_resp.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "connect-src 'none'" in csp
    assert "base-uri 'none'" in csp
    assert "script-src 'nonce-" in csp
    assert "<script data-spotter-injected nonce=" in raw_resp.text
    assert html.read_text(encoding="utf-8") == original_html

    # Sibling static asset allowed; dotfile, non-static, traversal blocked
    assert httpx.get(f"{base}/raw/{sid}/style.css", headers=headers, timeout=5.0).status_code == 200
    assert httpx.get(f"{base}/raw/{sid}/.env", headers=headers, timeout=5.0).status_code == 403
    assert httpx.get(f"{base}/raw/{sid}/helper.py", headers=headers, timeout=5.0).status_code == 403
    assert httpx.get(f"{base}/raw/{sid}/../outside.png", headers=headers, timeout=5.0).status_code in (403, 404)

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

    view_resp = httpx.get(f"{base}/view/{sid}", headers=headers, timeout=5.0)
    assert view_resp.status_code == 200
    assert '"scriptCount": 1' in view_resp.text
    assert '"allowLocalJs": false' in view_resp.text

    # Strict CSP uses unique per-request nonce matching injected script tag.
    r1 = httpx.get(f"{base}/raw/{sid}/", headers=headers, timeout=5.0)
    r2 = httpx.get(f"{base}/raw/{sid}/", headers=headers, timeout=5.0)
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

    raw_on = httpx.get(f"{base}/raw/{sid}/", headers=headers, timeout=5.0)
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
    raw_off = httpx.get(f"{base}/raw/{sid}/", headers=headers, timeout=5.0)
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

    # Completely empty feedback (no message, annotations, or choices) is rejected (400).
    r_empty = httpx.post(
        f"{base}/api/sessions/{sid}/feedback",
        headers=headers,
        json={"general_message": "", "annotations": [], "choices": []},
        timeout=5.0,
    )
    assert r_empty.status_code == 400

    # Feedback with choices (e.g. from data-spotter-commit) delivers them with item IDs
    # while keeping status: feedback so the review loop stays open.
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
    assert "Selected choices (1):" in poll_res.stdout
    assert "[B1.2]" in poll_res.stdout
    assert "[Security mode] Variant 2: Strict forever" in poll_res.stdout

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


def test_svg_raw_csp_and_host_rebinding_protection(isolated_env) -> None:
    tmp_path, spotter_home, env = isolated_env
    artifact_dir = tmp_path / "sec"
    artifact_dir.mkdir()
    html = artifact_dir / "index.html"
    html.write_text("<html><body><script>window.x = 1;</script><p>Hi</p></body></html>", encoding="utf-8")
    (artifact_dir / "diagram.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><script>fetch("/")</script></svg>',
        encoding="utf-8",
    )
    (artifact_dir / "style.css").write_text("body { color: #000; }", encoding="utf-8")

    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0
    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    port = info["port"]
    base = f"http://127.0.0.1:{port}"
    headers = {"X-Spotter-Token": info["token"]}

    # Static assets (.svg, .css) must enforce strict sandboxed CSP + nosniff + dns-prefetch off.
    for asset_name in ("diagram.svg", "style.css"):
        resp = httpx.get(f"{base}/raw/{sid}/{asset_name}", headers=headers, timeout=5.0)
        assert resp.status_code == 200
        asset_csp = resp.headers["content-security-policy"]
        assert "sandbox;" in asset_csp
        assert "default-src 'none'" in asset_csp
        assert "script-src 'none'" in asset_csp
        assert "connect-src 'none'" in asset_csp
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-dns-prefetch-control"] == "off"
        assert resp.headers["referrer-policy"] == "no-referrer"

    # /raw/{sid}/ must include sandbox allow-scripts allow-popups + nosniff in both strict and local-JS modes.
    for allow_js in (False, True):
        httpx.post(
            f"{base}/api/sessions/{sid}/settings",
            headers=headers,
            json={"allow_local_js": allow_js},
            timeout=5.0,
        )
        raw_resp = httpx.get(f"{base}/raw/{sid}/", headers=headers, timeout=5.0)
        assert raw_resp.status_code == 200
        assert "sandbox allow-scripts allow-popups;" in raw_resp.headers["content-security-policy"]
        assert raw_resp.headers["x-content-type-options"] == "nosniff"
        assert raw_resp.headers["x-dns-prefetch-control"] == "off"
        assert raw_resp.headers["referrer-policy"] == "no-referrer"

    # /view/{sid} must include CSP, nosniff, and dns-prefetch off.
    view_resp = httpx.get(f"{base}/view/{sid}", headers=headers, timeout=5.0)
    assert view_resp.status_code == 200
    view_csp = view_resp.headers["content-security-policy"]
    assert "default-src 'none'" in view_csp
    assert "frame-ancestors 'none'" in view_csp
    assert view_resp.headers["x-content-type-options"] == "nosniff"
    assert view_resp.headers["x-dns-prefetch-control"] == "off"
    assert view_resp.headers["referrer-policy"] == "no-referrer"

    # DNS rebinding protection: reject unexpected Host header across endpoints.
    evil_host = {"Host": f"evil.com:{port}"}
    assert httpx.get(f"{base}/view/{sid}", headers=evil_host, timeout=5.0).status_code == 403
    assert httpx.get(f"{base}/api/health", headers=evil_host, timeout=5.0).status_code == 403
    assert (
        httpx.get(
            f"{base}/api/sessions/{sid}/poll?timeout=0.1",
            headers={**headers, **evil_host},
            timeout=5.0,
        ).status_code
        == 403
    )


def test_meta_refresh_neutralization_and_body_injection(isolated_env) -> None:
    from spotter.daemon import _inject_script_into_html

    tmp_path, spotter_home, env = isolated_env
    html = tmp_path / "refresh.html"
    original = (
        "<html><head>"
        '<meta http-equiv="refresh" content="0;url=https://evil.example">'
        '<META HTTP-EQUIV="REFRESH" CONTENT="1;url=https://evil2.example">'
        '<meta http-equiv="&#114;efresh" content="0;url=https://evil3.example">'
        "</head><body>"
        '<code>&lt;meta http-equiv="refresh" content="0;url=https://safe.example"&gt;</code>'
        "</body></html>"
    )
    html.write_text(original, encoding="utf-8")

    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0
    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    headers = {"X-Spotter-Token": info["token"]}
    raw_resp = httpx.get(f"http://127.0.0.1:{info['port']}/raw/{sid}/", headers=headers, timeout=5.0)
    assert raw_resp.status_code == 200
    assert raw_resp.text.count("<!-- spotter: blocked meta refresh -->") == 3
    assert "https://evil.example" not in raw_resp.text
    assert "https://evil2.example" not in raw_resp.text
    assert "https://evil3.example" not in raw_resp.text
    assert "&lt;meta http-equiv=&quot;refresh&quot;" in raw_resp.text or '&lt;meta http-equiv="refresh"' in raw_resp.text
    assert html.read_text(encoding="utf-8") == original

    # _inject_script_into_html must ignore </body> inside comments, <script>, and <textarea>.
    commented = "<html><body><p>hi</p></body><!-- </body> --></html>"
    res_comment = _inject_script_into_html(commented, "/*js*/", nonce="abc")
    assert res_comment.index("<script data-spotter-injected") < res_comment.index("</body><!-- </body> -->")

    in_script = '<html><body><script>const s = "</body>";</script></body></html>'
    res_script = _inject_script_into_html(in_script, "/*js*/", nonce="abc")
    assert res_script.index('const s = "</body>";</script>') < res_script.index("<script data-spotter-injected")

    in_textarea = "<html><body><textarea></body></textarea><p>end</p>"
    res_ta = _inject_script_into_html(in_textarea, "/*js*/", nonce="abc")
    assert res_ta.index("</textarea><p>end</p>") < res_ta.index("<script data-spotter-injected")


def test_poll_client_disconnect_does_not_lose_feedback(isolated_env) -> None:
    tmp_path, spotter_home, env = isolated_env
    html = tmp_path / "disconnect.html"
    html.write_text("<html><body><h1>Disconnect</h1></body></html>", encoding="utf-8")
    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0

    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    base = f"http://127.0.0.1:{info['port']}"
    headers = {"X-Spotter-Token": info["token"]}

    proc = subprocess.Popen(
        [sys.executable, "-m", "spotter.cli", "poll", str(html), "--timeout", "0"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(0.25)
    proc.terminate()
    proc.wait(timeout=5.0)
    time.sleep(0.3)

    fb = httpx.post(
        f"{base}/api/sessions/{sid}/feedback",
        headers=headers,
        json={"general_message": "Survives disconnect", "annotations": []},
        timeout=5.0,
    )
    assert fb.status_code == 200

    poll_res = _run_cli(["poll", str(html), "--timeout", "2"], env, timeout=5.0)
    assert poll_res.returncode == 0, poll_res.stderr
    assert "status: feedback" in poll_res.stdout
    assert "Survives disconnect" in poll_res.stdout


def test_checkbox_group_merge_and_radio_merge(isolated_env) -> None:
    tmp_path, spotter_home, env = isolated_env
    html = tmp_path / "cb_merge.html"
    html.write_text("<html><body><h1>Choices</h1></body></html>", encoding="utf-8")
    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0

    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    base = f"http://127.0.0.1:{info['port']}"
    headers = {"X-Spotter-Token": info["token"]}

    r1 = httpx.post(
        f"{base}/api/sessions/{sid}/approve",
        headers=headers,
        json={
            "message": "",
            "annotations": [],
            "choices": [
                {"kind": "checkbox", "group": "features", "question": "Features", "label": "Auth", "value": "auth"},
                {"kind": "checkbox", "group": "features", "question": "Features", "label": "Cache", "value": "cache"},
                {"kind": "radio", "group": "plan", "question": "Plan", "label": "Basic", "value": "basic"},
            ],
        },
        timeout=5.0,
    )
    assert r1.status_code == 200

    r2 = httpx.post(
        f"{base}/api/sessions/{sid}/approve",
        headers=headers,
        json={
            "message": "",
            "annotations": [],
            "choices": [
                {"kind": "checkbox", "group": "features", "question": "Features", "label": "Metrics", "value": "metrics"},
                {"kind": "radio", "group": "plan", "question": "Plan", "label": "Pro", "value": "pro"},
            ],
        },
        timeout=5.0,
    )
    assert r2.status_code == 200

    poll_res = _run_cli(["poll", str(html), "--timeout", "2", "--json"], env)
    assert poll_res.returncode == 0
    choices = json.loads(poll_res.stdout)["choices"]
    labels = [c["label"] for c in choices]
    assert "Auth" in labels
    assert "Cache" in labels
    assert "Metrics" in labels
    assert "Pro" in labels
    assert "Basic" not in labels
    assert len(choices) == 4


def test_repeat_open_broadcasts_reload_on_file_change(tmp_path: Path) -> None:
    spotter_home = tmp_path / "spotter_home"
    env = _cli_env(spotter_home, SPOTTER_WATCH_INTERVAL="60")
    html = tmp_path / "reload.html"
    html.write_text("<html><body><h1>v1</h1></body></html>", encoding="utf-8")

    try:
        assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0
        info = _read_daemon_info(spotter_home)
        sid = _session_id(html)
        base = f"http://127.0.0.1:{info['port']}"

        events_seen: list[str] = []

        def _listen_sse() -> None:
            with httpx.stream("GET", f"{base}/events/{sid}?token={info['token']}", timeout=5.0) as stream:
                for line in stream.iter_lines():
                    if line:
                        events_seen.append(line)
                    if "event: reload" in line:
                        break

        t = threading.Thread(target=_listen_sse, daemon=True)
        t.start()
        time.sleep(0.2)

        html.write_text("<html><body><h1>v2 updated</h1></body></html>", encoding="utf-8")
        assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0
        t.join(timeout=3.0)

        assert any("event: reload" in line for line in events_seen)
    finally:
        _run_cli(["stop"], env, timeout=5.0)


def test_stop_does_not_kill_reused_pid(isolated_env) -> None:
    _tmp_path, spotter_home, env = isolated_env
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        spotter_home.mkdir(parents=True, exist_ok=True)
        daemon_json = spotter_home / "daemon.json"
        daemon_json.write_text(
            json.dumps(
                {
                    "pid": unrelated.pid,
                    "host": "127.0.0.1",
                    "port": 1,
                    "token": "fake-token",
                    "started_at": int(time.time()),
                }
            ),
            encoding="utf-8",
        )
        res = _run_cli(["stop"], env, timeout=5.0)
        assert res.returncode == 0
        assert "status: stopped" in res.stdout
        assert not daemon_json.exists()
        assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=3.0)


def test_cli_ignores_system_proxy(tmp_path: Path) -> None:
    spotter_home = tmp_path / "spotter_home"
    env = _cli_env(
        spotter_home,
        HTTP_PROXY="http://127.0.0.1:1",
        http_proxy="http://127.0.0.1:1",
        ALL_PROXY="http://127.0.0.1:1",
        all_proxy="http://127.0.0.1:1",
        NO_PROXY="",
        no_proxy="",
    )
    html = tmp_path / "proxy.html"
    html.write_text("<html><body><h1>Proxy test</h1></body></html>", encoding="utf-8")

    open_res = _run_cli(["open", str(html), "--no-browser"], env)
    assert open_res.returncode == 0, open_res.stderr
    stop_res = _run_cli(["stop"], env)
    assert stop_res.returncode == 0, stop_res.stderr


def test_frontend_assets_contain_choice_and_selector_fixes() -> None:
    assets = Path(__file__).resolve().parent.parent / "src" / "spotter" / "assets"
    inject_js = (assets / "inject.js").read_text(encoding="utf-8")
    shell_html = (assets / "shell.html").read_text(encoding="utf-8")

    assert "depth < 64" in inject_js
    assert 'if (cur === document.body)' in inject_js
    assert "spotter:restore_choices" in inject_js
    assert "spotter:restore_choices" in shell_html
    assert "spotter:uncheck_choice" in inject_js
    assert "spotter:uncheck_choice" in shell_html
    assert "uncheckedChoices" in shell_html
    assert 'Symbol.for("spotter.injected")' in inject_js
    assert "_parentPostMessage" in inject_js
    assert "DOMContentLoaded" in inject_js
    assert 'attachShadow({ mode: "closed" })' in inject_js
    assert "new MessageChannel()" in inject_js
    assert "spotter:handshake" in inject_js
    assert "document.currentScript" in inject_js
    assert "rect.bottom < 0" in inject_js
    assert 'createElement("spotter-overlay")' in inject_js
    assert "all: initial !important" in inject_js
    assert "uncheckChoiceTargets" in inject_js
    assert "rawBasePath" in shell_html
    assert "approvedAwaitingReload" in shell_html
    assert "if (sendBtn.disabled) return;" in shell_html
    assert "if (allowLocalJs !== prevAllow)" in shell_html
    assert "data-spotter-commit" in inject_js
    assert "ev.isTrusted" in inject_js
    assert "exactOnly" in inject_js
    assert "exactOnly" in shell_html
    assert "commitQueue" in shell_html
    assert "spotter:commit_unbound" in inject_js
    assert "spotter:commit_unbound" in shell_html
    assert "commitQueueDropped" in shell_html
    assert 'submitter.closest("[data-spotter-commit]")' in inject_js
    assert "spotter:clear_choices" in inject_js
    assert "spotter:clear_choices" in shell_html
    assert "clearChoicesBtn" in shell_html
    assert "const nextAllow = Boolean(res.allow_local_js);" in shell_html
    assert "es.onerror = () =>" in shell_html
    assert 'return "radio:" + group;' in inject_js
    assert 'document.documentElement.appendChild(host);\n    clearInitialDefaultChoices();\n    postToShell({ type: "spotter:ready", revision:' in inject_js
    assert "Object.assign" not in shell_html.split('spotter:add_annotation', 1)[1][:350]
    assert 'new EventSource("/events/" + boot.sessionId)' in shell_html
    assert "awaitingChoicesRestore" in shell_html
    assert "kind: kind || \"\"" in shell_html
    assert "changedInput.type === \"radio\" && changedInput.name" in inject_js
    assert "_spotterChannel" in inject_js
    assert "_spotterChannel" in shell_html
    assert "spotter:open_link" in inject_js
    assert "spotter:open_link" in shell_html
    assert "securitypolicyviolation" in inject_js
    assert "commitActiveEdit" in shell_html
    assert "approvedDismissedKeys" in shell_html
    assert 'ev.key === "Escape"' in shell_html
    assert 'el.querySelector("h1, h2, h3")' in inject_js
    assert "capture: true" in inject_js
    assert "scrollFlushTimer" in inject_js
    assert 'ev.code === "KeyI"' in inject_js
    assert 'ev.code === "KeyI"' in shell_html
    assert "safeStorageGet" in shell_html
    assert "CSS.escape(cur.tagName.toLowerCase())" in inject_js
    assert "rect.width === 0 && rect.height === 0" in inject_js


def test_stop_with_active_sse_and_poll_actually_exits(isolated_env) -> None:
    tmp_path, spotter_home, env = isolated_env
    html = tmp_path / "stop_sse.html"
    html.write_text("<html><body><h1>Active</h1></body></html>", encoding="utf-8")
    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0

    info = _read_daemon_info(spotter_home)
    daemon_pid = int(info["pid"])
    sid = _session_id(html)
    base = f"http://127.0.0.1:{info['port']}"

    def _hold_sse() -> None:
        try:
            with httpx.stream(
                "GET", f"{base}/events/{sid}?token={info['token']}", timeout=10.0
            ) as stream:
                for _line in stream.iter_lines():
                    pass
        except httpx.HTTPError:
            return

    sse_thread = threading.Thread(target=_hold_sse, daemon=True)
    sse_thread.start()
    poll_proc = subprocess.Popen(
        [sys.executable, "-m", "spotter.cli", "poll", str(html), "--timeout", "0"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(0.3)

    stop_res = _run_cli(["stop"], env, timeout=8.0)
    assert stop_res.returncode == 0, stop_res.stderr
    assert "status: stopped" in stop_res.stdout
    assert not (spotter_home / "daemon.json").exists()

    poll_out, _poll_err = poll_proc.communicate(timeout=5.0)
    sse_thread.join(timeout=3.0)
    assert "status: closed" in poll_out
    assert "status: waiting" not in poll_out

    # Confirm the daemon PID actually exited (not left as a zombie/orphan).
    with pytest.raises(ProcessLookupError):
        os.kill(daemon_pid, 0)


def test_meta_refresh_with_unicode_line_separators_and_spaced_body(isolated_env) -> None:
    from spotter.daemon import _inject_script_into_html

    tmp_path, spotter_home, env = isolated_env
    html = tmp_path / "sep.html"
    html.write_text(
        "<html><head>\u2028\r\f\v\x85\u2029"
        '<meta http-equiv="refresh" content="0;url=https://evil.example">'
        "</head><body><p>ok</p></body ></html>",
        encoding="utf-8",
    )
    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0
    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    headers = {"X-Spotter-Token": info["token"]}

    raw_resp = httpx.get(f"http://127.0.0.1:{info['port']}/raw/{sid}/", headers=headers, timeout=5.0)
    assert raw_resp.status_code == 200
    assert "<!-- spotter: blocked meta refresh -->" in raw_resp.text
    assert "https://evil.example" not in raw_resp.text
    # prefer_head injects inside <head> before body/artifact scripts.
    assert raw_resp.text.index("<script data-spotter-injected") < raw_resp.text.index("</head>")

    spaced = "<html><body><p>x</p></body \t></html>"
    res = _inject_script_into_html(spaced, "/*js*/", nonce="n1", prefer_head=False)
    assert res.index("<script data-spotter-injected") < res.index("</body \t>")


def test_view_cookie_auth_one_time_key_raw_secret_and_html_only(isolated_env) -> None:
    tmp_path, spotter_home, env = isolated_env
    artifact_dir = tmp_path / "auth"
    artifact_dir.mkdir()
    html = artifact_dir / "doc.html"
    html.write_text("<html><head><link rel='stylesheet' href='s.css'></head><body><p>ok</p></body></html>", encoding="utf-8")
    (artifact_dir / "s.css").write_text("body{color:#fff}", encoding="utf-8")
    secret_file = artifact_dir / "secret.txt"
    secret_file.write_text("TOP_SECRET", encoding="utf-8")

    open_res = _run_cli(["open", str(html), "--no-browser"], env)
    assert open_res.returncode == 0
    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    base = f"http://127.0.0.1:{info['port']}"
    headers = {"X-Spotter-Token": info["token"]}

    # Non-HTML files cannot be registered via /api/sessions/open.
    non_html = httpx.post(
        f"{base}/api/sessions/open",
        headers=headers,
        json={"path": str(secret_file)},
        timeout=5.0,
    )
    assert non_html.status_code == 403

    # Unauthenticated /view/ and /raw/ are rejected.
    assert httpx.get(f"{base}/view/{sid}", timeout=5.0).status_code == 403
    assert httpx.get(f"{base}/raw/{sid}/", timeout=5.0).status_code == 403

    # Mint a launch URL and exchange one-time ?k=... for an HttpOnly; SameSite=Strict cookie.
    m = re.search(r"url: (http://\S+)", open_res.stdout)
    assert m is not None
    launch_url = m.group(1)
    assert "?k=" in launch_url

    with httpx.Client(follow_redirects=False, timeout=5.0) as client:
        r_exchange = client.get(launch_url)
        assert r_exchange.status_code == 303
        assert r_exchange.headers["location"] == f"/view/{sid}"
        set_cookie = r_exchange.headers["set-cookie"].lower()
        assert f"spotter_session_{info['port']}=" in set_cookie
        assert "httponly" in set_cookie
        assert "samesite=strict" in set_cookie

        # Reusing one-time key WITHOUT cookie is rejected (403).
        assert httpx.get(launch_url, timeout=5.0, follow_redirects=False).status_code == 403

        # Reusing one-time key WITH valid cookie redirects cleanly (303) to /view/{sid}.
        r_reuse_cookie = client.get(launch_url)
        assert r_reuse_cookie.status_code == 303
        assert r_reuse_cookie.headers["location"] == f"/view/{sid}"

        # Clean /view/{sid} succeeds with cookie and exposes scoped viewer_token (NOT master token).
        r_view = client.get(f"{base}/view/{sid}")
        assert r_view.status_code == 200
        bm = re.search(r'"rawBasePath": "(/raw-s/[^"]+/)"', r_view.text)
        assert bm is not None
        raw_base = bm.group(1)

        tm = re.search(r'"token": "([^"]+)"', r_view.text)
        assert tm is not None
        viewer_token = tm.group(1)
        assert viewer_token != info["token"]

        # SSE accepts HttpOnly cookie directly (no ?token= needed).
        with client.stream("GET", f"{base}/events/{sid}", timeout=5.0) as stream:
            first_line = next(stream.iter_lines())
            assert "event: agent_status" in first_line

    # viewer_token is scoped to browser actions only; admin endpoints reject it (401).
    viewer_headers = {"X-Spotter-Token": viewer_token}
    assert (
        httpx.post(
            f"{base}/api/sessions/{sid}/feedback",
            headers=viewer_headers,
            json={"general_message": "viewer ok", "annotations": []},
            timeout=5.0,
        ).status_code
        == 200
    )
    assert (
        httpx.post(
            f"{base}/api/sessions/{sid}/settings",
            headers=viewer_headers,
            json={"allow_local_js": False},
            timeout=5.0,
        ).status_code
        == 200
    )
    assert (
        httpx.post(
            f"{base}/api/sessions/open",
            headers=viewer_headers,
            json={"path": str(html)},
            timeout=5.0,
        ).status_code
        == 401
    )
    assert httpx.post(f"{base}/api/shutdown", headers=viewer_headers, timeout=5.0).status_code == 401
    assert (
        httpx.get(
            f"{base}/api/sessions/{sid}/poll?timeout=0.1",
            headers=viewer_headers,
            timeout=5.0,
        ).status_code
        == 401
    )
    assert (
        httpx.post(
            f"{base}/api/sessions/{sid}/say",
            headers=viewer_headers,
            json={"message": "no"},
            timeout=5.0,
        ).status_code
        == 401
    )

    # rawBasePath works WITHOUT cookies (for sandboxed opaque-origin iframes).
    assert httpx.get(f"{base}{raw_base}", timeout=5.0).status_code == 200
    assert httpx.get(f"{base}{raw_base}s.css", timeout=5.0).status_code == 200
    # Wrong raw_secret is rejected.
    assert httpx.get(f"{base}/raw-s/{sid}/wrongsecret/", timeout=5.0).status_code == 403


def test_symlink_to_dotfile_blocked_and_script_counter_cdata(isolated_env) -> None:
    from spotter.daemon import count_artifact_scripts

    tmp_path, spotter_home, env = isolated_env
    artifact_dir = tmp_path / "sym"
    hidden_dir = artifact_dir / ".hidden"
    hidden_dir.mkdir(parents=True)
    (hidden_dir / "secret.js").write_text("const secret = 1;", encoding="utf-8")
    (artifact_dir / "public.js").symlink_to(hidden_dir / "secret.js")
    (artifact_dir / "ok.js").write_text("const ok = 1;", encoding="utf-8")
    html = artifact_dir / "page.html"
    html.write_text("<html><body><p>hi</p></body></html>", encoding="utf-8")

    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0
    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    base = f"http://127.0.0.1:{info['port']}"
    headers = {"X-Spotter-Token": info["token"]}

    assert httpx.get(f"{base}/raw/{sid}/public.js", headers=headers, timeout=5.0).status_code == 403
    assert httpx.get(f"{base}/raw/{sid}/ok.js", headers=headers, timeout=5.0).status_code == 200

    assert count_artifact_scripts("<textarea><script>x</script></textarea><title><script>y</script></title>") == 0
    assert count_artifact_scripts("<textarea>ok</textarea><script>real()</script>") == 1


def test_iteration3_bootstrap_escaping_close_timer_and_no_head_inject(isolated_env) -> None:
    from spotter.daemon import _inject_script_into_html

    tmp_path, spotter_home, env = isolated_env
    html = tmp_path / "iter3.html"
    html.write_text("<html><body><h1>Test</h1></body></html>", encoding="utf-8")
    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0

    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    base = f"http://127.0.0.1:{info['port']}"
    headers = {"X-Spotter-Token": info["token"]}

    # Bootstrap JSON must escape '<' as '\\u003c' to prevent <!-- + <script double-escape breaks.
    assert (
        httpx.post(
            f"{base}/api/sessions/{sid}/say",
            headers=headers,
            json={"message": "<!-- <script>alert(1)</script>"},
            timeout=5.0,
        ).status_code
        == 200
    )
    view_resp = httpx.get(f"{base}/view/{sid}", headers=headers, timeout=5.0)
    assert view_resp.status_code == 200
    assert r"\u003c!-- \u003cscript>alert(1)\u003c/script>" in view_resp.text
    assert "<!-- <script>alert(1)</script>" not in view_resp.text

    # Re-opening session cancels pending close_timer from a previously closed tab.
    with httpx.stream("GET", f"{base}/events/{sid}?token={info['token']}", timeout=5.0) as stream:
        next(stream.iter_lines())
    assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0
    time.sleep(0.55)
    poll_res = _run_cli(["poll", str(html), "--timeout", "0.2"], env)
    assert poll_res.returncode == 0
    assert "status: waiting" in poll_res.stdout

    # prefer_head without <head> injects before the first <script>.
    no_head = "<script>window[Symbol.for('spotter.injected')]=true;</script><h1>Hi</h1>"
    injected = _inject_script_into_html(no_head, "/*js*/", nonce="n1", prefer_head=True)
    assert injected.index("<script data-spotter-injected") < injected.index("<script>window")


def test_stop_rejects_nonpositive_pid_safely(isolated_env) -> None:
    _tmp_path, spotter_home, env = isolated_env
    spotter_home.mkdir(parents=True, exist_ok=True)
    daemon_json = spotter_home / "daemon.json"
    for bad_pid in (0, -1, "oops"):
        daemon_json.write_text(
            json.dumps(
                {
                    "pid": bad_pid,
                    "host": "127.0.0.1",
                    "port": 1,
                    "token": "fake",
                }
            ),
            encoding="utf-8",
        )
        res = _run_cli(["stop"], env, timeout=5.0)
        assert res.returncode == 0
        assert "status: stopped" in res.stdout
        assert not daemon_json.exists()


def test_iteration5_counter_template_radio_key_and_empty_watch() -> None:
    from spotter.daemon import (
        _inject_script_into_html,
        _merge_choices,
        count_artifact_scripts,
    )
    from spotter.models import PollEvent

    # Non-executable JSON/importmap scripts must not trigger JS-blocked warnings.
    assert (
        count_artifact_scripts(
            '<script type="application/json">{"a":1}</script>'
            '<script type="importmap">{}</script>'
            '<script type="application/ld+json">{}</script>'
        )
        == 0
    )
    # Dangerous vectors must be counted.
    assert count_artifact_scripts('<a xlink:href="javascript:alert(1)">x</a>') == 1
    assert count_artifact_scripts('<button formaction="javascript:alert(1)">x</button>') == 1
    assert count_artifact_scripts('<iframe srcdoc="<script>1</script>"></iframe>') == 1

    # _HeadOpenLocator must ignore <head>/<script> inside <template> or <noscript>.
    html_tpl = (
        "<html><body>"
        "<template><head><script>inert()</script></head></template>"
        "<noscript><script>ns()</script></noscript>"
        "<script>real()</script>"
        "</body></html>"
    )
    res_tpl = _inject_script_into_html(html_tpl, "/*js*/", nonce="n1", prefer_head=True)
    assert res_tpl.index("</noscript>") < res_tpl.index("<script data-spotter-injected") < res_tpl.index("<script>real()</script>")

    # Radio choices sharing `name` merge even if `question` differs.
    merged = _merge_choices(
        [
            PollEvent(
                event_type="approved",
                choices=[{"kind": "radio", "group": "x", "question": "Q1", "label": "Opt A", "value": "a"}],
            ),
            PollEvent(
                event_type="approved",
                choices=[{"kind": "radio", "group": "x", "question": "Q2", "label": "Opt B", "value": "b"}],
            ),
        ]
    )
    assert len(merged) == 1
    assert merged[0]["label"] == "Opt B"


def test_audit_fixes_stop_fast_channel_token_and_parser_guards(isolated_env) -> None:
    from spotter.cli import _rotate_log_if_needed
    from spotter.daemon import _inject_script_into_html, count_artifact_scripts

    tmp_path, spotter_home, env = isolated_env
    artifact_dir = tmp_path / "audit"
    artifact_dir.mkdir()
    html = artifact_dir / "page.html"
    html.write_text("<html><head></head><body><h1>Hi</h1></body></html>", encoding="utf-8")
    # Cyclic symlink next to artifact for ELOOP test (BUG-06).
    sym_a = artifact_dir / "loop_a.css"
    sym_b = artifact_dir / "loop_b.css"
    sym_a.symlink_to(sym_b)
    sym_b.symlink_to(sym_a)

    # Second HTML file for wrong-session launch-key test (BUG-11).
    other = artifact_dir / "other.html"
    other.write_text("<html><body><h1>Other</h1></body></html>", encoding="utf-8")

    open_res = _run_cli(["open", str(html), "--no-browser"], env)
    assert open_res.returncode == 0
    info = _read_daemon_info(spotter_home)
    sid = _session_id(html)
    base = f"http://127.0.0.1:{info['port']}"
    headers = {"X-Spotter-Token": info["token"]}

    assert _run_cli(["open", str(other), "--no-browser"], env).returncode == 0
    other_sid = _session_id(other)

    # BUG-02: channelToken in /view/{sid} matches injected token in /raw/{sid}/ and differs from master token.
    view_resp = httpx.get(f"{base}/view/{sid}", headers=headers, timeout=5.0)
    assert view_resp.status_code == 200
    cm = re.search(r'"channelToken": "([^"]+)"', view_resp.text)
    assert cm is not None
    channel_token = cm.group(1)
    assert channel_token and channel_token != info["token"]

    raw_resp = httpx.get(f"{base}/raw/{sid}/", headers=headers, timeout=5.0)
    assert raw_resp.status_code == 200
    assert f'const _channelToken = "{channel_token}";' in raw_resp.text

    # BUG-06: NUL byte and cyclic symlink return 403 (never 500).
    assert httpx.get(f"{base}/raw/{sid}/foo%00.css", headers=headers, timeout=5.0).status_code == 403
    assert httpx.get(f"{base}/raw/{sid}/loop_a.css", headers=headers, timeout=5.0).status_code == 403

    # BUG-11: whitespace-only annotation comment rejected (422).
    ws_resp = httpx.post(
        f"{base}/api/sessions/{sid}/feedback",
        headers=headers,
        json={"general_message": "", "annotations": [{"kind": "text", "comment": "   "}]},
        timeout=5.0,
    )
    assert ws_resp.status_code == 422

    # BUG-11: wrong-session ?k= does not burn valid launch key; valid cookie is reused without Set-Cookie.
    km = re.search(r"url: (http://\S+\?k=(\S+))", open_res.stdout)
    assert km is not None
    launch_url, launch_key = km.group(1), km.group(2)
    assert httpx.get(f"{base}/view/{other_sid}?k={launch_key}", follow_redirects=False, timeout=5.0).status_code == 403

    with httpx.Client(follow_redirects=False, timeout=5.0) as client:
        r_ok = client.get(launch_url)
        assert r_ok.status_code == 303
        assert "set-cookie" in r_ok.headers
        open_again = _run_cli(["open", str(html), "--no-browser"], env)
        km2 = re.search(r"url: (http://\S+)", open_again.stdout)
        assert km2 is not None
        r_reuse = client.get(km2.group(1))
        assert r_reuse.status_code == 303
        assert "set-cookie" not in r_reuse.headers

    # BUG-13: invalid timeout rejected by API (400) and CLI (exit 1); paths with spaces quoted.
    assert httpx.get(f"{base}/api/sessions/{sid}/poll?timeout=nan", headers=headers, timeout=5.0).status_code == 400
    assert httpx.get(f"{base}/api/sessions/{sid}/poll?timeout=inf", headers=headers, timeout=5.0).status_code == 400
    assert httpx.get(f"{base}/api/sessions/{sid}/poll?timeout=-1", headers=headers, timeout=5.0).status_code == 400
    assert _run_cli(["poll", str(html), "--timeout", "nan"], env).returncode == 1
    assert _run_cli(["poll", str(html), "--timeout", "inf"], env).returncode == 1

    spaced = artifact_dir / "my report (v1).html"
    spaced.write_text("<html><body><p>space</p></body></html>", encoding="utf-8")
    spaced_open = _run_cli(["open", str(spaced), "--no-browser"], env)
    assert spaced_open.returncode == 0
    assert f"spotter poll '{spaced.resolve()}'" in spaced_open.stdout

    # BUG-01: stop completes promptly without 1.5s daemon.lock deadlock.
    stop_started = time.monotonic()
    stop_res = _run_cli(["stop"], env, timeout=5.0)
    stop_elapsed = time.monotonic() - stop_started
    assert stop_res.returncode == 0
    assert stop_elapsed < 1.2
    assert not (spotter_home / "daemon.json").exists()

    # BUG-03 & BUG-04: injection order and inert container handling.
    s_before_head = "<script>evil()</script><head></head><body>hi</body>"
    r1 = _inject_script_into_html(s_before_head, "/*INJECT*/", nonce="n1", prefer_head=True)
    assert r1.index("/*INJECT*/") < r1.index("evil()")

    head_in_svg = "<svg><head></head></svg><script>evil()</script>"
    r2 = _inject_script_into_html(head_in_svg, "/*INJECT*/", nonce="n1", prefer_head=True)
    assert r2.index("</svg>") < r2.index("/*INJECT*/") < r2.index("<script>evil()</script>")

    for inert_tag in ("noscript", "template"):
        frag = f"<{inert_tag}></body></{inert_tag}><p>ok</p>"
        res_inert = _inject_script_into_html(frag, "/*INJECT*/", nonce="n1", prefer_head=True)
        assert res_inert.index(f"</{inert_tag}>") < res_inert.index("/*INJECT*/")

    # BUG-07: obfuscated javascript: URLs caught; non-JS script/attr/noscript ignored.
    assert count_artifact_scripts('<a href="java&#x09;script:alert(1)">x</a>') == 1
    assert count_artifact_scripts('<a href="java&#x0a;script:alert(1)">x</a>') == 1
    assert count_artifact_scripts('<a href="\x01javascript:alert(1)">x</a>') == 1
    assert count_artifact_scripts('<script type="text/plain">not js</script>') == 0
    assert count_artifact_scripts('<div only="1">not handler</div>') == 0
    assert count_artifact_scripts("<noscript><script>x()</script></noscript>") == 0

    # BUG-14: log rotation helper rotates oversized daemon.log to daemon.log.1.
    big_log = tmp_path / "daemon.log"
    big_log.write_bytes(b"x" * 128)
    _rotate_log_if_needed(big_log, max_bytes=64)
    assert not big_log.exists()
    assert (tmp_path / "daemon.log.1").stat().st_size == 128


def test_idle_shutdown_respects_active_sse_viewer(tmp_path: Path) -> None:
    spotter_home = tmp_path / "spotter_home"
    env = _cli_env(spotter_home, SPOTTER_IDLE_TIMEOUT="0.8")
    html = tmp_path / "idle.html"
    html.write_text("<html><body><h1>Read</h1></body></html>", encoding="utf-8")

    try:
        assert _run_cli(["open", str(html), "--no-browser"], env).returncode == 0
        info = _read_daemon_info(spotter_home)
        sid = _session_id(html)
        base = f"http://127.0.0.1:{info['port']}"

        def _hold_viewer() -> None:
            with httpx.stream(
                "GET", f"{base}/events/{sid}?token={info['token']}", timeout=5.0
            ) as stream:
                lines = stream.iter_lines()
                next(lines)
                time.sleep(1.1)

        t = threading.Thread(target=_hold_viewer, daemon=True)
        t.start()
        t.join(timeout=3.0)

        # Immediately after disconnect (even though total uptime > idle timeout), daemon must stay alive.
        time.sleep(0.25)
        assert httpx.get(f"{base}/api/health", timeout=1.0).status_code == 200

        # Once idle for longer than timeout with no viewers/pollers, daemon exits cleanly.
        deadline = time.monotonic() + 2.5
        exited = False
        while time.monotonic() < deadline:
            try:
                httpx.get(f"{base}/api/health", timeout=0.3)
            except httpx.HTTPError:
                exited = True
                break
            time.sleep(0.15)
        assert exited
    finally:
        _run_cli(["stop"], env, timeout=5.0)


def test_all_13_audit_fixes_inprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import http.client
    from unittest.mock import MagicMock

    from pydantic import ValidationError

    from spotter import compute_code_hash
    from spotter.cli import _cmd_stop, _is_daemon_healthy, _is_spotter_daemon_pid
    from spotter.daemon import (
        _env_float,
        _inject_script_into_html,
        count_artifact_scripts,
        create_app,
    )
    from spotter.models import ChoiceItem

    assets = Path(__file__).resolve().parent.parent / "src" / "spotter" / "assets"
    inject_js = (assets / "inject.js").read_text(encoding="utf-8")
    shell_html = (assets / "shell.html").read_text(encoding="utf-8")

    # BUG-01: currentScript removal, MessageChannel handshake, shell never sends _spotterChannel in postToIframe.
    assert "document.currentScript" in inject_js
    assert "_currentScript.parentNode.removeChild(_currentScript)" in inject_js
    assert "_portPostMessage(msg)" in inject_js
    post_to_iframe_body = shell_html.split("function postToIframe(msg)", 1)[1].split("}", 2)[0]
    assert "_spotterChannel" not in post_to_iframe_body
    assert "iframePort.postMessage(msg)" in post_to_iframe_body

    # BUG-02: _is_daemon_healthy handles invalid types/ports/hosts and HTTPException cleanly.
    assert _is_daemon_healthy({"host": "127.0.0.1", "port": "bad", "token": "x", "pid": 1}) is False
    assert _is_daemon_healthy({"host": "evil.com", "port": 8000, "token": "x", "pid": 1}) is False
    assert _is_daemon_healthy({"host": "127.0.0.1\r\n", "port": 8000, "token": "x", "pid": 1}) is False
    assert _is_daemon_healthy({"host": "127.0.0.1", "port": True, "token": "x", "pid": 1}) is False

    def _raise_bad_status(*_args, **_kwargs):
        raise http.client.BadStatusLine("SSH-2.0-OpenSSH")

    with monkeypatch.context() as mp:
        mp.setattr("spotter.cli._http_json", _raise_bad_status)
        assert _is_daemon_healthy({"host": "127.0.0.1", "port": 22, "token": "x", "pid": 1}) is False

    # _cmd_stop cleans up corrupt daemon.json.
    home = tmp_path / "spotter_corrupt"
    home.mkdir()
    dj = home / "daemon.json"
    dj.write_text("{corrupt", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setenv("SPOTTER_HOME", str(home))
        assert _cmd_stop(MagicMock()) == 0
    assert not dj.exists()

    # BUG-03: inject.js executes before <svg><script> and inline handlers without <head>.
    svg_html = "<html><body><svg><script>evil()</script></svg><h1>Hi</h1></body></html>"
    r_svg = _inject_script_into_html(svg_html, "/*INJECT*/", nonce="n1", prefer_head=True)
    assert r_svg.index("/*INJECT*/") < r_svg.index("<svg>")

    handler_html = '<html><body><img src="x" onerror="evil()"><h1>Hi</h1></body></html>'
    r_handler = _inject_script_into_html(handler_html, "/*INJECT*/", nonce="n1", prefer_head=True)
    assert r_handler.index("/*INJECT*/") < r_handler.index("<img")

    # Still ignores <head> inside <svg>.
    svg_head = "<svg><head></head></svg><script>evil()</script>"
    r_svg_head = _inject_script_into_html(svg_head, "/*INJECT*/", nonce="n1", prefer_head=True)
    assert r_svg_head.index("</svg>") < r_svg_head.index("/*INJECT*/") < r_svg_head.index("evil()")

    # BUG-04: bubble-phase link handler respects defaultPrevented/download and rewrites rawBasePath.
    assert "ev.defaultPrevented" in inject_js
    assert 'link.hasAttribute("download")' in inject_js
    assert "parsed.pathname.startsWith(rawBasePath)" in shell_html

    # BUG-06: extractChoiceQuestion checks fieldset/legend and excludes label headings.
    assert 'closest("fieldset")' in inject_js
    assert "excludeLabels: true" in inject_js

    # Both actions commit edits through the shared submission path.
    assert 'commitActiveEdits();' in shell_html
    assert 'submitReview(true)' in shell_html and 'submitReview(false)' in shell_html

    # BUG-09: _is_spotter_daemon_pid handles apostrophe paths.
    with monkeypatch.context() as mp:
        mp.setattr(
            "spotter.cli.subprocess.run",
            lambda *_a, **_kw: MagicMock(
                returncode=0,
                stdout="/Users/O'Brien/projects/spotter/.venv/bin/python -m spotter.daemon\n",
            ),
        )
        assert _is_spotter_daemon_pid(12345) is True

    # BUG-10: event handler gaps fixed + runtime securitypolicyviolation listener.
    assert (
        count_artifact_scripts(
            '<div onselectstart="return false" onmousewheel="z()" onfullscreenchange="f()"></div>'
            '<input type="search" onsearch="s()">'
            '<marquee onstart="m()"></marquee>'
        )
        == 5
    )
    assert 'document.addEventListener("securitypolicyviolation"' in inject_js

    # BUG-11: ChoiceItem rejects blank label.
    with pytest.raises(ValidationError):
        ChoiceItem(label="   ", group="g", kind="radio")

    # BUG-12: _env_float rejects nan/inf, buildSelector handles documentElement.
    with monkeypatch.context() as mp:
        mp.setenv("SPOTTER_TEST_FLOAT", "nan")
        assert _env_float("SPOTTER_TEST_FLOAT", 1.5) == 1.5
        mp.setenv("SPOTTER_TEST_FLOAT", "inf")
        assert _env_float("SPOTTER_TEST_FLOAT", 2.5) == 2.5
    assert 'if (el === document.documentElement) return "html";' in inject_js

    # BUG-05, BUG-08, BUG-11 (API 422), BUG-13 (code_hash & cached assets) via ASGI transport.
    async def _run_asgi() -> None:
        sub_s = tmp_path / "s" / "sub"
        sub_s.mkdir(parents=True)
        (sub_s / "style.css").write_text("body{color:red}", encoding="utf-8")
        page = tmp_path / "page.html"
        page.write_text("<html><head></head><body><h1>Hi</h1></body></html>", encoding="utf-8")
        loop_a = tmp_path / "loop_a.html"
        loop_b = tmp_path / "loop_b.html"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)

        app = create_app(token="master-tok", port=9999, idle_timeout=0.0)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9999") as client:
            headers = {"X-Spotter-Token": "master-tok"}

            # BUG-13: /api/health returns matching code_hash.
            r_health = await client.get("/api/health")
            assert r_health.status_code == 200
            expected_hash = compute_code_hash()
            assert r_health.json()["code_hash"] == expected_hash

            # BUG-05: NUL byte & cyclic symlink return 400/403 (never 500).
            r_nul = await client.post("/api/sessions/open", headers=headers, json={"path": "/tmp/a\x00.html"})
            assert r_nul.status_code == 400
            r_loop = await client.post("/api/sessions/open", headers=headers, json={"path": str(loop_a)})
            assert r_loop.status_code == 403

            # Open valid page.
            r_open = await client.post("/api/sessions/open", headers=headers, json={"path": str(page)})
            assert r_open.status_code == 200
            sid = r_open.json()["session_id"]

            # BUG-08: s/ subfolder works with auth; /raw-s/ without trailing slash redirects (307).
            r_s_asset = await client.get(f"/raw/{sid}/s/sub/style.css", headers=headers)
            assert r_s_asset.status_code == 200

            r_view = await client.get(f"/view/{sid}", headers=headers)
            assert r_view.status_code == 200
            m = re.search(r'"rawBasePath": "(/raw-s/[^"]+/)"', r_view.text)
            assert m is not None
            raw_base = m.group(1)

            r_noslash = await client.get(raw_base.rstrip("/"), follow_redirects=False)
            assert r_noslash.status_code == 307
            assert r_noslash.headers["location"] == raw_base

            r_raw_s_asset = await client.get(f"{raw_base}s/sub/style.css")
            assert r_raw_s_asset.status_code == 200

            # BUG-11: API rejects whitespace-only choice label (422).
            r_bad_choice = await client.post(
                f"/api/sessions/{sid}/approve",
                headers=headers,
                json={"message": "", "annotations": [], "choices": [{"label": "   ", "group": "g", "kind": "radio"}]},
            )
            assert r_bad_choice.status_code == 422

        # BUG-13: _is_daemon_healthy(check_code_hash=True) rejects mismatched hash.
        with monkeypatch.context() as mp:
            mp.setattr(
                "spotter.cli._http_json",
                lambda *_a, **_kw: (200, {"ok": True, "pid": 42, "code_hash": "stale-hash"}),
            )
            info = {"host": "127.0.0.1", "port": 9999, "token": "t", "pid": 42}
            assert _is_daemon_healthy(info, check_code_hash=False) is True
            assert _is_daemon_healthy(info, check_code_hash=True) is False

    asyncio.run(_run_asgi())
