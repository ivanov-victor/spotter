"""Exercise real SQLite commits across independent daemon lifetimes."""

import json
import os
import sqlite3
from contextlib import contextmanager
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
        assert client.post(url + "/history/clear", headers=viewer).json()["through"] > 0
        assert not client.get(url + "/history").json()["entries"]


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
            response = client.post(url + "/feedback", json={"general_message": "unsaved"})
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
