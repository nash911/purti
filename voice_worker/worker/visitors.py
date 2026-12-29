"""Finds who a browser belongs to, and which calls it has open."""

import re

from fastapi import HTTPException, Request
from starlette.datastructures import State

from .memory import linked_elders, visitor_id
from .state import Call

SESSION_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")


def visitor_of(request: Request, session_id: str) -> str:
    """The elder's id. The browser's random session id is the only key to it."""
    if not SESSION_ID.fullmatch(session_id):
        raise HTTPException(404)
    return visitor_id(request.app.state.settings, session_id)


def calls_of(state: State, elder_id: str) -> list[Call]:
    return [call for call in state.elder_calls.values() if call.elder_id == elder_id]


def is_on_the_phone(state: State, session_id: str) -> bool:
    return any(call.by_phone and not call.over for call in calls_shown_to(state, session_id))


async def end_browser_calls(state: State, here: Call) -> None:
    """Somebody talks to Purti in one place at a time, and `here` is where they are now."""
    for call in calls_shown_to(state, here.session_id):
        if call is not here and call.move_away and not call.over:
            await call.move_away()


async def linked_phones(state: State, session_id: str) -> set[str]:
    """The elders of the phones that were linked to this page, also during the call."""
    elder_id = visitor_id(state.settings, session_id)
    now = {call.elder_id for call in calls_shown_to(state, session_id) if call.elder_id}
    return (now | await linked_elders(state.store, elder_id, session_id)) - {elder_id}


def calls_shown_to(state: State, session_id: str) -> list[Call]:
    """Also finds phone calls that were linked to this page."""
    return [call for call in state.elder_calls.values() if call.session_id == session_id]
