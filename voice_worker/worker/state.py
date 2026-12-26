"""What is known about one call while it is running."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

from purti_shared.db import ResilientStore
from purti_shared.events import record_event
from purti_shared.models import CallEvent, EventType, Language, Speaker


@dataclass
class Call:
    id: str
    session_id: str  # Whose live panel sees this call.
    language: Language  # What the other person is speaking now.
    store: ResilientStore
    elder_id: str | None = None
    # The last language other than English they spoke. Letters are often read out in English.
    indian_language: Language | None = None
    transcript: list[dict[str, str]] = field(default_factory=list)
    languages_used: list[str] = field(default_factory=list)
    forget: bool = False  # The elder asked Purti to forget, so save nothing from this call.
    # Gives the agent news that nobody on the call said. Set once the call is running.
    notify: Callable[[str], Awaitable[None]] | None = None
    # Speaks a fixed sentence, given in every language. Set once the call is running.
    say: Callable[[dict[Language, str]], Awaitable[None]] | None = None
    _saves: set[asyncio.Task] = field(default_factory=set)

    def heard(self, language: Language) -> None:
        self.language = language
        if language != "en-IN":
            self.indian_language = language

    def agreed_to_last_question(self) -> bool:
        """Whether the elder has spoken since Purti last asked them something.

        Purti still judges whether the answer was yes. This only guarantees that a question
        was asked, so an action needing consent can never be the first the elder hears of it.
        """
        elder_spoke = False
        for index, line in reversed(list(enumerate(self.transcript))):
            if line["role"] == "elder":
                elder_spoke = True
            elif elder_spoke:
                # The greeting is a question too, but not one about this action.
                return index > 0 and "?" in line["text"]
        return False

    def record(
        self,
        event_type: EventType,
        speaker: Speaker,
        text: str | None = None,
        language: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Send an event to the live panel without delaying the conversation."""
        event = CallEvent(
            session_id=self.session_id,
            call_id=self.id,
            event_type=event_type,
            speaker=speaker,
            text=text,
            language=language,
            payload=payload or {},
        )
        self.save(record_event(self.store, event))

    def save(self, write: Coroutine[Any, Any, Any]) -> None:
        """Run a database write in the background. Writes keep their order."""
        task = asyncio.create_task(write)
        self._saves.add(task)
        task.add_done_callback(self._saves.discard)

    async def finish_saving(self) -> None:
        await asyncio.gather(*self._saves, return_exceptions=True)
