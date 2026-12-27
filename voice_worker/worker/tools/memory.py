"""Lets the agent remember, look back and forget."""

import asyncio
import re

from ..state import Call
from .registry import Result, Tool

NOTE_KINDS = [
    "name",
    "fact",
    "preference",
    "question_answer",
    "task",
    "relationship",
    "health",
    "other",
]

_WORDS_IN_A_NAME = 5
_NOT_ONLY_A_NAME = re.compile(r"\b(?:name|is|called|elder)\b", re.I)


def memory_tools(call: Call) -> list[Tool]:
    """Empty for callers with a hidden number, since there is nobody to remember."""
    if call.elder_id is None:
        return []
    store, elder = call.store, {"elder_id": call.elder_id}

    async def remember(content: str, kind: str, elder_agreed: bool = False) -> Result:
        if kind == "health" and not (elder_agreed and call.agreed_to_last_question()):
            return {
                "error": "Not saved. Health details need permission first. Ask in one sentence "
                "if you may remember this, and say they can ask you to forget it any time."
            }
        if kind == "name":
            # This becomes how Purti addresses them, and what places are told.
            if len(content.split()) > _WORDS_IN_A_NAME or _NOT_ONLY_A_NAME.search(content):
                return {"error": "Not saved. Give only the name itself, without other words."}
            await store.update("elders", {"id": call.elder_id}, {"full_name": content[:80]})
            return {"saved": True, "advice": "Use this name from now on, and go on helping."}
        note = {**elder, "kind": kind, "content": content, "source_call_id": call.id}
        await store.insert("memory_notes", note)
        call.record("memory_written", "agent", payload={"kind": kind})
        return {"saved": True}

    async def look_back() -> Result:
        notes, calls = await asyncio.gather(
            store.fetch("memory_notes", elder, order_by="created_at", desc=True, limit=50),
            store.fetch("calls", elder, order_by="started_at", desc=True, limit=20),
        )
        return {
            "notes": [note["content"] for note in notes.rows],
            "earlier_calls": [
                {"date": str(row.get("started_at"))[:10], "summary": row["summary"]}
                for row in calls.rows
                if row.get("summary") and row.get("channel") != "outbound_third_party"
            ],
            "phone_calls_you_made": [
                {
                    "date": str(row.get("started_at"))[:10],
                    "to": row.get("outbound_target_label"),
                    "outcome": row["summary"],
                }
                for row in calls.rows
                if row.get("summary") and row.get("channel") == "outbound_third_party"
            ],
        }

    async def forget_everything() -> Result:
        call.forget = True
        call.transcript.clear()
        call.journal.clear()
        call.tasks = ""
        await call.finish_saving()
        calls = await store.fetch("calls", elder)
        for row in calls.rows:
            for table in ("call_events", "tool_calls", "emergency_flags"):
                await store.delete(table, {"call_id": row["id"]})
        await store.update(
            "calls", elder, {"transcript": [], "summary": None, "tasks_completed": []}
        )
        for table in ("memory_notes", "documents", "family_contacts"):
            await store.delete(table, elder)
        await store.update(
            "elders",
            {"id": call.elder_id},
            {"full_name": "", "city": None, "medications": [], "notes": None},
        )
        return {"forgotten": True, "advice": "Confirm it warmly, and stop using what you knew."}

    return [
        Tool(
            name="remember",
            description="Save something useful for later calls, such as a name, a preference, or "
            "something they are waiting for. If they tell you their name or correct it, save "
            "only the name, as kind name. Anything about health, medicine or doctors is kind "
            "health, and needs the elder's permission first.",
            run=remember,
            parameters={
                "content": {
                    "type": "string",
                    "description": "One short sentence in "
                    "English. For kind name, only the name itself.",
                },
                "kind": {"type": "string", "enum": NOTE_KINDS},
                "elder_agreed": {
                    "type": "boolean",
                    "description": "For health: whether they said yes when you asked permission",
                },
            },
            optional=("elder_agreed",),
            private=True,
        ),
        Tool(
            name="look_back",
            description="Look through everything remembered from earlier calls, including the "
            "phone calls you made for them, when the elder "
            "refers to something you do not see in what you already know.",
            run=look_back,
            private=True,
        ),
        Tool(
            name="forget_everything",
            description="Delete everything remembered about the elder. Use it as soon as they ask "
            "you to forget them or delete their data.",
            run=forget_everything,
            private=True,
        ),
    ]
