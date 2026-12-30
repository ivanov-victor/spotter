"""Tests for batch/item IDs, per-item replies, CLI `spotter reply`, and history clearing (stage 02)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from spotter import cli
from spotter.daemon import create_app


@contextmanager
def session_client(tmp_path: Path):
    artifact = tmp_path / "plan.html"
    artifact.write_text("<h1 id='h'>Plan V1</h1>", encoding="utf-8")
    with TestClient(
        create_app("test-token", 8077),
        base_url="http://127.0.0.1:8077",
        headers={"X-Spotter-Token": "test-token"},
    ) as client:
        opened = client.post("/api/sessions/open", json={"path": str(artifact)}).raise_for_status().json()
        client.get(opened["url"]).raise_for_status()
        yield client, artifact, opened["session_id"], f"/api/sessions/{opened['session_id']}"


def _bootstrap(client: TestClient, sid: str) -> dict:
    html = client.get(f"/view/{sid}").raise_for_status().text
    data, _ = json.JSONDecoder().raw_decode(html.split("window.__SPOTTER_BOOTSTRAP__ = ", 1)[1])
    return data


def test_two_batches_before_one_poll_and_out_of_order_replies(tmp_path: Path) -> None:
    with session_client(tmp_path) as (client, artifact, sid, url):
        b1 = client.post(
            f"{url}/feedback",
            json={
                "general_message": "First general",
                "annotations": [
                    {
                        "kind": "text",
                        "quote": "Plan V1",
                        "target_id": "h",
                        "comment": "Why V1?",
                    }
                ],
            },
        ).raise_for_status().json()["batch"]
        b2 = client.post(
            f"{url}/feedback",
            json={
                "general_message": "",
                "annotations": [{"kind": "element", "selector": "#h", "comment": "Make bigger"}],
            },
        ).raise_for_status().json()["batch"]

        assert b1["batch_id"] == "B1"
        assert [i["item_id"] for i in b1["items"]] == ["B1.1", "B1.2"]
        assert b2["batch_id"] == "B2"
        assert [i["item_id"] for i in b2["items"]] == ["B2.1"]

        # Poll returns both legacy fields and structured batch/item IDs.
        polled = client.get(f"{url}/poll?timeout=0.01").raise_for_status().json()
        assert polled["status"] == "feedback"
        assert polled["general_message"] == "First general"
        assert [a["comment"] for a in polled["annotations"]] == ["Why V1?", "Make bigger"]
        assert [a["item_id"] for a in polled["annotations"]] == ["B1.2", "B2.1"]
        assert polled["annotations"][0]["target_id"] == "h"
        assert polled["items"][1]["target_id"] == "h"
        assert [b["batch_id"] for b in polled["batches"]] == ["B1", "B2"]
        assert [i["item_id"] for i in polled["items"]] == ["B1.1", "B1.2", "B2.1"]

        formatted = cli._format_poll_output(polled, artifact)
        assert "batches: B1, B2" in formatted
        assert "General message:\n[B1.1] First general" in formatted
        assert "1. [B1.2] [text]" in formatted
        assert "Block ID: h" in formatted
        assert "2. [B2.1] [element]" in formatted

        # Reply out of order: B2.1 answered, B1.1 needs clarification -> answered; skip B1.2.
        r1 = client.post(
            f"{url}/reply",
            json={"item_id": "#b2.1", "message": "Increased to 32px"},
        ).raise_for_status().json()["reply"]
        assert r1["item_id"] == "B2.1"
        assert r1["status"] == "answered"
        assert r1["duplicate"] is False

        r2 = client.post(
            f"{url}/reply",
            json={"item_id": "B1.1", "message": "Which milestone?", "status": "needs_clarification"},
        ).raise_for_status().json()["reply"]
        assert r2["status"] == "needs_clarification"

        r3 = client.post(
            f"{url}/reply",
            json={"item_id": "B1.1", "message": "Got it, Q2"},
        ).raise_for_status().json()["reply"]
        assert r3["status"] == "answered"

        # Status message and file save must NOT close B1.2.
        client.post(f"{url}/say", json={"message": "Working on updates"}).raise_for_status()
        artifact.write_text("<h1 id='h'>Plan V2</h1>", encoding="utf-8")

        hist = client.get(f"{url}/history").raise_for_status().json()
        assert "B2.1" in hist["replies"]
        assert [r["status"] for r in hist["replies"]["B1.1"]] == ["needs_clarification", "answered"]
        assert "B1.2" not in hist["replies"]

        boot = _bootstrap(client, sid)
        assert boot["itemReplies"] == hist["replies"]


def test_reply_validation_dedupe_stale_and_clear_counter(tmp_path: Path) -> None:
    with session_client(tmp_path) as (client, artifact, _sid, url):
        client.post(f"{url}/feedback", json={"general_message": "First"}).raise_for_status()
        client.get(f"{url}/poll?timeout=0.01").raise_for_status()

        # Unknown item ID -> 404; blank message -> 400.
        assert client.post(f"{url}/reply", json={"item_id": "B9.9", "message": "Nope"}).status_code == 404
        assert client.post(f"{url}/reply", json={"item_id": "B1.1", "message": "   "}).status_code == 400

        # Identical consecutive reply is deduplicated.
        first = client.post(f"{url}/reply", json={"item_id": "B1.1", "message": "Done"}).raise_for_status().json()["reply"]
        dup = client.post(f"{url}/reply", json={"item_id": "B1.1", "message": "Done"}).raise_for_status().json()["reply"]
        assert first["duplicate"] is False
        assert dup["duplicate"] is True
        assert dup["id"] == first["id"]
        assert len(client.get(f"{url}/history").raise_for_status().json()["replies"]["B1.1"]) == 1

        # Stale batch item rejects replies with 409.
        client.post(f"{url}/feedback", json={"general_message": "Second"}).raise_for_status()
        artifact.write_text("<h1 id='h'>Plan V2</h1>", encoding="utf-8")
        client.get(f"{url}/poll?timeout=0.01").raise_for_status()
        assert client.post(f"{url}/reply", json={"item_id": "B2.1", "message": "Late"}).status_code == 409

        # Clearing history deletes item_replies and history_items while preserving batch counter (next is B3).
        client.post("/api/history", json={"path": str(artifact), "clear": True}).raise_for_status()
        hist = client.get(f"{url}/history").raise_for_status().json()
        assert hist["entries"] == []
        assert hist["replies"] == {}
        assert client.post(f"{url}/reply", json={"item_id": "B1.1", "message": "Gone"}).status_code == 404

        b3 = client.post(f"{url}/feedback", json={"general_message": "Third"}).raise_for_status().json()["batch"]
        assert b3["batch_id"] == "B3"
        assert b3["items"][0]["item_id"] == "B3.1"


def test_feedback_committed_choices_assign_item_ids_and_support_replies(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    with session_client(tmp_path) as (client, artifact, _sid, url):
        resp = client.post(
            f"{url}/feedback",
            json={
                "general_message": "",
                "annotations": [],
                "choices": [
                    {
                        "kind": "checkbox",
                        "group": "step1",
                        "question": "Step 1",
                        "label": "R-03 Rollback",
                        "value": "r03",
                        "target_id": "h",
                    },
                    {
                        "kind": "radio",
                        "group": "mode",
                        "question": "Mode",
                        "label": "Strict",
                        "value": "strict",
                    },
                ],
            },
        ).raise_for_status()
        batch = resp.json()["batch"]
        assert batch["batch_id"] == "B1"
        assert [i["item_id"] for i in batch["items"]] == ["B1.1", "B1.2"]
        assert [i["kind"] for i in batch["items"]] == ["choice", "choice"]
        assert [c["item_id"] for c in batch["choices"]] == ["B1.1", "B1.2"]

        polled = client.get(f"{url}/poll?timeout=0.01").raise_for_status().json()
        assert polled["status"] == "feedback"
        assert [c["label"] for c in polled["choices"]] == ["R-03 Rollback", "Strict"]
        formatted = cli._format_poll_output(polled, artifact)
        assert "[B1.1]" in formatted
        assert "R-03 Rollback" in formatted
        assert "[B1.2]" in formatted

        reply = client.post(
            f"{url}/reply",
            json={"item_id": "B1.1", "message": "Applied R-03", "changed_targets": ["h"]},
        ).raise_for_status().json()["reply"]
        assert reply["status"] == "answered"
        assert reply["item_id"] == "B1.1"

        def request(method, req_url, *, token, payload=None, timeout=None):
            r = client.request(
                method, req_url, headers={"X-Spotter-Token": token}, json=payload
            )
            return r.status_code, r.json()

        monkeypatch.setattr(
            cli,
            "_ensure_daemon",
            lambda: {"host": "127.0.0.1", "port": 8077, "token": "test-token"},
        )
        monkeypatch.setattr(cli, "_http_json", request)
        assert cli.main(["history", str(artifact)]) == 0
        history_out = capsys.readouterr().out
        assert history_out.count("R-03 Rollback") == 1
        assert "Applied R-03" in history_out
        assert "Selected choices" not in history_out

        # Ensure approving after committed feedback works normally.
        client.post(f"{url}/approve", json={"choices": [{"label": "Done"}]}).raise_for_status()
        approved = client.get(f"{url}/poll?timeout=0.01").raise_for_status().json()
        assert approved["status"] == "approved"
        assert [c["label"] for c in approved["choices"]] == ["Done"]


def test_cli_reply_and_history_formatting(tmp_path: Path, monkeypatch, capsys) -> None:
    artifact = tmp_path / "doc.html"
    artifact.write_text("<p>Hello</p>", encoding="utf-8")
    calls: list[dict] = []

    def fake_http(method, url, *, token=None, payload=None, timeout=5.0):
        calls.append({"method": method, "url": url, "payload": payload})
        if url.endswith("/api/sessions/open"):
            return 200, {"session_id": "sid"}
        if url.endswith("/api/history"):
            return 200, {
                "entries": [
                    {
                        "id": 1,
                        "ts": 100.0,
                        "kind": "feedback",
                        "batch_id": "B1",
                        "general_message": "Check this",
                        "items": [
                            {"item_id": "B1.1", "batch_id": "B1", "kind": "general", "comment": "Check this"},
                            {
                                "item_id": "B1.2",
                                "batch_id": "B1",
                                "kind": "text",
                                "quote": "Hello",
                                "target_id": "intro-p",
                                "selector": "#intro > p",
                                "html_snippet": "<p>Hello</p>",
                                "comment": "Why?",
                            },
                        ],
                    }
                ],
                "pending_ids": [],
                "replies": {
                    "B1.1": [{"status": "answered", "message": "Checked!"}],
                },
            }
        # First reply hits Session not found -> triggers restore=True recovery, then succeeds.
        reply_hits = [c for c in calls if c["url"].endswith("/reply")]
        if len(reply_hits) == 1:
            return 404, {"detail": "Session not found"}
        if payload and payload.get("item_id") == "B9.9":
            return 404, {"detail": "Unknown item ID: B9.9"}
        return 200, {
            "ok": True,
            "reply": {"item_id": payload["item_id"], "status": payload["status"], "duplicate": False},
        }

    monkeypatch.setattr(cli, "_ensure_daemon", lambda: {"host": "127.0.0.1", "port": 8077, "token": "tok"})
    monkeypatch.setattr(cli, "_http_json", fake_http)

    # Conflicting flags rejected.
    assert cli.main(["reply", str(artifact), "--to", "B1.1", "--clarify", "--status", "answered", "hi"]) == 1
    capsys.readouterr()

    # Recovery via restore=True + clarify reply.
    assert cli.main(["reply", str(artifact), "--to", "B1.1", "--clarify", "Need detail"]) == 0
    out = capsys.readouterr().out
    assert "status: replied" in out
    assert "item_id: B1.1" in out
    assert "item_status: needs_clarification" in out
    assert any(c["url"].endswith("/api/sessions/open") and c["payload"].get("restore") is True for c in calls)

    # Unknown item ID returns 1 without trying to restore again.
    assert cli.main(["reply", str(artifact), "--to", "B9.9", "hi"]) == 1
    assert "Unknown item ID" in capsys.readouterr().err

    # History prints batch ID, item IDs, statuses, and replies.
    assert cli.main(["history", str(artifact)]) == 0
    hist_out = capsys.readouterr().out
    assert "[B1]" in hist_out
    assert "[B1.1] [answered] [general]" in hist_out
    assert "-> [answered] Checked!" in hist_out
    assert "[B1.2] [received] [text]" in hist_out
    assert "Block ID: intro-p" in hist_out
    assert "Selector: #intro > p" in hist_out
    assert "HTML: <p>Hello</p>" in hist_out


def test_reply_changed_targets_normalization_dedupe_cli_and_migration(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import sqlite3
    from contextlib import closing

    from spotter.history import History

    # Verify migration adds changed_targets to an older item_replies table.
    legacy_home = tmp_path / "legacy_home"
    legacy_home.mkdir()
    legacy_home.chmod(0o700)
    db_path = legacy_home / "history.db"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            """
            CREATE TABLE item_replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL,
                session_id TEXT NOT NULL,
                history_id INTEGER NOT NULL,
                batch_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                status TEXT NOT NULL,
                message TEXT NOT NULL,
                ts REAL NOT NULL
            )
            """
        )
    History(legacy_home)
    with closing(sqlite3.connect(db_path)) as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(item_replies)")}
    assert "changed_targets" in cols

    with session_client(tmp_path) as (client, artifact, sid, url):
        client.post(f"{url}/feedback", json={"general_message": "Add table"}).raise_for_status()
        client.get(f"{url}/poll?timeout=0.01").raise_for_status()

        # Control chars rejected with 400.
        assert (
            client.post(
                f"{url}/reply",
                json={"item_id": "B1.1", "message": "ok", "changed_targets": ["bad\x00id"]},
            ).status_code
            == 400
        )

        # Reply without changed_targets, then same text WITH changed_targets -> NOT dropped as duplicate.
        r1 = client.post(
            f"{url}/reply",
            json={"item_id": "B1.1", "message": "Added table"},
        ).raise_for_status().json()["reply"]
        assert r1["changed_targets"] == []
        r2 = client.post(
            f"{url}/reply",
            json={
                "item_id": "B1.1",
                "message": "Added table",
                "changed_targets": ["#budget-table", "budget-table", "data-spotter-id:chart-1", "   "],
            },
        ).raise_for_status().json()["reply"]
        assert r2["duplicate"] is False
        assert r2["changed_targets"] == ["budget-table", "data-spotter-id:chart-1"]

        # Exact repeat with same normalized changed_targets IS deduplicated.
        r3 = client.post(
            f"{url}/reply",
            json={
                "item_id": "B1.1",
                "message": "Added table",
                "changed_targets": ["budget-table", "data-spotter-id:chart-1"],
            },
        ).raise_for_status().json()["reply"]
        assert r3["duplicate"] is True
        assert r3["id"] == r2["id"]

        hist = client.get(f"{url}/history").raise_for_status().json()
        assert len(hist["replies"]["B1.1"]) == 2
        assert _bootstrap(client, sid)["itemReplies"]["B1.1"][1]["changed_targets"] == [
            "budget-table",
            "data-spotter-id:chart-1",
        ]

        # CLI `spotter reply --changed` and `spotter history` formatting.
        def request(method, req_url, *, token, payload=None, timeout=None):
            resp = client.request(
                method, req_url, headers={"X-Spotter-Token": token}, json=payload
            )
            return resp.status_code, resp.json()

        monkeypatch.setattr(
            cli,
            "_ensure_daemon",
            lambda: {"host": "127.0.0.1", "port": 8077, "token": "test-token"},
        )
        monkeypatch.setattr(cli, "_http_json", request)

        assert (
            cli.main(
                [
                    "reply",
                    str(artifact),
                    "--to",
                    "B1.1",
                    "Updated",
                    "--changed",
                    "#sec-a",
                    "--changed",
                    "data-spotter-id:sec-b",
                ]
            )
            == 0
        )
        assert "changed: #sec-a, data-spotter-id:sec-b" in capsys.readouterr().out

        assert cli.main(["history", str(artifact)]) == 0
        hist_out = capsys.readouterr().out
        assert "(changed: #sec-a, data-spotter-id:sec-b)" in hist_out
