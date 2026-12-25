"""Pydantic models shared by the api and the voice worker."""

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

# Must match the check constraint on call_events.event_type.
EventType = Literal[
    "call_started",
    "call_ended",
    "user_transcript",
    "agent_transcript",
    "language_switch",
    "tool_call",
    "tool_result",
    "memory_loaded",
    "memory_written",
    "outbound_dialing",
    "outbound_connected",
    "ivr_prompt",
    "third_party_speech",
    "agent_to_third_party",
    "outbound_result",
    "translation",
    "document_received",
    "emergency_flag",
    "fallback",
    "error",
    "system",
]
Language = Literal["kn-IN", "hi-IN", "en-IN"]
Speaker = Literal["elder", "agent", "third_party", "ivr", "system"]


class Medication(BaseModel):
    name: str
    schedule: str | None = None


class Elder(BaseModel):
    """An elder's profile. Deliberately leaves out the phone number."""

    id: UUID
    full_name: str
    preferred_language: str = "kn-IN"
    city: str | None = None
    medications: list[Medication] = Field(default_factory=list)
    notes: str | None = None


class CallEvent(BaseModel):
    session_id: str
    event_type: EventType
    call_id: UUID | None = None
    speaker: Speaker | None = None
    text: str | None = None
    language: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
