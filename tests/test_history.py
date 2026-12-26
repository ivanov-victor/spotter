"""Exercise real SQLite commits across independent daemon lifetimes."""

import json
import os
import sqlite3
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from spotter import cli
from spotter.daemon import create_app
from spotter.history import History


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
    path.write_text("<p>Changed</p>")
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
        assert not client.get(url + "/history").json()["entries"]
        assert path.read_text() == "unchanged"
    with server() as client:
        url, page = open_page(client, path)
        assert not page["agentMessages"] and not page["sentHistory"]
        assert poll(client, url)["general_message"] == "still queued"
        assert poll(client, url)["status"] == "waiting"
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

        def fail(*args):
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
        db.execute("INSERT INTO history VALUES (NULL, 'a', 'b', '{}', 0, 1)")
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
