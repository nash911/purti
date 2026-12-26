"""Keeps track of what the elder has asked for, across a long call with many turns.

The agent loses conditions and order ("only if the first one works") as a conversation grows. A
small separate request keeps the list, and the agent sees it with every reply.
"""

import asyncio
import logging
from typing import Literal

from pydantic import BaseModel

from purti_shared.config import Settings
from purti_shared.llm import chat_json

from .state import Call

logger = logging.getLogger(__name__)

_SECONDS = 6
_OPEN = ("not_started", "in_progress", "needs_an_answer_from_the_elder", "did_not_work_yet")


class _Task(BaseModel):
    wanted: str
    details: str
    only_after: str
    status: Literal[
        "not_started",
        "in_progress",
        "needs_an_answer_from_the_elder",
        "did_not_work_yet",
        "done",
        "elder_dropped_it",
    ]
    next_step: str


class _Tasks(BaseModel):
    tasks: list[_Task]


_PROMPT = """You keep the task list for Purti, a voice assistant for elderly people. Purti can \
search the web, phone any place and speak with the elder. Read the conversation and list each \
separate thing the elder wants done, in the order they want it done, in English.

- wanted: the result the elder wants, in a few words.
- details: every fact, choice, limit and dislike the elder gave for it, such as what, when, \
where, how much, and what they refused. Use only what they said or accepted. The latest word counts.
- only_after: what must happen first, if the elder set an order or a condition. Otherwise empty.
- status: done only if the conversation shows that it really happened.
- next_step: the next thing Purti should do for it: whom to phone and why, what to search, or \
what to ask the elder. If one way failed, the next way to try. Never something for the elder to \
arrange alone. Empty if it is done or dropped.

Leave out small talk and questions that Purti has already answered. The list is often empty or \
has one task."""


async def update_tasks(call: Call, settings: Settings) -> None:
    """Bring the list up to date. On any problem, keep the old one."""
    seen = len(call.journal)
    messages = [
        {"role": "system", "content": _PROMPT},
        {"role": "user", "content": "\n".join(call.journal[-60:])},
    ]
    try:
        async with asyncio.timeout(_SECONDS):
            found = await chat_json(settings, messages, _Tasks)
    except Exception as error:
        logger.warning("Could not update the task list: %s", type(error).__name__)
        return
    if seen >= call.tasks_seen:  # A newer update may have finished first.
        call.tasks, call.tasks_seen = _as_text(found.tasks), seen


def _as_text(tasks: list[_Task]) -> str:
    if not any(task.status in _OPEN for task in tasks):
        return ""
    lines = []
    for number, task in enumerate((t for t in tasks if t.status in _OPEN), start=1):
        line = f"{number}. {task.wanted} ({task.status.replace('_', ' ')}). Details: {task.details}"
        line += f". Only after: {task.only_after}" if task.only_after.strip() else ""
        lines.append(f"{line}. Next step: {task.next_step}")
    if closed := [task.wanted for task in tasks if task.status not in _OPEN]:
        lines.append(f"Closed, so do not bring up again yourself: {'; '.join(closed)}")
    return "\n".join(lines)
