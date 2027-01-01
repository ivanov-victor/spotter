"""End-to-end browser UI tests for Spotter's review shell and overlay."""

from __future__ import annotations

import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import uvicorn
from playwright.sync_api import Page, expect

from spotter.daemon import create_app

pytestmark = pytest.mark.ui

_API_TOKEN = "ui-token"


@dataclass
class SpotterServer:
    """Handle for interacting with a live in-process Spotter daemon."""

    base_url: str
    tmp_path: Path
    _paths: dict[str, Path]

    def _headers(self) -> dict[str, str]:
        return {"X-Spotter-Token": _API_TOKEN}

    def open_artifact(
        self, html: str, name: str = "plan.html"
    ) -> tuple[Path, str, str]:
        artifact = self.tmp_path / name
        artifact.write_text(html, encoding="utf-8")
        resp = httpx.post(
            f"{self.base_url}/api/sessions/open",
            headers=self._headers(),
            json={"path": str(artifact)},
            timeout=5.0,
        )
        resp.raise_for_status()
        data = resp.json()
        sid = data["session_id"]
        self._paths[sid] = artifact
        return artifact, sid, data["url"]

    def poll(self, session_id: str, timeout: float = 0.05) -> dict:
        resp = httpx.get(
            f"{self.base_url}/api/sessions/{session_id}/poll",
            params={"timeout": str(timeout)},
            headers=self._headers(),
            timeout=timeout + 5.0,
        )
        resp.raise_for_status()
        return resp.json()

    def say(self, session_id: str, message: str) -> None:
        resp = httpx.post(
            f"{self.base_url}/api/sessions/{session_id}/say",
            headers=self._headers(),
            json={"message": message},
            timeout=5.0,
        )
        resp.raise_for_status()

    def reply(
        self,
        session_id: str,
        item_id: str,
        message: str,
        *,
        status: str = "answered",
        changed_targets: list[str] | None = None,
    ) -> dict:
        payload: dict = {"item_id": item_id, "message": message, "status": status}
        if changed_targets:
            payload["changed_targets"] = changed_targets
        resp = httpx.post(
            f"{self.base_url}/api/sessions/{session_id}/reply",
            headers=self._headers(),
            json=payload,
            timeout=5.0,
        )
        resp.raise_for_status()
        return resp.json()["reply"]

    def clear_history_api(self, session_id: str) -> dict:
        resp = httpx.post(
            f"{self.base_url}/api/history",
            headers=self._headers(),
            json={"path": str(self._paths[session_id]), "clear": True},
            timeout=5.0,
        )
        resp.raise_for_status()
        return resp.json()


@pytest.fixture
def start_spotter(tmp_path: Path) -> Iterator[Callable[..., SpotterServer]]:
    """Start one or more disposable in-process uvicorn Spotter servers."""
    active: list[tuple[uvicorn.Server, threading.Thread, socket.socket]] = []

    def _start(*, watch_interval: float = 0.1) -> SpotterServer:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        sock.setblocking(False)
        port = int(sock.getsockname()[1])

        app = create_app(
            token=_API_TOKEN,
            port=port,
            watch_interval=watch_interval,
            idle_timeout=0,
        )
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            access_log=False,
            log_level="warning",
            timeout_graceful_shutdown=1.0,
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(
            target=server.run,
            kwargs={"sockets": [sock]},
            daemon=True,
        )
        thread.start()

        base_url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                resp = httpx.get(f"{base_url}/api/health", timeout=0.5)
                if resp.status_code == 200 and resp.json().get("ok") is True:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        else:
            server.should_exit = True
            thread.join(timeout=2.0)
            sock.close()
            raise RuntimeError("Timed out starting live Spotter server")

        active.append((server, thread, sock))
        return SpotterServer(base_url=base_url, tmp_path=tmp_path, _paths={})

    yield _start

    for server, thread, sock in reversed(active):
        server.should_exit = True
        thread.join(timeout=3.0)
        sock.close()


@contextmanager
def _dialog_controller(page: Page) -> Iterator[dict]:
    state: dict = {"accept": False, "messages": []}

    def _on_dialog(dialog) -> None:
        state["messages"].append(dialog.message)
        if state["accept"]:
            dialog.accept()
        else:
            dialog.dismiss()

    page.on("dialog", _on_dialog)
    try:
        yield state
    finally:
        page.remove_listener("dialog", _on_dialog)


def _open_review(page: Page, launch_url: str) -> None:
    page.goto(launch_url)
    expect(page.locator("#approveBtn")).to_be_enabled()


def _add_inspect_note(page: Page, selector: str, comment: str) -> None:
    inspect_btn = page.locator("#inspectBtn")
    if "active" not in (inspect_btn.get_attribute("class") or "").split():
        inspect_btn.click()
    page.frame_locator("#artifact").locator(selector).click()
    # inject.js focuses its shadow-DOM textarea via setTimeout(..., 0).
    page.wait_for_timeout(60)
    page.keyboard.type(comment)
    page.keyboard.press("Control+Enter")
    if "active" in (inspect_btn.get_attribute("class") or "").split():
        inspect_btn.click()


def test_draft_editing_language_switch_and_feedback_snapshot(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter()
    _, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <h2 id="storage">Storage</h2>
        <p id="days">Keep for seven days.</p>
        <h2 id="backup">Backup</h2>
        <p id="flow">Diagram</p>
        </body></html>"""
    )
    _open_review(page, url)

    _add_inspect_note(page, "#days", "8")
    _add_inspect_note(page, "#flow", "keep")
    expect(page.locator("#draftsCount")).to_have_text("2")

    # Edit first draft, switch language, verify edit survives.
    page.locator(".card-comment").nth(0).dblclick()
    first_editor = page.locator(".card-edit-area").nth(0)
    first_editor.fill("18")
    page.locator("#langBtn").click()
    expect(first_editor).to_have_value("18")

    # Open second editor and cancel with Escape; first edit stays intact.
    page.locator(".card-comment").nth(0).dblclick()
    second_editor = page.locator(".card-edit-area").nth(1)
    second_editor.press("Escape")
    expect(page.locator(".card-comment")).to_have_text(["keep"])
    expect(page.locator(".card-edit-area")).to_have_value("18")

    # Submit commits active edit alongside general message.
    page.locator("#generalInput").fill("Ready?")
    page.locator("#sendBtn").click()

    expect(page.locator("#draftsCount")).to_have_text("0")
    expect(page.locator("#generalInput")).to_have_value("")
    expect(page.locator("#activityBody")).to_be_visible()
    expect(page.locator("#activityBody")).to_contain_text("Ready?")
    expect(page.locator("#activityBody")).to_contain_text("18")
    expect(page.locator("#activityBody")).to_contain_text("keep")

    # Toggle EN/RU and check history labels change without altering user content.
    page.locator("#langBtn").click()
    expect(page.locator("#activityBody")).to_contain_text("Inspect")
    expect(page.locator("#activityBody")).to_contain_text("keep")
    page.locator("#langBtn").click()
    expect(page.locator("#activityBody")).to_contain_text("Инспектор")
    expect(page.locator("#activityBody")).to_contain_text("keep")

    polled = spotter.poll(sid)
    assert polled["status"] == "feedback"
    assert polled["general_message"] == "Ready?"
    assert [a["comment"] for a in polled["annotations"]] == ["18", "keep"]

    # Reload page: sent history persists from SQLite.
    page.reload()
    expect(page.locator("#approveBtn")).to_be_enabled()
    expect(page.locator("#activityCount")).to_have_text("1")
    expect(page.locator("#activityBody")).to_contain_text("Ready?")


def test_choices_across_forms_and_stale_approval_conflict(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=30.0)
    html_template = """<!doctype html><html><body>
        <h1>{title}</h1>
        <form id="top">
          <label><input type="radio" name="color" value="red" data-spotter-choice data-spotter-question="Top color" data-spotter-label="Red"> Red</label>
          <label><input type="radio" name="color" value="green" data-spotter-choice data-spotter-question="Top color" data-spotter-label="Green"> Green</label>
        </form>
        <form id="bottom">
          <label><input type="radio" name="color" value="blue" data-spotter-choice data-spotter-question="Bottom color" data-spotter-label="Blue"> Blue</label>
          <label><input type="radio" name="color" value="yellow" data-spotter-choice data-spotter-question="Bottom color" data-spotter-label="Yellow"> Yellow</label>
        </form>
        </body></html>"""
    artifact, sid, url = spotter.open_artifact(html_template.format(title="Pick V1"))
    _open_review(page, url)

    frame = page.frame_locator("#artifact")
    frame.locator("#top input[value='red']").check()
    frame.locator("#bottom input[value='blue']").check()
    expect(page.locator("#choicesCount")).to_have_text("2")

    page.locator("#generalInput").fill("Final note")

    # Overwrite on disk without waiting for file watcher -> Approve gets HTTP 409.
    artifact.write_text(html_template.format(title="Pick V2"), encoding="utf-8")
    page.locator("#approveBtn").click()

    expect(page.locator("#toast")).to_contain_text("File changed")
    expect(page.locator("#generalInput")).to_have_value("Final note")
    # Iframe reloads V2 and restores both selections.
    expect(frame.locator("h1")).to_have_text("Pick V2")
    expect(page.locator("#choicesCount")).to_have_text("2")
    expect(page.locator("#approveBtn")).to_be_enabled()

    page.locator("#approveBtn").click()
    expect(page.locator("#toast")).to_contain_text("approved")

    polled = spotter.poll(sid)
    assert polled["status"] == "approved"
    assert polled["general_message"] == "Final note"
    assert {(c["form_id"], c["label"]) for c in polled["choices"]} == {
        ("id:top", "Red"),
        ("id:bottom", "Blue"),
    }


def test_history_source_jump_and_nested_details_expand(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    artifact, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <details id="outer"><summary>Outer</summary>
          <details id="inner"><summary>Inner</summary>
            <p>Keep for seven days.</p>
          </details>
        </details>
        </body></html>"""
    )
    _open_review(page, url)

    frame = page.frame_locator("#artifact")
    frame.locator("#outer > summary").click()
    frame.locator("#inner > summary").click()
    expect(frame.locator("#inner p")).to_be_visible()

    _add_inspect_note(page, "#inner p", "Check retention")
    page.locator("#sendBtn").click()
    expect(page.locator("#activityCount")).to_have_text("1")

    # Collapse both disclosures, then jump from history entry.
    frame.locator("#inner > summary").click()
    frame.locator("#outer > summary").click()
    expect(frame.locator("#outer")).not_to_have_attribute("open", "")

    page.locator("#activityBody button.history-entry").click()
    expect(frame.locator("#outer")).to_have_attribute("open", "")
    expect(frame.locator("#inner")).to_have_attribute("open", "")
    expect(frame.locator("#inner p")).to_be_visible()

    # Positional selector without ID: changing text refuses to open collapsed details and warns.
    artifact.write_text(
        """<!doctype html><html><body>
        <details id="outer"><summary>Outer</summary>
          <details id="inner"><summary>Inner</summary>
            <p>Different content</p>
          </details>
        </details>
        </body></html>""",
        encoding="utf-8",
    )
    expect(frame.locator("#outer")).not_to_have_attribute("open", "")
    expect(frame.locator("#inner p")).to_have_text("Different content")
    page.locator("#activityBody button.history-entry").click()
    expect(frame.locator("#outer")).not_to_have_attribute("open", "")
    expect(page.locator("#toast")).to_contain_text("Could not verify")
    assert spotter.poll(sid)["status"] == "waiting"


def test_honest_clear_history_dialog_sse_and_draft_preservation(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    _, sid, url = spotter.open_artifact(
        "<!doctype html><html><body><h1>Plan</h1></body></html>"
    )
    _open_review(page, url)

    page.locator("#generalInput").fill("first question")
    page.locator("#sendBtn").click()
    expect(page.locator("#activityCount")).to_have_text("1")

    page.locator("#generalInput").fill("unsent draft")

    with _dialog_controller(page) as dialogs:
        # Dismiss while 1 item is queued -> prompt mentions queued count, history stays.
        page.locator("#clearHistory").click()
        assert len(dialogs["messages"]) == 1
        assert "1" in dialogs["messages"][-1]
        expect(page.locator("#activityCount")).to_have_text("1")

        # Polling delivers item and broadcasts history_delivered SSE.
        polled = spotter.poll(sid)
        assert polled["status"] == "feedback"
        assert polled["general_message"] == "first question"

        # Give SSE event a moment to update pendingIds, then dismiss again.
        page.wait_for_timeout(150)
        page.locator("#clearHistory").click()
        assert len(dialogs["messages"]) == 2
        assert "cancel 1" not in dialogs["messages"][-1]
        assert "(1)" not in dialogs["messages"][-1]

        # Queue a second item, accept clear -> deletes history + queue, keeps draft.
        page.locator("#generalInput").fill("second queued")
        page.locator("#sendBtn").click()
        expect(page.locator("#activityCount")).to_have_text("2")
        page.locator("#generalInput").fill("unsent draft")

        dialogs["accept"] = True
        page.locator("#clearHistory").click()
        assert "1" in dialogs["messages"][-1]
        expect(page.locator("#activityCount")).to_have_text("0")
        expect(page.locator("#clearHistory")).to_be_hidden()
        expect(page.locator("#generalInput")).to_have_value("unsent draft")
        assert spotter.poll(sid)["status"] == "waiting"

    # Live SSE agent_message and CLI history_cleared.
    spotter.say(sid, "Agent reply")
    expect(page.locator("#activityBody")).to_contain_text("Agent reply")
    expect(page.locator("#activityCount")).to_have_text("1")

    spotter.clear_history_api(sid)
    expect(page.locator("#activityCount")).to_have_text("0")
    expect(page.locator("#generalInput")).to_have_value("unsent draft")


def test_stale_feedback_badge_and_resend_button_on_file_change(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    artifact, sid, url = spotter.open_artifact(
        "<!doctype html><html><body><p id='p1'>Version 1</p></body></html>"
    )
    _open_review(page, url)

    page.locator("#generalInput").fill("Check timeline")
    page.locator("#sendBtn").click()
    expect(page.locator("#activityCount")).to_have_text("1")

    # Switch to Unanswered before the file changes; once all items turn stale,
    # the filter must reset so stale card and Resend remain visible.
    page.locator("#filterUnansweredBtn").click()

    # Modify file on disk before agent polls -> marked stale live via SSE.
    artifact.write_text(
        "<!doctype html><html><body><p id='p1'>Version 2</p></body></html>",
        encoding="utf-8",
    )
    expect(page.locator(".feed-item.stale")).to_have_count(1)
    expect(page.locator(".resend-btn")).to_have_count(1)
    assert spotter.poll(sid)["status"] == "waiting"

    # Clicking resend reposts feedback against V2.
    page.locator(".resend-btn").click()
    expect(page.locator(".feed-item.sent:not(.stale)")).to_have_count(1)
    polled = spotter.poll(sid)
    assert polled["status"] == "feedback"
    assert polled["general_message"] == "Check timeline"


def test_stale_feedback_conflict_reloads_and_preserves_draft(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=30.0)
    artifact, sid, url = spotter.open_artifact(
        "<!doctype html><html><body><h1>Draft V1</h1></body></html>"
    )
    _open_review(page, url)

    page.locator("#generalInput").fill("Keep this draft")
    artifact.write_text(
        "<!doctype html><html><body><h1>Draft V2</h1></body></html>",
        encoding="utf-8",
    )
    page.locator("#sendBtn").click()

    expect(page.locator("#toast")).to_contain_text("File changed")
    expect(page.locator("#generalInput")).to_have_value("Keep this draft")
    expect(page.frame_locator("#artifact").locator("h1")).to_have_text("Draft V2")
    expect(page.locator("#approveBtn")).to_be_enabled()
    assert spotter.poll(sid)["status"] == "waiting"

    page.locator("#sendBtn").click()
    expect(page.locator("#activityCount")).to_have_text("1")
    polled = spotter.poll(sid)
    assert polled["status"] == "feedback"
    assert polled["general_message"] == "Keep this draft"


def test_item_ids_statuses_replies_and_unanswered_filter(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    artifact, sid, url = spotter.open_artifact(
        "<!doctype html><html><body><p id='p1'>Release date: May 1</p></body></html>"
    )
    _open_review(page, url)

    # Batch B1: general + inspect note (B1.1, B1.2).
    _add_inspect_note(page, "#p1", "Why May?")
    page.locator("#generalInput").fill("Check risks")
    page.locator("#sendBtn").click()
    expect(page.locator(".history-item-wrap")).to_have_count(2)

    # Batch B2: general only (B2.1).
    page.locator("#generalInput").fill("Add summary")
    page.locator("#sendBtn").click()
    expect(page.locator(".history-item-wrap")).to_have_count(3)

    # Before poll: all items show Queued.
    for item_id in ("B1.1", "B1.2", "B2.1"):
        expect(page.locator(f'.history-item-wrap[data-item-id="{item_id}"]')).to_have_attribute(
            "data-status", "queued"
        )

    polled = spotter.poll(sid)
    assert polled["status"] == "feedback"
    assert [b["batch_id"] for b in polled["batches"]] == ["B1", "B2"]

    # After poll: SSE flips items to Received.
    for item_id in ("B1.1", "B1.2", "B2.1"):
        expect(page.locator(f'.history-item-wrap[data-item-id="{item_id}"]')).to_have_attribute(
            "data-status", "received"
        )

    # Reply out of order, skip B1.1, emit status message, save HTML.
    spotter.reply(sid, "B2.1", "Summary added")
    spotter.reply(sid, "B1.2", "Should we include April?", status="needs_clarification")
    spotter.say(sid, "Updating HTML...")
    artifact.write_text(
        "<!doctype html><html><body><p id='p1'>Release date: May 1 (updated)</p></body></html>",
        encoding="utf-8",
    )

    expect(page.locator('.history-item-wrap[data-item-id="B2.1"]')).to_have_attribute(
        "data-status", "answered"
    )
    expect(page.locator('.history-item-wrap[data-item-id="B2.1"]')).to_contain_text("Summary added")
    expect(page.locator('.history-item-wrap[data-item-id="B1.2"]')).to_have_attribute(
        "data-status", "needs_clarification"
    )
    expect(page.locator('.history-item-wrap[data-item-id="B1.2"]')).to_contain_text(
        "Should we include April?"
    )
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_have_attribute(
        "data-status", "received"
    )

    # Filter Unanswered hides B2.1 and status bubble, keeping B1.1 and B1.2.
    expect(page.frame_locator("#artifact").locator("#p1")).to_contain_text("(updated)")
    expect(page.locator("#filterUnansweredBtn")).to_contain_text("2")
    page.locator("#filterUnansweredBtn").click()
    expect(page.locator(".history-item-wrap")).to_have_count(2)
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_be_visible()
    expect(page.locator('.history-item-wrap[data-item-id="B1.2"]')).to_be_visible()
    expect(page.locator('.history-item-wrap[data-item-id="B2.1"]')).to_have_count(0)
    expect(page.locator(".feed-item.agent")).to_have_count(0)

    # Reload persists statuses and replies from SQLite.
    page.reload()
    expect(page.locator("#approveBtn")).to_be_enabled()
    expect(page.locator('.history-item-wrap[data-item-id="B2.1"]')).to_have_attribute(
        "data-status", "answered"
    )
    expect(page.locator('.history-item-wrap[data-item-id="B1.2"]')).to_have_attribute(
        "data-status", "needs_clarification"
    )
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_have_attribute(
        "data-status", "received"
    )


def test_stable_target_id_survives_edit_move_delete_and_preserves_scroll(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    artifact, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <section><h2 id="intro">Intro</h2><p id="timeline" class="v1">Launch in <b>May</b></p></section>
        </body></html>"""
    )
    _open_review(page, url)

    frame = page.frame_locator("#artifact")
    # Annotate nested inline <b> inside #timeline -> captures target_id="timeline"
    # and must NOT show a false "updated" badge before the HTML changes.
    _add_inspect_note(page, "#timeline b", "Check date")
    page.locator("#sendBtn").click()
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_have_attribute(
        "data-target-state", "ok"
    )
    expect(page.locator(".target-state-pill")).to_have_count(0)

    polled = spotter.poll(sid)
    assert polled["annotations"][0]["target_id"] == "timeline"

    # Change class, move #timeline below a newly inserted section, and edit text.
    artifact.write_text(
        """<!doctype html><html><body>
        <section><h2>New Summary</h2><p>Inserted at top.</p></section>
        <div style="height:1200px"></div>
        <section><p id="timeline" class="v2">Launch in <b>June</b></p></section>
        </body></html>""",
        encoding="utf-8",
    )
    expect(frame.locator("#timeline")).to_contain_text("June")
    expect(page.locator(".target-state-pill.state-updated")).to_have_text("updated")

    # Click jump still resolves #timeline, scrolls to it, and notifies text updated.
    page.locator("#activityBody button.history-entry").click()
    expect(page.locator("#toast")).to_contain_text("Block text was updated.")

    # Remove #timeline completely -> history keeps comment/reply and marks block removed.
    spotter.reply(sid, "B1.1", "Moved launch to June.")
    artifact.write_text(
        "<!doctype html><html><body><section><h2>Only Summary</h2></section></body></html>",
        encoding="utf-8",
    )
    expect(frame.locator("h2")).to_have_text("Only Summary")
    expect(page.locator(".target-state-pill.state-deleted")).to_have_text("block removed")
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_contain_text(
        "Moved launch to June."
    )
    page.locator("#activityBody button.history-entry").click()
    expect(page.locator("#toast")).to_contain_text("Original block was removed.")

    # Non-intrusive scroll: add enough items to overflow #activityBody, scroll to top,
    # emit a live reply, and confirm scrollTop does not jump to the bottom.
    for i in range(8):
        page.locator("#generalInput").fill(f"Overflow question {i} " + ("detail " * 8))
        page.locator("#sendBtn").click()
    expect(page.locator("#activityCount")).to_have_text("9")
    spotter.poll(sid)

    page.locator("#activityBody").evaluate("el => { el.scrollTop = 0; }")
    scroll_height = page.locator("#activityBody").evaluate("el => el.scrollHeight")
    client_height = page.locator("#activityBody").evaluate("el => el.clientHeight")
    assert scroll_height > client_height

    spotter.reply(sid, "B9.1", "Live reply while reading top.")
    expect(page.locator('.history-item-wrap[data-item-id="B9.1"]')).to_have_attribute(
        "data-status", "answered"
    )
    assert page.locator("#activityBody").evaluate("el => el.scrollTop") == 0


def test_target_id_disambiguates_dom_id_and_data_spotter_id(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    artifact, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <p id="shared">By DOM ID</p>
        <div data-spotter-id="shared">By Data Attr</div>
        </body></html>"""
    )
    _open_review(page, url)

    _add_inspect_note(page, "#shared", "DOM id note")
    _add_inspect_note(page, '[data-spotter-id="shared"]', "Data attr note")
    page.locator("#sendBtn").click()
    expect(page.locator(".history-item-wrap")).to_have_count(2)

    polled = spotter.poll(sid)
    assert [a["target_id"] for a in polled["annotations"]] == [
        "shared",
        "data-spotter-id:shared",
    ]
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_have_attribute(
        "data-target-state", "ok"
    )
    expect(page.locator('.history-item-wrap[data-item-id="B1.2"]')).to_have_attribute(
        "data-target-state", "ok"
    )

    # Removing only [data-spotter-id="shared"] leaves #shared intact ("ok").
    artifact.write_text(
        '<!doctype html><html><body><p id="shared">By DOM ID</p></body></html>',
        encoding="utf-8",
    )
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_have_attribute(
        "data-target-state", "ok"
    )
    expect(page.locator('.history-item-wrap[data-item-id="B1.2"]')).to_have_attribute(
        "data-target-state", "deleted"
    )


def test_reply_changed_target_links_jump_and_detect_removal(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    artifact, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <section id="budget"><h2>Budget</h2><p>Add cost table below.</p></section>
        </body></html>"""
    )
    _open_review(page, url)

    _add_inspect_note(page, "#budget", "Add a table here")
    page.locator("#sendBtn").click()
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_have_count(1)
    spotter.poll(sid)

    # Agent edits HTML directly adding a table inside a collapsed <details>
    # and a separate element with the same value in data-spotter-id.
    artifact.write_text(
        """<!doctype html><html><body>
        <section id="budget"><h2>Budget</h2><p>Add cost table below.</p>
          <details id="details-box"><summary>Cost details</summary>
            <table id="budget-table"><tr><td>Total</td><td>100</td></tr></table>
          </details>
          <div data-spotter-id="budget-table">Summary note</div>
        </section>
        </body></html>""",
        encoding="utf-8",
    )
    frame = page.frame_locator("#artifact")
    expect(frame.locator("#details-box")).to_be_attached()
    expect(frame.locator("#details-box")).not_to_have_attribute("open", "")

    spotter.reply(
        sid,
        "B1.1",
        "Added cost table.",
        changed_targets=["budget-table", "data-spotter-id:budget-table"],
    )
    btn = page.locator('.reply-target-btn[data-target-id="budget-table"]')
    data_btn = page.locator('.reply-target-btn[data-target-id="data-spotter-id:budget-table"]')
    expect(btn).to_be_visible()
    expect(btn).to_have_text("#budget-table ↗")
    expect(data_btn).to_be_visible()
    expect(data_btn).to_have_text("data-spotter-id:budget-table ↗")
    btn.click()
    expect(frame.locator("#details-box")).to_have_attribute("open", "")
    expect(frame.locator("#budget-table")).to_be_visible()

    # Reload persists changed target buttons from SQLite.
    page.reload()
    expect(page.locator("#approveBtn")).to_be_enabled()
    expect(page.locator('.reply-target-btn[data-target-id="budget-table"]')).to_be_visible()
    expect(
        page.locator('.reply-target-btn[data-target-id="data-spotter-id:budget-table"]')
    ).to_be_visible()

    # Removing the linked blocks marks both buttons deleted and shows toast on click.
    artifact.write_text(
        '<!doctype html><html><body><section id="budget"><h2>Budget</h2></section></body></html>',
        encoding="utf-8",
    )
    expect(frame.locator("#budget-table")).to_have_count(0)
    expect(page.locator('.reply-target-btn[data-target-id="budget-table"]')).to_have_class(
        "reply-target-btn state-deleted"
    )
    expect(
        page.locator('.reply-target-btn[data-target-id="data-spotter-id:budget-table"]')
    ).to_have_class("reply-target-btn state-deleted")
    page.locator('.reply-target-btn[data-target-id="budget-table"]').click()
    expect(page.locator("#toast")).to_contain_text("Original block was removed.")


def test_duplicate_text_without_id_jumps_to_annotated_occurrence_only(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    artifact, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <section><h2>Alpha</h2><p>Exact same sentence.</p></section>
        <div style="height:1200px"></div>
        <section><h2>Beta</h2><p>Exact same sentence.</p></section>
        </body></html>"""
    )
    _open_review(page, url)

    _add_inspect_note(page, "section:nth-of-type(2) p", "Check second copy")
    page.locator("#sendBtn").click()
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_have_count(1)
    polled = spotter.poll(sid)
    assert polled["annotations"][0]["target_id"] == ""
    assert polled["annotations"][0]["heading"] == "Beta"

    frame = page.frame_locator("#artifact")
    frame.locator("body").evaluate("() => window.scrollTo(0, 0)")
    expect(frame.locator("section:nth-of-type(1) p")).to_be_in_viewport()
    expect(frame.locator("section:nth-of-type(2) p")).not_to_be_in_viewport()

    page.locator("#activityBody button.history-entry").click()
    expect(frame.locator("section:nth-of-type(2) p")).to_be_in_viewport()
    expect(frame.locator("section:nth-of-type(1) p")).not_to_be_in_viewport()

    # Modifying only the second occurrence must NOT silently jump to the first.
    artifact.write_text(
        """<!doctype html><html><body>
        <section><h2>Alpha</h2><p>Exact same sentence.</p></section>
        <div style="height:1200px"></div>
        <section><h2>Beta</h2><p>Changed second sentence.</p></section>
        </body></html>""",
        encoding="utf-8",
    )
    expect(frame.locator("section:nth-of-type(2) p")).to_have_text(
        "Changed second sentence."
    )
    page.reload()
    expect(page.locator("#approveBtn")).to_be_enabled()
    frame.locator("section:nth-of-type(2) p").scroll_into_view_if_needed()
    expect(frame.locator("section:nth-of-type(2) p")).to_be_in_viewport()
    expect(frame.locator("section:nth-of-type(1) p")).not_to_be_in_viewport()

    page.locator("#activityBody button.history-entry").click()
    expect(page.locator("#toast")).to_contain_text("Could not verify")
    expect(frame.locator("section:nth-of-type(2) p")).to_be_in_viewport()
    expect(frame.locator("section:nth-of-type(1) p")).not_to_be_in_viewport()


def test_keyboard_shortcuts_toggle_inspect_escape_and_submit(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter()
    _, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <section id="intro"><h2>Intro</h2><p id="p1">Keyboard test</p></section>
        </body></html>"""
    )
    _open_review(page, url)

    inspect_btn = page.locator("#inspectBtn")
    active_re = re.compile(r"\bactive\b")
    expect(inspect_btn).not_to_have_class(active_re)

    page.keyboard.press("i")
    expect(inspect_btn).to_have_class(active_re)

    page.keyboard.press("Escape")
    expect(inspect_btn).not_to_have_class(active_re)

    # Open popover inside the iframe, cancel it with Escape (keeping Inspect on),
    # then exit Inspect with a second Escape.
    page.keyboard.press("i")
    expect(inspect_btn).to_have_class(active_re)
    frame = page.frame_locator("#artifact")
    overlay_host = frame.locator('spotter-overlay[data-spotter-host="true"]')
    frame.locator("#p1").click()
    expect(overlay_host).to_be_focused()
    page.keyboard.type("Draft to cancel")
    page.keyboard.press("Escape")
    expect(overlay_host).not_to_be_focused()
    expect(inspect_btn).to_have_class(active_re)

    # Confirm Inspect genuinely stayed active (without racing postMessage) by reopening popover.
    frame.locator("#p1").click()
    expect(overlay_host).to_be_focused()
    page.keyboard.press("Escape")
    expect(overlay_host).not_to_be_focused()
    expect(page.locator("#draftsCount")).to_have_text("0")

    page.keyboard.press("Escape")
    expect(inspect_btn).not_to_have_class(active_re)

    # Submit general feedback via Control+Enter.
    general = page.locator("#generalInput")
    general.fill("Submitted via shortcut")
    general.press("Control+Enter")
    expect(general).to_have_value("")
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_contain_text(
        "Submitted via shortcut"
    )
    assert spotter.poll(sid)["general_message"] == "Submitted via shortcut"


def test_blocked_script_csp_keeps_review_reply_changed_and_choices_working(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    artifact, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <p id="script-status">blocked</p>
        <script>document.getElementById("script-status").textContent = "executed";</script>
        <section id="plan"><p id="p1">Review item</p></section>
        <label><input type="radio" name="opt" value="v1" data-spotter-choice data-spotter-question="Pick">Option 1</label>
        </body></html>"""
    )
    _open_review(page, url)

    js_btn = page.locator("#jsToggleBtn")
    expect(js_btn).to_be_visible()
    expect(js_btn).to_have_class("js-blocked")
    expect(js_btn).to_have_text("⚠ JS blocked (1) · Allow")

    frame = page.frame_locator("#artifact")
    expect(frame.locator("#script-status")).to_have_text("blocked")

    _add_inspect_note(page, "#p1", "Check CSP")
    page.locator("#sendBtn").click()
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_have_count(1)
    spotter.poll(sid)

    artifact.write_text(
        """<!doctype html><html><body>
        <p id="script-status">blocked</p>
        <script>document.getElementById("script-status").textContent = "executed";</script>
        <section id="plan"><p id="p1">Review item</p></section>
        <label><input type="radio" name="opt" value="v1" data-spotter-choice data-spotter-question="Pick">Option 1</label>
        <div style="height:1200px"></div>
        <div id="added-note">Added while JS blocked</div>
        </body></html>""",
        encoding="utf-8",
    )
    expect(frame.locator("#added-note")).to_be_attached()
    expect(frame.locator("#added-note")).not_to_be_in_viewport()
    expect(frame.locator("#script-status")).to_have_text("blocked")

    spotter.reply(sid, "B1.1", "Added note.", changed_targets=["added-note"])
    btn = page.locator('.reply-target-btn[data-target-id="added-note"]')
    expect(btn).to_be_visible()
    expect(btn).to_have_text("#added-note ↗")
    btn.click()
    expect(frame.locator("#added-note")).to_be_in_viewport()
    expect(page.locator("#toast")).not_to_contain_text("Could not verify")
    expect(page.locator("#toast")).not_to_contain_text("removed")

    frame.locator('input[name="opt"]').check()
    page.locator("#approveBtn").click()
    expect(page.locator("#toast")).to_contain_text("approved")
    polled = spotter.poll(sid)
    assert polled["status"] == "approved"
    assert [c["label"] for c in polled["choices"]] == ["Option 1"]


def test_prechecked_choices_cleared_approve_count_and_clear_all(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    html_template = """<!doctype html><html><body>
        <h1>{title}</h1>
        <label><input type="checkbox" name="feat" value="a" checked data-spotter-choice data-spotter-question="Features" data-spotter-label="Feat A"> Feat A</label>
        <label><input type="checkbox" name="feat" value="b" data-spotter-choice data-spotter-question="Features" data-spotter-label="Feat B"> Feat B</label>
        <label><input type="radio" name="plan" value="pro" checked data-spotter-choice data-spotter-question="Plan" data-spotter-label="Pro"> Pro</label>
        </body></html>"""
    artifact, sid, url = spotter.open_artifact(html_template.format(title="Clean Start V1"))
    _open_review(page, url)

    frame = page.frame_locator("#artifact")
    expect(frame.locator('input[value="a"]')).not_to_be_checked()
    expect(frame.locator('input[value="pro"]')).not_to_be_checked()
    expect(page.locator("#choicesCount")).to_have_text("0")
    expect(page.locator("#approveBtn")).to_have_text("Approve")
    expect(page.locator("#clearChoicesBtn")).to_be_hidden()

    frame.locator('input[value="a"]').check()
    frame.locator('input[value="b"]').check()
    expect(page.locator("#choicesCount")).to_have_text("2")
    expect(page.locator("#approveBtn")).to_have_text("Approve (2 choices)")
    expect(page.locator("#clearChoicesBtn")).to_be_visible()

    page.locator("#clearChoicesBtn").click()
    expect(frame.locator('input[value="a"]')).not_to_be_checked()
    expect(frame.locator('input[value="b"]')).not_to_be_checked()
    expect(page.locator("#choicesCount")).to_have_text("0")
    expect(page.locator("#approveBtn")).to_have_text("Approve")
    expect(page.locator("#clearChoicesBtn")).to_be_hidden()

    # Explicit user selection persists across artifact reload (not wiped by clearInitialDefaultChoices).
    frame.locator('input[value="b"]').check()
    expect(page.locator("#approveBtn")).to_have_text("Approve (1 choice)")
    artifact.write_text(html_template.format(title="Clean Start V2"), encoding="utf-8")
    expect(frame.locator("h1")).to_have_text("Clean Start V2")
    expect(frame.locator('input[value="a"]')).not_to_be_checked()
    expect(frame.locator('input[value="b"]')).to_be_checked()
    expect(page.locator("#choicesCount")).to_have_text("1")
    expect(page.locator("#approveBtn")).to_have_text("Approve (1 choice)")

    page.locator("#approveBtn").click()
    expect(page.locator("#toast")).to_contain_text("approved")
    polled = spotter.poll(sid)
    assert polled["status"] == "approved"
    assert [c["label"] for c in polled["choices"]] == ["Feat B"]


def test_data_spotter_commit_sends_single_group_as_feedback_without_ending_review(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    _, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <section id="step1">
          <h2>Step 1</h2>
          <label><input type="radio" name="step1" value="opt1a" data-spotter-choice data-spotter-question="Step 1" data-spotter-label="Option 1A"> Option 1A</label>
          <label><input type="radio" name="step1" value="opt1b" data-spotter-choice data-spotter-question="Step 1" data-spotter-label="Option 1B"> Option 1B</label>
          <button type="button" data-spotter-commit="step1">Commit Step 1</button>
        </section>
        <section id="step2">
          <h2>Step 2</h2>
          <label><input type="checkbox" name="step2" value="opt2a" checked data-spotter-choice data-spotter-question="Step 2" data-spotter-label="Option 2A"> Option 2A</label>
          <button type="button" data-spotter-commit="step2">Commit Step 2</button>
        </section>
        </body></html>"""
    )
    _open_review(page, url)

    frame = page.frame_locator("#artifact")
    # Pre-checked default inside step2 is cleared on initial load.
    expect(frame.locator('input[value="opt2a"]')).not_to_be_checked()

    # Clicking commit with nothing selected warns and sends nothing.
    frame.locator('button[data-spotter-commit="step1"]').click()
    expect(page.locator("#toast")).to_contain_text("Select at least one option first.")
    assert spotter.poll(sid)["status"] == "waiting"

    # Selecting inside commit scopes stays local — does not enter #choicesSection or Approve label.
    frame.locator('input[value="opt1b"]').check()
    frame.locator('input[value="opt2a"]').check()
    expect(page.locator("#choicesCount")).to_have_text("0")
    expect(page.locator("#approveBtn")).to_have_text("Approve")

    # Commit Step 1 only -> arrives as status: feedback (B1.1), review loop stays open.
    frame.locator('button[data-spotter-commit="step1"]').click()
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_contain_text("Option 1B")
    expect(frame.locator('input[value="opt1b"]')).not_to_be_checked()
    expect(frame.locator('input[value="opt2a"]')).to_be_checked()

    polled1 = spotter.poll(sid)
    assert polled1["status"] == "feedback"
    assert [c["label"] for c in polled1["choices"]] == ["Option 1B"]
    assert polled1["choices"][0]["item_id"] == "B1.1"
    assert polled1["choices"][0]["target_id"] == "step1"

    spotter.reply(sid, "B1.1", "Applied step 1.", changed_targets=["step1"])
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_contain_text(
        "Applied step 1."
    )

    # Commit Step 2 afterwards -> arrives as feedback B2.1.
    frame.locator('button[data-spotter-commit="step2"]').click()
    expect(page.locator('.history-item-wrap[data-item-id="B2.1"]')).to_contain_text("Option 2A")
    polled2 = spotter.poll(sid)
    assert polled2["status"] == "feedback"
    assert [c["label"] for c in polled2["choices"]] == ["Option 2A"]
    assert polled2["choices"][0]["item_id"] == "B2.1"
    assert polled2["choices"][0]["target_id"] == "step2"


def test_commit_ignores_untrusted_js_clicks_even_when_local_js_enabled(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    _, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <script>window.__demoLoaded = true;</script>
        <section id="sec">
          <label><input type="radio" name="opt" value="v1" data-spotter-choice data-spotter-question="Pick" data-spotter-label="Option 1"> Option 1</label>
          <label><input type="radio" name="opt" value="v2" data-spotter-choice data-spotter-question="Pick" data-spotter-label="Option 2"> Option 2</label>
          <button type="button" data-spotter-commit="sec">Go</button>
        </section>
        </body></html>"""
    )
    _open_review(page, url)

    page.locator("#jsToggleBtn").click()
    expect(page.locator("#jsToggleBtn")).to_have_class("js-on")

    frame = page.frame_locator("#artifact")
    frame.locator("body").evaluate(
        """() => {
            const inp = document.querySelector('input[value="v1"]');
            const btn = document.querySelector('button[data-spotter-commit="sec"]');
            inp.click();
            btn.click();
        }"""
    )
    expect(page.locator("#activityCount")).to_have_text("0")
    assert spotter.poll(sid)["status"] == "waiting"

    # Even a REAL user click on Commit must NOT send the JS-checked radio (v1).
    expect(frame.locator('input[value="v1"]')).to_be_checked()
    frame.locator('button[data-spotter-commit="sec"]').click()
    expect(page.locator("#toast")).to_contain_text("Select at least one option first.")
    expect(page.locator("#activityCount")).to_have_text("0")
    assert spotter.poll(sid)["status"] == "waiting"

    # Real user selecting Option 2 and clicking Commit sends Option 2.
    frame.locator('input[value="v2"]').check()
    frame.locator('button[data-spotter-commit="sec"]').click()
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_contain_text("Option 2")
    polled = spotter.poll(sid)
    assert polled["status"] == "feedback"
    assert [c["label"] for c in polled["choices"]] == ["Option 2"]


def test_commit_radio_exact_uncheck_fifo_queue_and_fail_closed_unbound_scope(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=0.1)
    _, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <form id="f1">
          <label><input type="radio" name="action" value="db" data-spotter-choice data-spotter-question="DB" data-spotter-label="DB Change"> DB Change</label>
        </form>
        <form id="f2">
          <label><input type="radio" name="action" value="deploy" data-spotter-choice data-spotter-question="Deploy" data-spotter-label="Deploy Change"> Deploy Change</label>
        </form>
        <button type="button" data-spotter-commit="action">Loose</button>

        <section id="race">
          <label><input type="radio" name="race" value="a" data-spotter-choice data-spotter-question="Race" data-spotter-label="Radio A"> Radio A</label>
          <label><input type="radio" name="race" value="b" data-spotter-choice data-spotter-question="Race" data-spotter-label="Radio B"> Radio B</label>
          <button type="button" data-spotter-commit="race">Commit Race</button>
        </section>

        <section id="q1">
          <label><input type="checkbox" name="q1" value="1" data-spotter-choice data-spotter-question="Q1" data-spotter-label="Item 1"> Item 1</label>
          <button type="button" data-spotter-commit="q1">Commit Q1</button>
        </section>
        <section id="q2">
          <label><input type="checkbox" name="q2" value="2" data-spotter-choice data-spotter-question="Q2" data-spotter-label="Item 2"> Item 2</label>
          <button type="button" data-spotter-commit="q2">Commit Q2</button>
        </section>
        </body></html>"""
    )
    _open_review(page, url)
    frame = page.frame_locator("#artifact")

    # I-04: Unbound button outside <form> fails closed with explicit error toast and steals nothing.
    frame.locator('input[value="db"]').check()
    frame.locator('input[value="deploy"]').check()
    frame.locator('button[data-spotter-commit="action"]').click()
    expect(page.locator("#toast")).to_contain_text("Button is not bound to a choice group")
    assert spotter.poll(sid)["status"] == "waiting"
    expect(frame.locator('input[value="db"]')).to_be_checked()
    expect(frame.locator('input[value="deploy"]')).to_be_checked()

    # Delay feedback POST requests briefly so in-flight races and FIFO queueing are deterministic.
    delayed_count = {"n": 0}

    def _delay_feedback(route) -> None:
        if route.request.method == "POST":
            delayed_count["n"] += 1
            if delayed_count["n"] <= 2:
                page.wait_for_timeout(300)
        route.continue_()

    page.route("**/api/sessions/*/feedback", _delay_feedback)

    # I-02: Switching from Radio A to Radio B while A's commit is in flight preserves Radio B.
    frame.locator('input[value="a"]').check()
    frame.locator('button[data-spotter-commit="race"]').click()
    page.wait_for_timeout(50)
    frame.locator('input[value="b"]').check()
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_contain_text("Radio A")
    expect(frame.locator('input[value="a"]')).not_to_be_checked()
    expect(frame.locator('input[value="b"]')).to_be_checked()
    polled_race = spotter.poll(sid)
    assert polled_race["status"] == "feedback"
    assert [c["label"] for c in polled_race["choices"]] == ["Radio A"]

    # I-03: Clicking Commit Q1 and immediately Commit Q2 delivers both in FIFO order.
    frame.locator('input[value="1"]').check()
    frame.locator('input[value="2"]').check()
    frame.locator('button[data-spotter-commit="q1"]').click()
    frame.locator('button[data-spotter-commit="q2"]').click()
    expect(page.locator('.history-item-wrap[data-item-id="B2.1"]')).to_contain_text("Item 1")
    expect(page.locator('.history-item-wrap[data-item-id="B3.1"]')).to_contain_text("Item 2")
    polled_fifo = spotter.poll(sid)
    assert polled_fifo["status"] == "feedback"
    assert [(c["item_id"], c["label"]) for c in polled_fifo["choices"]] == [
        ("B2.1", "Item 1"),
        ("B3.1", "Item 2"),
    ]


def test_round2_review_fixes_radio_resubmit_sync_reload_toast_and_form_submit(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=30.0)
    _, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <section id="resub">
          <label><input type="radio" name="resub" value="a" data-spotter-choice data-spotter-question="Resub" data-spotter-label="Radio A"> Radio A</label>
          <label><input type="radio" name="resub" value="b" data-spotter-choice data-spotter-question="Resub" data-spotter-label="Radio B"> Radio B</label>
          <button type="button" data-spotter-commit="resub">Send Resub</button>
        </section>

        <div id="mixed">
          <label><input type="radio" name="shared" value="ext" data-spotter-choice data-spotter-question="Shared" data-spotter-label="External Opt"> External Opt</label>
          <div data-spotter-commit-scope="inner_shared">
            <label><input type="radio" name="shared" value="int" data-spotter-choice data-spotter-question="Shared" data-spotter-label="Internal Opt"> Internal Opt</label>
            <button type="button" data-spotter-commit="inner_shared">Send Inner</button>
          </div>
        </div>

        <section id="drop1">
          <label><input type="checkbox" name="drop1" value="1" data-spotter-choice data-spotter-question="Drop Q1" data-spotter-label="Drop One"> Drop One</label>
          <button type="button" data-spotter-commit="drop1">Send Drop 1</button>
        </section>
        <section id="drop2">
          <label><input type="checkbox" name="drop2" value="2" data-spotter-choice data-spotter-question="Drop Q2" data-spotter-label="Drop Two"> Drop Two</label>
          <button type="button" data-spotter-commit="drop2">Send Drop 2</button>
        </section>

        <form id="calc-form">
          <input type="radio" name="calc-form" value="x" data-spotter-choice data-spotter-question="Calc" data-spotter-label="Option X">
          <button type="submit" id="calc-btn">Calc</button>
          <button type="button" data-spotter-commit="calc-form">Commit Calc</button>
          <span id="calc-out">idle</span>
        </form>
        <script>
          document.getElementById("calc-form").addEventListener("submit", (e) => {
            e.preventDefault();
            document.getElementById("calc-out").textContent = "computed";
          });
        </script>
        </body></html>"""
    )
    _open_review(page, url)
    frame = page.frame_locator("#artifact")

    # I-02: Clicking a commit-scoped radio that unchecks an outside radio sharing the same name
    # silently clears the outside selection from sidebar Selected & Approve count.
    frame.locator('input[value="ext"]').check()
    expect(page.locator("#choicesCount")).to_have_text("1")
    expect(page.locator("#approveBtn")).to_have_text("Approve (1 choice)")
    frame.locator('input[value="int"]').check()
    expect(frame.locator('input[value="ext"]')).not_to_be_checked()
    expect(page.locator("#choicesCount")).to_have_text("0")
    expect(page.locator("#approveBtn")).to_have_text("Approve")

    # I-04: Unrelated submitter inside the same <form> is NOT default-prevented by inject.js,
    # whereas a submit event with a [data-spotter-commit] submitter IS prevented.
    # (The iframe sandbox intentionally omits allow-forms, so test SubmitEvent propagation directly.)
    page.locator("#jsToggleBtn").click()
    expect(page.locator("#jsToggleBtn")).to_have_class("js-on")
    expect(page.locator("#approveBtn")).to_be_enabled()
    calc_prevented = frame.locator("body").evaluate(
        """() => {
            const form = document.getElementById("calc-form");
            const calcBtn = document.getElementById("calc-btn");
            const ev = new SubmitEvent("submit", { bubbles: true, cancelable: true, submitter: calcBtn });
            form.dispatchEvent(ev);
            return ev.defaultPrevented;
        }"""
    )
    expect(frame.locator("#calc-out")).to_have_text("computed")
    assert calc_prevented is True  # page handler called e.preventDefault() and ran!

    commit_blocked_by_inject = frame.locator("body").evaluate(
        """() => {
            let pageSawSubmit = false;
            const form = document.getElementById("calc-form");
            const listener = (e) => { if (!e.defaultPrevented) pageSawSubmit = true; };
            form.addEventListener("submit", listener, { once: true });
            const commitBtn = form.querySelector("[data-spotter-commit]");
            const ev = new SubmitEvent("submit", { bubbles: true, cancelable: true, submitter: commitBtn });
            form.dispatchEvent(ev);
            return { defaultPrevented: ev.defaultPrevented, pageSawSubmit };
        }"""
    )
    assert commit_blocked_by_inject == {"defaultPrevented": True, "pageSawSubmit": False}
    expect(page.locator("#activityCount")).to_have_text("0")
    assert spotter.poll(sid)["status"] == "waiting"

    # Delay feedback POST briefly so A -> B resubmission and reload drop are deterministic.
    delayed = {"n": 0}

    def _delay_feedback(route) -> None:
        if route.request.method == "POST":
            delayed["n"] += 1
            if delayed["n"] in (1, 3):
                page.wait_for_timeout(300)
        route.continue_()

    page.route("**/api/sessions/*/feedback", _delay_feedback)

    # I-01: Sending Radio A, switching to Radio B and sending B while A is in flight sends BOTH.
    frame.locator('input[value="a"]').check()
    frame.locator('button[data-spotter-commit="resub"]').click()
    frame.locator('input[value="b"]').check()
    frame.locator('button[data-spotter-commit="resub"]').click()
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_contain_text("Radio A")
    expect(page.locator('.history-item-wrap[data-item-id="B2.1"]')).to_contain_text("Radio B")
    polled = spotter.poll(sid)
    assert polled["status"] == "feedback"
    # _merge_choices keeps the latest selection (Radio B) for the same radio group.
    assert [(c["item_id"], c["label"]) for c in polled["choices"]] == [
        ("B2.1", "Radio B"),
    ]

    # I-03: Reloading while Drop Two is still queued warns with the specific dropped item label.
    frame.locator('input[value="1"]').check()
    frame.locator('input[value="2"]').check()
    frame.locator('button[data-spotter-commit="drop1"]').click()
    frame.locator('button[data-spotter-commit="drop2"]').click()
    page.locator("#reloadBtn").click()
    expect(page.locator("#toast")).to_contain_text("Not sent (1)")
    expect(page.locator("#toast")).to_contain_text("Drop Q2 — Drop Two")


def test_round3_review_fixes_aba_resubmit_and_http_500_queue_error(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=30.0)
    _, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <section id="aba">
          <label><input type="radio" name="aba" value="a" data-spotter-choice data-spotter-question="ABA" data-spotter-label="Radio A"> Radio A</label>
          <label><input type="radio" name="aba" value="b" data-spotter-choice data-spotter-question="ABA" data-spotter-label="Radio B"> Radio B</label>
          <button type="button" data-spotter-commit="aba">Send ABA</button>
        </section>

        <section id="q1">
          <label><input type="checkbox" name="q1" value="1" data-spotter-choice data-spotter-question="Q1" data-spotter-label="Item One"> Item One</label>
          <button type="button" data-spotter-commit="q1">Send Q1</button>
        </section>
        <section id="q2">
          <label><input type="checkbox" name="q2" value="2" data-spotter-choice data-spotter-question="Q2" data-spotter-label="Item Two"> Item Two</label>
          <button type="button" data-spotter-commit="q2">Send Q2</button>
        </section>
        </body></html>"""
    )
    _open_review(page, url)
    frame = page.frame_locator("#artifact")

    # I-01: A -> B -> A while the first A is in flight preserves the final A (tail-only dedup).
    mode = {"fail_500": False, "n": 0}

    def _route_feedback(route) -> None:
        if route.request.method == "POST":
            mode["n"] += 1
            if mode["fail_500"]:
                page.wait_for_timeout(250)
                route.fulfill(status=500, content_type="text/plain", body="Server boom")
                return
            if mode["n"] == 1:
                page.wait_for_timeout(300)
        route.continue_()

    page.route("**/api/sessions/*/feedback", _route_feedback)

    frame.locator('input[value="a"]').check()
    frame.locator('button[data-spotter-commit="aba"]').click()
    frame.locator('input[value="b"]').check()
    frame.locator('button[data-spotter-commit="aba"]').click()
    frame.locator('input[value="a"]').check()
    frame.locator('button[data-spotter-commit="aba"]').click()
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_contain_text("Radio A")
    expect(page.locator('.history-item-wrap[data-item-id="B2.1"]')).to_contain_text("Radio B")
    expect(page.locator('.history-item-wrap[data-item-id="B3.1"]')).to_contain_text("Radio A")
    polled = spotter.poll(sid)
    assert polled["status"] == "feedback"
    assert [(c["item_id"], c["label"]) for c in polled["choices"]] == [
        ("B3.1", "Radio A"),
    ]

    # I-05: HTTP 500 while a second commit is queued shows the real server error and unsent items,
    # NOT a misleading "File changed" toast.
    mode["fail_500"] = True
    frame.locator('input[value="1"]').check()
    frame.locator('input[value="2"]').check()
    frame.locator('button[data-spotter-commit="q1"]').click()
    frame.locator('button[data-spotter-commit="q2"]').click()
    toast = page.locator("#toast")
    expect(toast).to_contain_text("Server boom")
    expect(toast).to_contain_text("Not sent (2)")
    expect(toast).to_contain_text("Q1 — Item One")
    expect(toast).to_contain_text("Q2 — Item Two")
    expect(toast).not_to_contain_text("File changed")


def test_round4_review_fixes_spoofed_change_exact_ref_seq_race_and_remote_target_id(
    page: Page, start_spotter: Callable[..., SpotterServer]
) -> None:
    spotter = start_spotter(watch_interval=30.0)
    _, sid, url = spotter.open_artifact(
        """<!doctype html><html><body>
        <script>window.__round4Ready = true;</script>
        <section id="approve-sec">
          <label><input type="checkbox" name="spoof_app" value="bad" data-spotter-choice data-spotter-question="Spoof Approve" data-spotter-label="Spoofed Opt"> Spoofed Opt</label>
          <label><input type="checkbox" name="real_app" value="good" data-spotter-choice data-spotter-question="Real Approve" data-spotter-label="Real Opt"> Real Opt</label>
        </section>

        <section id="dup-s1" data-spotter-commit-scope="s1">
          <h2>First Section</h2>
          <label><input type="checkbox" name="dup" value="yes" data-spotter-choice data-spotter-question="Dup S1" data-spotter-label="First Dup"> First Dup</label>
          <button type="button" data-spotter-commit="s1">Commit S1</button>
        </section>
        <section id="dup-s2" data-spotter-commit-scope="s2">
          <h2>Second Section</h2>
          <label><input type="checkbox" name="dup" value="yes" data-spotter-choice data-spotter-question="Dup S2" data-spotter-label="Second Dup"> Second Dup</label>
          <button type="button" data-spotter-commit="s2">Commit S2</button>
        </section>

        <section id="race-seq">
          <label><input type="checkbox" name="race_seq" value="r1" data-spotter-choice data-spotter-question="Race Seq" data-spotter-label="Seq Opt"> Seq Opt</label>
          <button type="button" data-spotter-commit="race-seq">Commit Seq</button>
        </section>

        <section id="remote-sec">
          <label><input type="radio" name="rem" value="v1" data-spotter-choice data-spotter-question="Remote Q" data-spotter-label="Remote Opt"> Remote Opt</label>
        </section>
        <footer id="footer-bar">
          <button type="button" data-spotter-commit="remote-sec">Commit Remote</button>
        </footer>
        </body></html>"""
    )
    _open_review(page, url)
    frame = page.frame_locator("#artifact")

    # I-01: JS input.click() emits a trusted change event in browsers, but must NOT be counted
    # when the user genuinely clicks Commit or Approve.
    page.locator("#jsToggleBtn").click()
    expect(page.locator("#jsToggleBtn")).to_have_class("js-on")
    expect(page.locator("#approveBtn")).to_be_enabled()

    frame.locator("body").evaluate(
        """() => {
            document.querySelector('input[name="spoof_app"]').click();
        }"""
    )
    expect(frame.locator('input[name="spoof_app"]')).to_be_checked()
    expect(page.locator("#choicesCount")).to_have_text("0")

    # I-02: Two checkboxes without id sharing name="dup" and value="yes" outside <form>.
    # Committing s2 must uncheck s2 ONLY, leaving s1 checked.
    s1_box = frame.locator('#dup-s1 input[name="dup"]')
    s2_box = frame.locator('#dup-s2 input[name="dup"]')
    s1_box.check()
    s2_box.check()
    frame.locator('button[data-spotter-commit="s2"]').click()
    expect(page.locator('.history-item-wrap[data-item-id="B1.1"]')).to_contain_text("Second Dup")
    expect(s2_box).not_to_be_checked()
    expect(s1_box).to_be_checked()
    polled_dup = spotter.poll(sid)
    assert [c["label"] for c in polled_dup["choices"]] == ["Second Dup"]

    # I-04: Remote commit button inside #footer-bar bound to #remote-sec must set target_id="remote-sec".
    frame.locator('#remote-sec input[value="v1"]').check()
    frame.locator('button[data-spotter-commit="remote-sec"]').click()
    expect(page.locator('.history-item-wrap[data-item-id="B2.1"]')).to_contain_text("Remote Opt")
    polled_rem = spotter.poll(sid)
    assert polled_rem["choices"][0]["target_id"] == "remote-sec"

    # I-03: Unchecking and re-checking the same checkbox while Commit POST is in flight
    # must NOT be wiped by the late response of that earlier POST.
    delayed = {"once": False}

    def _delay_once(route) -> None:
        if route.request.method == "POST" and not delayed["once"]:
            delayed["once"] = True
            page.wait_for_timeout(300)
        route.continue_()

    page.route("**/api/sessions/*/feedback", _delay_once)
    seq_box = frame.locator('input[name="race_seq"]')
    seq_box.check()
    frame.locator('button[data-spotter-commit="race-seq"]').click()
    page.wait_for_timeout(60)
    seq_box.uncheck()
    seq_box.check()
    expect(page.locator('.history-item-wrap[data-item-id="B3.1"]')).to_contain_text("Seq Opt")
    expect(seq_box).to_be_checked()
    polled_seq = spotter.poll(sid)
    assert [c["label"] for c in polled_seq["choices"]] == ["Seq Opt"]

    # Confirm I-01 on real Approve click: real_app is delivered, spoof_app is NOT.
    frame.locator('input[name="real_app"]').check()
    expect(page.locator("#choicesCount")).to_have_text("1")
    page.locator("#approveBtn").click()
    expect(page.locator("#toast")).to_contain_text("approved")
    polled_app = spotter.poll(sid)
    assert polled_app["status"] == "approved"
    assert [c["label"] for c in polled_app["choices"]] == ["Real Opt"]



