"""Exercise real SQLite commits across independent daemon lifetimes."""

import asyncio
import hashlib
import json
import os
import sqlite3
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from spotter import cli, ensure_private_home, skill
from spotter.daemon import create_app
from spotter.history import History
from spotter.models import SentBatch, SessionState


@contextmanager
def server():
    with TestClient(
        create_app("test-token", 8077),
        base_url="http://127.0.0.1:8077",
        headers={"X-Spotter-Token": "test-token"},
    ) as client:
        yield client


def open_page(client, path):
    opened = (
        client.post("/api/sessions/open", json={"path": str(path)})
        .raise_for_status()
        .json()
    )
    page = client.get(opened["url"]).raise_for_status().text
    boot, _ = json.JSONDecoder().raw_decode(
        page.split("window.__SPOTTER_BOOTSTRAP__ = ", 1)[1]
    )
    return "/api/sessions/" + opened["session_id"], boot


def poll(client, url):
    return client.get(url + "/poll?timeout=0.01").raise_for_status().json()


def test_history_and_queue_restart(tmp_path):
    path = tmp_path / "plan.html"
    path.write_text("<p>Original</p>")
    notes = [
        {"kind": "text", "quote": "Original", "comment": "Why?", "selector": "p"},
        {
            "kind": "element",
            "html_snippet": "<p>Original</p>",
            "heading": "Plan",
            "comment": "Как?",
        },
    ]
    with server() as client:
        url, first = open_page(client, path)
        client.post(
            url + "/feedback", json={"general_message": "one"}
        ).raise_for_status()
        assert poll(client, url)["general_message"] == "one"
        client.post(url + "/say", json={"message": "Ответ"}).raise_for_status()
        client.post(
            url + "/feedback", json={"general_message": "two", "annotations": notes}
        ).raise_for_status()
    db = Path(os.environ["SPOTTER_HOME"]) / "history.db"
    assert db.exists()
    for key in ("token", "channelToken", "rawBasePath"):
        assert first[key].encode() not in db.read_bytes()
    with server() as client:
        url, page = open_page(client, path)
        assert [b["general_message"] for b in page["sentHistory"]] == ["one", "two"]
        assert page["agentMessages"][0]["text"] == "Ответ"
        assert first["token"] != page["token"]
        for _ in range(2):
            items = client.get(url + "/history").json()["entries"]
            assert [item["kind"] for item in items] == ["feedback", "agent", "feedback"]
        result = poll(client, url)
        assert result["general_message"] == "two"
        assert result["annotations"] == page["sentHistory"][1]["annotations"]
        assert result["annotations"][1]["html_snippet"] == notes[1]["html_snippet"]
    path.write_text("<p>Changed</p>")
    with server() as client:
        url, page = open_page(client, path)
        assert len(page["sentHistory"]) == 2
        assert poll(client, url)["status"] == "waiting"
        renamed = path.rename(tmp_path / "renamed.html")
        _, page = open_page(client, renamed)
        assert not page["sentHistory"] and not page["agentMessages"]


def test_pending_approval_expires_on_restart(tmp_path):
    path = tmp_path / "plan.html"
    path.write_text("same file")
    with server() as client:
        url, _ = open_page(client, path)
        client.post(
            url + "/approve", json={"message": "comment", "choices": [{"label": "A"}]}
        ).raise_for_status()
    with server() as client:
        url, page = open_page(client, path)
        assert page["sentHistory"][0]["kind"] == "approved"
        result = poll(client, url)
        assert result["status"] == "feedback" and "choices" not in result
        assert result["general_message"] == "comment"
        assert result["approval_invalidated"] == "daemon_restarted"
        assert "expired" in cli._format_poll_output(result, path)
        assert poll(client, url)["status"] == "waiting"


def test_history_cli_and_clear(tmp_path, monkeypatch, capsys):
    path = tmp_path / "plan.html"
    other = tmp_path / "other.html"
    for file in (path, other):
        file.write_text("unchanged")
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
        assert cli.main(["history", str(path)]) == 0
        url, page = open_page(client, path)
        other_url, _ = open_page(client, other)
        client.post(
            other_url + "/feedback", json={"general_message": "other"}
        ).raise_for_status()
        client.post(url + "/say", json={"message": "agent reply"}).raise_for_status()
        client.post(
            url + "/feedback", json={"general_message": "already sent"}
        ).raise_for_status()
        poll(client, url)
        client.post(
            url + "/feedback", json={"general_message": "still queued"}
        ).raise_for_status()
        assert cli.main(["history", str(path)]) == 0
        output = capsys.readouterr().out
        assert (
            "agent reply" in output
            and "still queued" in output
            and "already sent" in output
        )
        assert (
            client.post(
                url + "/history/clear", headers={"X-Spotter-Token": "bad"}
            ).status_code
            == 401
        )
        assert cli.main(["history", str(path), "--clear"]) == 0
        clear_out = capsys.readouterr().out
        assert "1 queued submission(s)" in clear_out
        assert not client.get(url + "/history").json()["entries"]
        assert path.read_text() == "unchanged"
    with server() as client:
        url, page = open_page(client, path)
        assert not page["agentMessages"] and not page["sentHistory"]
        assert poll(client, url)["status"] == "waiting"
        db_path = Path(os.environ["SPOTTER_HOME"]) / "history.db"
        with closing(sqlite3.connect(db_path)) as db:
            hidden_count = db.execute(
                "SELECT COUNT(*) FROM history WHERE path=?", (str(path),)
            ).fetchone()[0]
            assert hidden_count == 0
        _, second = open_page(client, other)
        assert second["sentHistory"][0]["general_message"] == "other"
        assert poll(client, other_url)["general_message"] == "other"
        client.post(url + "/say", json={"message": "new"}).raise_for_status()
        viewer = {"X-Spotter-Token": page["token"]}
        first = client.post(url + "/history/clear", headers=viewer).json()["through"]
        assert first > 0
        assert (
            client.post(url + "/history/clear", headers=viewer).json()["through"]
            == first
        )
        assert not client.get(url + "/history").json()["entries"]
        assert (
            client.post(
                "/api/history", json={"path": str(other), "clear": True}, headers=viewer
            ).status_code
            == 401
        )

    # No active session, no HTML on the old path. The CLI still manages the old history.
    moved = other.rename(tmp_path / "moved.html")
    with server() as client:
        capsys.readouterr()
        assert cli.main(["history", str(other)]) == 0
        assert "other" in capsys.readouterr().out.splitlines()
        assert client.get(other_url + "/history").status_code == 404
        assert cli.main(["history", str(other), "--clear"]) == 0
        assert cli.main(["history", str(other)]) == 0
        assert "(0 entries)" in capsys.readouterr().out
        assert not other.exists() and moved.read_text() == "unchanged"


def test_failed_delivery_commit_keeps_queue(tmp_path, monkeypatch):
    path = tmp_path / "test.html"
    path.write_text("hello")
    with server() as client:
        url, _ = open_page(client, path)
        client.post(
            url + "/feedback", json={"general_message": "keep"}
        ).raise_for_status()

        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("write failed")

        with monkeypatch.context() as patch:
            patch.setattr(History, "delivered", fail)
            assert client.get(url + "/poll?timeout=0.01").status_code == 503
            patch.setattr(History, "append", fail)
            response = client.post(
                url + "/feedback", json={"general_message": "unsaved"}
            )
            assert response.status_code == 503
        assert poll(client, url)["general_message"] == "keep"


def test_restore_history_beyond_old_memory_limit(tmp_path):
    path = tmp_path / "long.html"
    path.write_text("long discussion")
    with server() as client:
        url, _ = open_page(client, path)
        for i in range(51):
            client.post(url + "/say", json={"message": str(i)}).raise_for_status()
    with server() as client:
        url, page = open_page(client, path)
        assert [m["text"] for m in page["agentMessages"]] == [str(i) for i in range(51)]
        assert poll(client, url)["status"] == "waiting"


def test_private_existing_history_files():
    home = Path(os.environ["SPOTTER_HOME"])
    history = History(home)
    home.chmod(0o755)
    history.path.chmod(0o644)
    History(home)
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert stat.S_IMODE(history.path.stat().st_mode) == 0o600
    with history.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE history SET visible=0")
        db.execute(
            "INSERT INTO history(path, session_id, payload, pending, visible) "
            "VALUES ('a', 'b', '{}', 0, 1)"
        )
        journal = home / "history.db-journal"
        assert journal.stat().st_mode & 0o077 == 0


def test_corrupt_database_does_not_prevent_health_or_retry(tmp_path):
    home = Path(os.environ["SPOTTER_HOME"])
    home.mkdir()
    path = home / "history.db"
    path.write_bytes(b"not a sqlite database")
    artifact = tmp_path / "test.html"
    artifact.write_text("hello")
    with server() as client:
        assert client.get("/api/health").json()["ok"]
        assert (
            client.post("/api/sessions/open", json={"path": str(artifact)}).status_code
            == 503
        )
        assert client.get("/api/health").json()["ok"]
        assert path.read_bytes() == b"not a sqlite database"
        path.rename(home / "broken.db")
        _, page = open_page(client, artifact)
        assert not page["sentHistory"]


def test_locked_writer_does_not_stall_health_or_other_poll(tmp_path, monkeypatch):
    path = tmp_path / "first.html"
    other = tmp_path / "second.html"
    for file in (path, other):
        file.write_text("hello")
    started = threading.Event()
    append = History.append

    def writing(*args):
        started.set()
        return append(*args)

    monkeypatch.setattr(History, "append", writing)
    with server() as client, ThreadPoolExecutor(1) as pool:
        url, _ = open_page(client, path)
        other_url, _ = open_page(client, other)
        db_path = Path(os.environ["SPOTTER_HOME"]) / "history.db"
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("BEGIN IMMEDIATE")
            writer = pool.submit(client.post, url + "/say", json={"message": "locked"})
            assert started.wait(2)
            assert client.get("/api/health").json()["ok"]
            assert poll(client, other_url)["status"] == "waiting"
            assert not writer.done()
            assert writer.result(timeout=2).status_code == 503
        client.post(url + "/say", json={"message": "retry"}).raise_for_status()


def test_submit_during_poll_commit_is_not_lost(tmp_path, monkeypatch):
    path = tmp_path / "plan.html"
    path.write_text("hello")
    started, resume = threading.Event(), threading.Event()
    delivered = History.delivered

    def pause(*args):
        started.set()
        assert resume.wait(3)
        delivered(*args)

    monkeypatch.setattr(History, "delivered", pause)
    with server() as client, ThreadPoolExecutor(2) as pool:
        url, _ = open_page(client, path)
        client.post(
            url + "/feedback", json={"general_message": "first"}
        ).raise_for_status()
        first = pool.submit(poll, client, url)
        try:
            assert started.wait(2)
            second = pool.submit(
                client.post, url + "/feedback", json={"general_message": "second"}
            )
            assert client.get("/api/health").json()["ok"]
        finally:
            resume.set()
        assert first.result()["general_message"] == "first"
        second.result().raise_for_status()
        assert poll(client, url)["general_message"] == "second"
        assert poll(client, url)["status"] == "waiting"


def test_sqlite_single_queue_delivers_row_without_memory_copy(tmp_path):
    path = tmp_path / "plan.html"
    path.write_text("<p>v1</p>")
    rev = hashlib.sha256(path.read_bytes()).hexdigest()
    with server() as client:
        url, _ = open_page(client, path)
        sid = url.rsplit("/", 1)[1]
        # Write directly into SQLite (simulating an enqueue interrupted after DB commit).
        history = History(Path(os.environ["SPOTTER_HOME"]))
        history.append(
            SessionState(session_id=sid, file_path=path),
            SentBatch(
                kind="feedback",
                general_message="from sqlite only",
                annotations=[],
                revision=rev,
            ),
        )
        first = poll(client, url)
        assert first["status"] == "feedback"
        assert first["general_message"] == "from sqlite only"
        assert poll(client, url)["status"] == "waiting"


def test_disconnected_poll_recheck_preserves_queue(tmp_path, monkeypatch):
    path = tmp_path / "plan.html"
    path.write_text("<p>v1</p>")
    app = create_app("test-token", 8077)
    started = threading.Event()
    release = threading.Event()
    disconnected = threading.Event()
    real_pending = History.pending_events

    def paused_pending(self, session, *, daemon_id):
        if not disconnected.is_set():
            started.set()
            assert release.wait(2)
            disconnected.set()
        return real_pending(self, session, daemon_id=daemon_id)

    monkeypatch.setattr(History, "pending_events", paused_pending)

    class DisconnectAfterRead:
        def __init__(self):
            self.headers = {}

        async def is_disconnected(self):
            return disconnected.is_set()

        async def receive(self):
            await asyncio.sleep(0.01)
            return {"type": "http.disconnect"} if disconnected.is_set() else {"type": "http.request"}

    # Directly invoke the FastAPI poll handler via a second request check using TestClient
    # by simulating disconnect during the SQLite read before delivery commit.
    with TestClient(
        app,
        base_url="http://127.0.0.1:8077",
        headers={"X-Spotter-Token": "test-token"},
    ) as client:
        url, _ = open_page(client, path)
        sid = url.rsplit("/", 1)[1]
        client.post(
            url + "/feedback", json={"general_message": "keep me"}
        ).raise_for_status()

        poll_route = next(
            route.endpoint
            for route in app.routes
            if getattr(route, "path", None) == "/api/sessions/{session_id}/poll"
        )
        req = DisconnectAfterRead()

        async def run_first_poll():
            task = asyncio.create_task(poll_route(sid, req, timeout=1.0))
            while not started.is_set():
                await asyncio.sleep(0.005)
            release.set()
            return await task

        first = asyncio.run(run_first_poll())
        assert first["status"] == "disconnected"
        second = poll(client, url)
        assert second["status"] == "feedback"
        assert second["general_message"] == "keep me"


def test_stale_pending_feedback_blocked_when_file_changes(tmp_path):
    path = tmp_path / "plan.html"
    path.write_text("<p>V1</p>")
    with server() as client:
        url, _ = open_page(client, path)
        client.post(
            url + "/feedback", json={"general_message": "old question"}
        ).raise_for_status()
    # Replace the file on disk without calling --clear.
    path.write_text("<p>V2</p>")
    with server() as client:
        url, page = open_page(client, path)
        assert poll(client, url)["status"] == "waiting"
        assert page["sentHistory"][0]["general_message"] == "old question"
        assert page["sentHistory"][0]["stale"] is True
        assert page["pendingIds"] == []
        client.post(
            url + "/feedback", json={"general_message": "old question"}
        ).raise_for_status()
        resent = poll(client, url)
        assert resent["status"] == "feedback"
        assert resent["general_message"] == "old question"


def test_private_home_rejects_symlink_file_and_foreign_owner(tmp_path, monkeypatch):
    target = tmp_path / "shared_target"
    target.mkdir(mode=0o755)
    target.chmod(0o755)
    link_home = tmp_path / "spotter_link"
    link_home.symlink_to(target)
    monkeypatch.setenv("SPOTTER_HOME", str(link_home))

    with pytest.raises(OSError, match="symlink"):
        ensure_private_home(link_home)
    with pytest.raises(OSError, match="symlink"):
        History(link_home)
    with pytest.raises(OSError, match="symlink"):
        cli._ensure_daemon()
    with pytest.raises(OSError, match="symlink"):
        cli._cmd_stop(None)
    with pytest.raises(OSError, match="symlink"):
        skill.manage(link_home, "install")
    assert stat.S_IMODE(target.stat().st_mode) == 0o755

    # Non-directory path is rejected.
    file_home = tmp_path / "not_a_dir"
    file_home.write_text("oops")
    with pytest.raises(OSError, match="directory"):
        ensure_private_home(file_home)

    # Foreign owner is rejected.
    real_home = tmp_path / "foreign_home"
    real_home.mkdir(mode=0o755)
    real_home.chmod(0o755)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(OSError, match="owned by the current user"):
        ensure_private_home(real_home)
    assert stat.S_IMODE(real_home.stat().st_mode) == 0o755


def test_approval_race_during_poll_read_expires_instead_of_approving(
    tmp_path, monkeypatch
):
    path = tmp_path / "plan.html"
    path.write_text("<p>V1</p>")
    real_pending = History.pending_events
    flipped = False

    def race_pending(self, session, *, daemon_id):
        nonlocal flipped
        events = real_pending(self, session, daemon_id=daemon_id)
        if not flipped and events:
            flipped = True
            path.write_text("<p>V2</p>")
        return events

    monkeypatch.setattr(History, "pending_events", race_pending)
    with server() as client:
        url, _ = open_page(client, path)
        client.post(
            url + "/approve", json={"message": "ok v1", "choices": [{"label": "A"}]}
        ).raise_for_status()
        assert poll(client, url)["status"] == "waiting"
        entries = client.get(url + "/history").raise_for_status().json()["entries"]
        assert entries[0]["general_message"] == "ok v1"
        assert entries[0]["stale"] is True


def test_scoped_history_clear_preserves_newer_messages(tmp_path):
    path = tmp_path / "plan.html"
    path.write_text("<p>V1</p>")
    with server() as client:
        url, page = open_page(client, path)
        first_batch = (
            client.post(url + "/feedback", json={"general_message": "first"})
            .raise_for_status()
            .json()["batch"]
        )
        second_batch = (
            client.post(url + "/feedback", json={"general_message": "second"})
            .raise_for_status()
            .json()["batch"]
        )
        viewer = {"X-Spotter-Token": page["token"]}
        cleared = (
            client.post(
                url + "/history/clear",
                json={"through": first_batch["id"]},
                headers=viewer,
            )
            .raise_for_status()
            .json()
        )
        assert cleared == {"through": first_batch["id"], "cleared_pending": 1}
        entries = client.get(url + "/history").raise_for_status().json()["entries"]
        assert [e["id"] for e in entries] == [second_batch["id"]]
        polled = poll(client, url)
        assert polled["status"] == "feedback"
        assert polled["general_message"] == "second"


def test_deleted_file_does_not_deliver_revision_bound_feedback(tmp_path):
    path = tmp_path / "plan.html"
    path.write_text("<p>V1</p>")
    with server() as client:
        url, _ = open_page(client, path)
        client.post(
            url + "/feedback", json={"general_message": "for deleted"}
        ).raise_for_status()
        path.unlink()
        assert poll(client, url)["status"] == "waiting"
