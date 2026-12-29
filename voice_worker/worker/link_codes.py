"""Connects someone who phoned Purti with the page they are looking at.

The page shows a code, and the caller types it on the phone's keypad. Without one, the call works
just the same but is not shown anywhere.
"""

import logging
import secrets
import time
from collections.abc import Awaitable, Callable

from pipecat.frames.frames import Frame, InputDTMFFrame
from pipecat.serializers.twilio import TwilioFrameSerializer

from purti_shared.models import CallEvent

from .language import CODE_IS_WRONG, PHONE_IS_LINKED
from .state import Call

logger = logging.getLogger(__name__)

_DIGITS = 6
_LIFETIME = 30 * 60
_MOST_TRIES = 3


class LinkCodes:
    def __init__(self) -> None:
        self._codes: dict[str, tuple[str, float]] = {}  # Code: (session, when it expires).

    def issue(self, session_id: str) -> str:
        """A new code for this page. Its earlier one stops working."""
        now = time.monotonic()
        self._codes = {
            code: (session, expires)
            for code, (session, expires) in self._codes.items()
            if expires > now and session != session_id
        }
        while (code := f"{secrets.randbelow(10**_DIGITS):0{_DIGITS}}") in self._codes:
            pass
        self._codes[code] = (session_id, now + _LIFETIME)
        return code

    def redeem(self, code: str) -> str | None:
        """The page this code belongs to. Each code works once."""
        session_id, expires = self._codes.pop(code, (None, 0.0))
        return session_id if expires > time.monotonic() else None


class Keypad:
    """What one caller types."""

    def __init__(
        self, call: Call, codes: LinkCodes, linked: Callable[[], Awaitable[None]] | None = None
    ):
        self._call, self._codes, self._linked = call, codes, linked
        self._typed, self._tries = "", 0

    async def press(self, key: str) -> None:
        if self._tries >= _MOST_TRIES:
            return
        self._typed = self._typed + key if key.isdigit() else ""  # Star or hash starts again.
        if len(self._typed) < _DIGITS:
            return
        typed, self._typed = self._typed, ""
        session_id = self._codes.redeem(typed)
        if session_id is None:
            self._tries += 1
            await self._say(CODE_IS_WRONG)
            return
        self._tries = _MOST_TRIES
        _follow(self._call, session_id)
        if self._linked:
            await self._linked()
        await self._say(PHONE_IS_LINKED)

    async def _say(self, phrases: dict) -> None:
        if self._call.say:
            await self._call.say(phrases)


def _follow(call: Call, session_id: str) -> None:
    """Show this call on the page from now on, and what was said before."""
    call.session_id = session_id
    if call.other_line:
        call.other_line.session_id = session_id
    # So that "Forget Me" on the page can also delete what is saved for this phone.
    call.save(call.store.update("calls", {"id": call.id}, {"session_id": session_id}))
    call.record("system", "system", payload={"phone_linked": True})
    if call.panels is None:
        return
    for line in call.transcript:
        event = CallEvent(
            session_id=session_id,
            call_id=call.id,
            event_type="agent_transcript" if line["role"] == "agent" else "user_transcript",
            speaker=line["role"],
            text=line["text"],
            language=line.get("lang"),
        )
        call.panels.show(session_id, event.model_dump(mode="json"))


class PhoneSerializer(TwilioFrameSerializer):
    """Keeps keypad presses out of the conversation."""

    keypad: Keypad | None = None

    async def deserialize(self, data: str | bytes) -> list[Frame]:
        frames = await super().deserialize(data)
        for frame in frames:
            if isinstance(frame, InputDTMFFrame) and self.keypad:
                await self.keypad.press(frame.button.value)
        return [frame for frame in frames if not isinstance(frame, InputDTMFFrame)]
