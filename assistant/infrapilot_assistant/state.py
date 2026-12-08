from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class DialogState(BaseModel):
    """Per-session task state, saved with the session (DynamoDB in AWS)."""
    intent: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    asked: list[str] = Field(default_factory=list)       # slots asked about in the last turn
    awaiting_confirmation: bool = False
    pending_intent: str | None = None  # uncertain task; keep the current task until confirmed
    pending_params: dict[str, Any] = Field(default_factory=dict)
    confirmed: bool = False
    defaults_shown: bool = False
    status: Literal["idle", "collecting", "ready", "cancelled"] = "idle"
    # The last GitHub repo the user linked: {"repo", "facts", "notes", "error"} (repo.py). Kept
    # when the task changes, so "now containerize it" still knows the repo.
    repo: dict[str, Any] | None = None
    # The sandbox (deploy request id) we asked "delete it?" about; the next "yes" deletes it.
    teardown_id: str | None = None


class Question(BaseModel):
    slot: str
    question: str
    options: list[str] = Field(default_factory=list)


class Turn(BaseModel):
    """What the assistant decided for one message."""
    type: Literal["answer", "clarification", "confirmation", "ready", "out_of_scope", "teardown", "resources"]
    intent: str
    confidence: float
    standalone_question: str
    message: str = ""                                    # reply text (not used for "answer")
    params: dict[str, Any] = Field(default_factory=dict) # task details, incl. defaults when ready
    questions: list[Question] = Field(default_factory=list)
    error_text: str | None = None
    # For type "teardown": find the user's sandbox and ask, or the user's answer to that question.
    # The Chat API does the rest, since only it knows the user's sandboxes.
    teardown: Literal["ask", "confirmed", "cancelled"] | None = None
    state: DialogState
    cost_usd: float = 0.0
