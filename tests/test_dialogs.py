"""Tests for linking reports to Codex and Antigravity conversations (stage 1.2)."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from spotter import cli
from spotter.daemon import create_app


@contextmanager
def server():
    with TestClient(
        create_app("test-token", 8077),
        base_url="http://127.0.0.1:8077",
        headers={"X-Spotter-Token": "test-token"},
    ) as client:
        yield client


def test_detect_dialog_codex_agy_and_terminal() -> None:
    assert cli._detect_dialog({}) is None
    assert cli._detect_dialog({"CODEX_THREAD_ID": "   "}) is None
    assert cli._detect_dialog({"CODEX_THREAD_ID": "codex-1"}) == ("codex", "codex-1")
    assert cli._detect_dialog(
        {
            "ANTIGRAVITY_ROOT_CONVERSATION_ID": "agy-root",
            "ANTIGRAVITY_CONVERSATION_ID": "agy-child",
        }
    ) == ("agy", "agy-root")
    assert cli._detect_dialog({"ANTIGRAVITY_CONVERSATION_ID": "agy-child"}) == (
        "agy",
        "agy-child",
    )
    assert cli._detect_dialog(
        {
            "ANTIGRAVITY_ROOT_CONVERSATION_ID": "   ",
            "ANTIGRAVITY_CONVERSATION_ID": "agy-child",
        }
    ) == ("agy", "agy-child")
    assert cli._detect_dialog(
        {
            "CODEX_THREAD_ID": "codex-1",
            "ANTIGRAVITY_ROOT_CONVERSATION_ID": "agy-root",
            "ANTIGRAVITY_AGENT": "1",
        }
    ) == ("agy", "agy-root")
    assert cli._detect_dialog(
        {
            "CODEX_THREAD_ID": "codex-1",
            "ANTIGRAVITY_ROOT_CONVERSATION_ID": "agy-root",
        }
    ) == ("codex", "codex-1")


def test_detect_project_root_finds_git_root_or_cwd(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    nested = repo / "src" / "sub"
    nested.mkdir(parents=True)
    (repo / ".git").mkdir()
    artifact = nested / "plan.html"
    assert cli._detect_project_root(artifact, cwd=nested) == repo.resolve()

    # Opening repo B's report from repo A prefers repo B's git root.
    repo_b = tmp_path / "repo_b"
    repo_b_docs = repo_b / "docs"
    repo_b_docs.mkdir(parents=True)
    (repo_b / ".git").mkdir()
    artifact_b = repo_b_docs / "plan.html"
    assert cli._detect_project_root(artifact_b, cwd=nested) == repo_b.resolve()

    # Reports stored under SPOTTER_HOME/artifacts ignore any git repo above SPOTTER_HOME
    # and resolve project from cwd.
    fake_root = tmp_path / "home_repo"
    (fake_root / ".git").mkdir(parents=True)
    spotter_home = fake_root / ".spotter"
    artifact_central = spotter_home / "artifacts" / "demo" / "plan.html"
    artifact_central.parent.mkdir(parents=True)
    monkeypatch.setenv("SPOTTER_HOME", str(spotter_home))
    assert cli._detect_project_root(artifact_central, cwd=nested) == repo.resolve()

    worktree = tmp_path / "worktree"
    worktree_sub = worktree / "nested"
    worktree_sub.mkdir(parents=True)
    (worktree / ".git").write_text("gitdir: /some/path\n", encoding="utf-8")
    assert cli._detect_project_root(artifact_central, cwd=worktree_sub) == worktree.resolve()

    plain = tmp_path / "plain"
    plain.mkdir()
    assert cli._detect_project_root(artifact_central, cwd=plain) == plain.resolve()


def test_open_links_codex_agy_and_terminal_without_duplicates(tmp_path: Path) -> None:
    path = tmp_path / "plan.html"
    path.write_text("<p>Plan</p>", encoding="utf-8")

    with server() as client:
        # Codex opens twice -> single creator link.
        first = client.post(
            "/api/sessions/open",
            json={
                "path": str(path),
                "project": "/projects/spotter",
                "tool": "codex",
                "conversation_id": "thread-1",
            },
        ).raise_for_status().json()
        sid = first["session_id"]
        client.post(
            "/api/sessions/open",
            json={
                "path": str(path),
                "project": "/tmp/elsewhere",
                "tool": "codex",
                "conversation_id": "thread-1",
            },
        ).raise_for_status()

        # Antigravity opens twice -> second non-creator link.
        client.post(
            "/api/sessions/open",
            json={
                "path": str(path),
                "project": "/projects/spotter",
                "tool": "agy",
                "conversation_id": "conv-2",
            },
        ).raise_for_status()
        client.post(
            "/api/sessions/open",
            json={
                "path": str(path),
                "project": "/projects/spotter",
                "tool": "agy",
                "conversation_id": "conv-2",
            },
        ).raise_for_status()

        # Plain terminal open without dialog metadata -> changes nothing.
        client.post("/api/sessions/open", json={"path": str(path)}).raise_for_status()

        # Clearing chat history must NOT erase dialog links.
        client.post(
            f"/api/sessions/{sid}/feedback",
            json={"general_message": "hello"},
        ).raise_for_status()
        client.post(
            "/api/history", json={"path": str(path), "clear": True}
        ).raise_for_status()

        dialogs = client.get(f"/api/sessions/{sid}/dialogs").raise_for_status().json()["dialogs"]
        assert [(d["tool"], d["conversation_id"], d["is_creator"]) for d in dialogs] == [
            ("codex", "thread-1", True),
            ("agy", "conv-2", False),
        ]
        assert all(d["project"] == "/projects/spotter" for d in dialogs)

        # Reject NUL byte in dialog metadata.
        bad = client.post(
            "/api/sessions/open",
            json={
                "path": str(path),
                "project": "bad\x00proj",
                "tool": "codex",
                "conversation_id": "thread-9",
            },
        )
        assert bad.status_code == 400

    # Survives daemon restart.
    with server() as client:
        reopened = client.post("/api/sessions/open", json={"path": str(path)}).raise_for_status().json()
        dialogs = (
            client.get(f"/api/sessions/{reopened['session_id']}/dialogs")
            .raise_for_status()
            .json()["dialogs"]
        )
        assert [(d["tool"], d["conversation_id"], d["is_creator"]) for d in dialogs] == [
            ("codex", "thread-1", True),
            ("agy", "conv-2", False),
        ]


def test_cli_open_persists_dialog_links_from_env(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "myrepo"
    sub = repo / "docs"
    sub.mkdir(parents=True)
    (repo / ".git").mkdir()
    path = sub / "plan.html"
    path.write_text("<p>Plan</p>", encoding="utf-8")
    monkeypatch.chdir(sub)

    for key in (
        "CODEX_THREAD_ID",
        "ANTIGRAVITY_ROOT_CONVERSATION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_AGENT",
    ):
        monkeypatch.delenv(key, raising=False)

    with server() as client:

        def request(method, url, *, token, payload=None, timeout=None):
            response = client.request(
                method, url, headers={"X-Spotter-Token": token}, json=payload
            )
            return response.status_code, response.json()

        monkeypatch.setattr(
            cli,
            "_ensure_daemon",
            lambda: {"host": "127.0.0.1", "port": 8077, "token": "test-token"},
        )
        monkeypatch.setattr(cli, "_http_json", request)

        # Open from Codex.
        monkeypatch.setenv("CODEX_THREAD_ID", "codex-thread-abc")
        assert cli.main(["open", "--no-browser", str(path)]) == 0

        # Open from Antigravity (root preferred over child).
        monkeypatch.delenv("CODEX_THREAD_ID")
        monkeypatch.setenv("ANTIGRAVITY_ROOT_CONVERSATION_ID", "agy-root-xyz")
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "agy-child-123")
        assert cli.main(["open", "--no-browser", str(path)]) == 0

        # Open from plain terminal (no env vars).
        monkeypatch.delenv("ANTIGRAVITY_ROOT_CONVERSATION_ID")
        monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
        assert cli.main(["open", "--no-browser", str(path)]) == 0

        sid = cli._compute_session_id(path.resolve())
        dialogs = client.get(f"/api/sessions/{sid}/dialogs").raise_for_status().json()["dialogs"]
        assert [(d["tool"], d["conversation_id"], d["is_creator"]) for d in dialogs] == [
            ("codex", "codex-thread-abc", True),
            ("agy", "agy-root-xyz", False),
        ]
        assert all(d["project"] == str(repo.resolve()) for d in dialogs)

        # Also verify raw SQLite table has exactly 2 rows.
        db_path = Path(os.environ["SPOTTER_HOME"]) / "history.db"
        with closing(sqlite3.connect(db_path)) as db:
            count = db.execute("SELECT COUNT(*) FROM report_dialogs").fetchone()[0]
            assert count == 2
