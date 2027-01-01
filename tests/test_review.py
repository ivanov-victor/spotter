"""Review flow regression tests, without a listening socket."""

import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from spotter.cli import _format_poll_output
from spotter.daemon import create_app, get_spotter_home
from spotter.history import History


@pytest.fixture
def review(tmp_path):
    artifact = tmp_path / "plan.html"
    artifact.write_bytes(b"<p>V1</p>\r\n")
    with TestClient(
        create_app("test", 8077),
        base_url="http://127.0.0.1:8077",
        headers={"X-Spotter-Token": "test"},
    ) as client:
        opened = client.post("/api/sessions/open", json={"path": str(artifact)}).json()
        client.get(opened["url"]).raise_for_status()
        yield client, artifact, "/api/sessions/" + opened["session_id"]


def poll(client, url):
    return client.get(url + "/poll?timeout=0.01").raise_for_status().json()


@pytest.mark.parametrize("endpoint", ["feedback", "approve"])
def test_sent_history_survives_poll_and_page_reload(review, endpoint):
    client, _, url = review
    notes = [
        {"kind": "text", "selector": "p", "quote": "V1", "comment": "Why?"},
        {"kind": "element", "selector": "p", "heading": "Plan", "comment": "<table>"},
    ]
    field = "general_message" if endpoint == "feedback" else "message"
    response = client.post(url + "/" + endpoint, json={field: "Ready?", "annotations": notes})
    batch = response.raise_for_status().json()["batch"]
    assert batch["general_message"] == "Ready?"
    assert batch["annotations"] == poll(client, url)["annotations"]
    page = client.get("/view/" + url.split("/")[-1]).raise_for_status().text
    bootstrap, _ = json.JSONDecoder().raw_decode(page.split("window.__SPOTTER_BOOTSTRAP__ = ", 1)[1])
    assert bootstrap["sentHistory"] == [batch]
    assert poll(client, url)["status"] == "waiting"


def test_later_feedback_revokes_approval(review):
    client, artifact, url = review
    client.post(
        url + "/approve", json={"message": "OK", "choices": [{"label": "A"}]}
    ).raise_for_status()
    note = {"kind": "text", "comment": "Use 18"}
    client.post(
        url + "/feedback", json={"general_message": "Wait", "annotations": [note]}
    ).raise_for_status()
    data = poll(client, url)
    assert data["status"] == "feedback"
    assert data["approval_invalidated"] == "later_feedback"
    assert "revoked" in _format_poll_output(data, artifact)
    assert data["general_message"] == "OK\n\nWait"
    assert data["annotations"][0]["comment"] == "Use 18"
    assert "choices" not in data
    assert poll(client, url)["status"] == "waiting"


def test_new_approval_after_feedback_starts_clean(review):
    client, _, url = review
    client.post(url + "/approve", json={"choices": [{"label": "A"}]}).raise_for_status()
    client.post(url + "/feedback", json={"general_message": "Wait"}).raise_for_status()
    client.post(url + "/approve", json={"choices": [{"label": "B"}]}).raise_for_status()
    data = poll(client, url)
    assert data["status"] == "approved"
    assert [c["label"] for c in data["choices"]] == ["B"]


def test_stale_page_cannot_approve(review):
    client, artifact, url = review
    raw = client.get("/raw/" + url.split("/")[-1] + "/").raise_for_status().text
    revision = hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert f'revision: "{revision}"' in raw
    artifact.write_bytes(b"<p>V2</p>\r\n")
    assert client.post(url + "/approve", json={"revision": revision}).status_code == 409
    assert poll(client, url)["status"] == "waiting"
    current = hashlib.sha256(artifact.read_bytes()).hexdigest()
    client.post(url + "/approve", json={"revision": current}).raise_for_status()
    assert poll(client, url)["revision"] == current


@pytest.mark.parametrize("reopen", [True, False])
def test_change_before_poll_marks_submission_stale(review, reopen):
    client, artifact, url = review
    client.post(
        url + "/approve", json={"message": "V1", "choices": [{"label": "A"}]}
    ).raise_for_status()
    artifact.write_bytes(b"<p>V2</p>\r\n")
    if reopen:
        client.post(
            "/api/sessions/open", json={"path": str(artifact)}
        ).raise_for_status()
    data = poll(client, url)
    assert data["status"] == "waiting"
    entries = client.get(url + "/history").raise_for_status().json()["entries"]
    assert entries[0]["general_message"] == "V1"
    assert entries[0]["stale"] is True


def test_identical_group_names_across_forms(review):
    client, _, url = review

    def choice(form, label):
        return {"kind": "radio", "form_id": form, "group": "color", "label": label}

    client.post(
        url + "/approve",
        json={"choices": [choice("id:header", "blue"), choice("id:footer", "red")]},
    ).raise_for_status()
    client.post(
        url + "/approve", json={"choices": [choice("id:footer", "green")]}
    ).raise_for_status()
    data = poll(client, url)
    assert [(c["form_id"], c["label"]) for c in data["choices"]] == [
        ("id:header", "blue"),
        ("id:footer", "green"),
    ]


def test_stale_page_cannot_submit_feedback(review):
    client, artifact, url = review
    old_revision = hashlib.sha256(artifact.read_bytes()).hexdigest()
    artifact.write_bytes(b"<p>V2</p>\r\n")
    assert (
        client.post(
            url + "/feedback",
            json={"general_message": "for v1", "revision": old_revision},
        ).status_code
        == 409
    )
    assert poll(client, url)["status"] == "waiting"

    current = hashlib.sha256(artifact.read_bytes()).hexdigest()
    client.post(
        url + "/feedback",
        json={"general_message": "for v2", "revision": current},
    ).raise_for_status()
    assert poll(client, url)["general_message"] == "for v2"

    # Unreadable/deleted file refuses feedback instead of saving revision=None.
    artifact.unlink()
    assert (
        client.post(url + "/feedback", json={"general_message": "after unlink"}).status_code
        == 409
    )
    assert poll(client, url)["status"] == "waiting"


def test_approval_ignores_unversioned_feedback_choices_from_prior_revision(review):
    client, artifact, url = review
    sid = url.split("/")[-1]
    client.post(
        url + "/feedback", json={"choices": [{"label": "A"}]}
    ).raise_for_status()

    # Simulate an unversioned/revisionless pending feedback row from an older state
    # that expire_stale() cannot drop because revision is None.
    history = History(get_spotter_home())
    with history.connect() as db:
        row = db.execute(
            "SELECT id, payload FROM history WHERE session_id = ? ORDER BY id DESC LIMIT 1",
            (sid,),
        ).fetchone()
        assert row is not None
        row_id, raw_payload = row
        payload = json.loads(raw_payload)
        payload["revision"] = None
        db.execute(
            "UPDATE history SET payload = ? WHERE id = ?",
            (json.dumps(payload), row_id),
        )

    artifact.write_bytes(b"<p>V2</p>\r\n")
    client.post(
        url + "/approve", json={"choices": [{"label": "B"}]}
    ).raise_for_status()
    data = poll(client, url)
    assert data["status"] == "approved"
    assert [c["label"] for c in data["choices"]] == ["B"]
