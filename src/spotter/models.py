"""Data models and session state structures for the Spotter daemon."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class OpenSessionRequest(BaseModel):
    """Payload to open or register an HTML artifact session."""

    path: str
    project: str | None = None
    tool: Literal["codex", "agy"] | None = None
    conversation_id: str | None = None
    restore: bool = False


class HistoryRequest(BaseModel):
    """CLI history access by path, including files that no longer exist."""

    path: str
    clear: bool = False


class ClearHistoryRequest(BaseModel):
    """Optional upper bound for clearing history from the browser sidebar."""

    through: int | None = None


class AnnotationItem(BaseModel):
    """Single text or element annotation captured in the browser."""

    kind: Literal["text", "element"]
    quote: str = ""
    heading: str = ""
    selector: str = ""
    target_id: str = ""
    html_snippet: str = ""
    comment: str

    @field_validator("comment")
    @classmethod
    def _comment_must_not_be_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Annotation comment cannot be empty")
        return cleaned


class ChoiceItem(BaseModel):
    """Single selected radio/checkbox choice captured from the artifact."""

    question: str = ""
    label: str
    value: str = ""
    group: str = ""
    form_id: str = ""
    kind: Literal["radio", "checkbox", ""] = ""
    target_id: str = ""

    @field_validator("label")
    @classmethod
    def _label_must_not_be_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Choice label cannot be empty")
        return cleaned


class SessionSettingsRequest(BaseModel):
    """Per-session security settings updated from the review shell top bar."""

    allow_local_js: bool


class FeedbackRequest(BaseModel):
    """Batch of user feedback submitted from the review sidebar."""

    general_message: str = ""
    revision: str | None = None
    annotations: list[AnnotationItem] = Field(default_factory=list)
    choices: list[ChoiceItem] = Field(default_factory=list)


class ApproveRequest(BaseModel):
    """Explicit approval payload with optional final note or annotations."""

    message: str = ""
    revision: str | None = None
    annotations: list[AnnotationItem] = Field(default_factory=list)
    choices: list[ChoiceItem] = Field(default_factory=list)


class SayRequest(BaseModel):
    """Short status message sent by the agent to the browser sidebar."""

    message: str


class ReplyRequest(BaseModel):
    """Reply targeting a specific feedback item ID (e.g. B1.1)."""

    item_id: str
    message: str
    status: Literal["answered", "needs_clarification"] = "answered"
    changed_targets: list[str] = Field(default_factory=list)


@dataclass(slots=True)
class AgentMessage:
    """Status message emitted by the agent via `spotter say`."""

    text: str
    ts: float = field(default_factory=time.time)


@dataclass(slots=True)
class SentBatch:
    """Submitted feedback or approval batch stored for sidebar history."""

    kind: Literal["feedback", "approved"]
    general_message: str
    annotations: list[dict]
    choices: list[dict] = field(default_factory=list)
    revision: str | None = None
    stale: bool = False
    ts: float = field(default_factory=time.time)
    batch_id: str | None = None
    items: list[dict] = field(default_factory=list)


@dataclass(slots=True)
class PollEvent:
    """Queued event waiting to be delivered to `spotter poll`."""

    event_type: Literal["feedback", "approved", "closed"]
    history_id: int | None = None
    expired_approval: bool = False
    revision: str | None = None
    general_message: str = ""
    annotations: list[dict] = field(default_factory=list)
    choices: list[dict] = field(default_factory=list)
    ts: float = field(default_factory=time.time)
    batch_id: str | None = None
    items: list[dict] = field(default_factory=list)


@dataclass
class SessionState:
    """In-memory runtime state for a single reviewed HTML file."""

    session_id: str
    file_path: Path
    last_mtime_ns: int | None = None
    last_size: int | None = None
    allow_local_js: bool = False
    sse_queues: set[asyncio.Queue[tuple[str, dict]]] = field(default_factory=set)
    had_viewer: bool = False
    close_timer: asyncio.Task[None] | None = None
    pending_close: bool = False
    history_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    event_signal: asyncio.Event = field(default_factory=asyncio.Event)
    active_poll_id: str | None = None
    poll_cancel_events: dict[str, asyncio.Event] = field(default_factory=dict)
    last_feedback_delivered_at: float | None = None
    last_broadcast_status: str | None = None
    raw_secret: str = ""
    channel_token: str = ""

    def agent_status(self, now: float | None = None) -> Literal["waiting", "working", "offline"]:
        """Return current agent lifecycle badge state for the UI."""
        if self.active_poll_id is not None:
            return "waiting"
        current_time = time.time() if now is None else now
        if (
            self.last_feedback_delivered_at is not None
            and (current_time - self.last_feedback_delivered_at) < 300.0
        ):
            return "working"
        return "offline"
