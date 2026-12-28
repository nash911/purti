"""Finds who a browser belongs to, and which calls it has open."""

import re

from fastapi import HTTPException, Request
from starlette.datastructures import State

from .memory import visitor_id
from .state import Call

SESSION_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")


def visitor_of(request: Request, session_id: str) -> str:
    """The elder's id. The browser's random session id is the only key to it."""
    if not SESSION_ID.fullmatch(session_id):
        raise HTTPException(404)
    return visitor_id(request.app.state.settings, session_id)


def calls_of(state: State, elder_id: str) -> list[Call]:
    return [call for call in state.elder_calls.values() if call.elder_id == elder_id]


def calls_shown_to(state: State, session_id: str) -> list[Call]:
    """Also finds phone calls that were linked to this page."""
    return [call for call in state.elder_calls.values() if call.session_id == session_id]
