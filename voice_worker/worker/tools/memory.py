"""Lets the agent remember, look back and forget."""

import asyncio

from purti_shared.config import Settings

from ..checks import doubt_about_name, sounds_alike
from ..memory import as_name, count_forgotten, forget_elder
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


def memory_tools(call: Call, settings: Settings) -> list[Tool]:
    """Empty for callers with a hidden number, since there is nobody to remember."""
    if call.elder_id is None:
        return []
    store, elder = call.store, {"elder_id": call.elder_id}

    async def misheard(name: str) -> str:
        before = call.name_in_doubt
        if before and sounds_alike(name, before):
            return ""  # Heard the same way twice, so it is only an unusual name.
        doubt = await doubt_about_name(settings, name)
        if doubt == "no name":
            call.refuse_name(name)
            return (
                "That is not a name. Do not say it, and do not say that you will call them that. "
                "Go on helping them, and do not ask for their name."
            )
        if not doubt:
            return ""
        call.name_in_doubt = name
        if before:
            return "It is still unclear. Go on without a name, and do not ask for it again."
        return (
            f'"{name}" was probably misheard. Do not call them that. Say in one short sentence '
            "that you did not hear their name well, and ask them to say it once more, slowly. If "
            "they also asked for something, help with that first."
        )

    async def remember(content: str, kind: str, elder_agreed: bool = False) -> Result:
        if kind == "health" and not (elder_agreed and call.agreed_to_last_question()):
            return {
                "error": "Not saved. Health details need permission first. Ask in one sentence "
                "if you may remember this, and say they can ask you to forget it any time."
            }
        if kind == "name":
            if not (name := as_name(content)):
                return {"error": "Not saved. Give only the name itself, without other words."}
            if problem := await misheard(name):
                return {"error": f"Not saved. {problem}"}
            await store.update("elders", {"id": call.elder_id}, {"full_name": name})
            call.name = name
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
        asked_before, call.forget = call.forget, True
        call.name = ""
        # What they are asking for right now is still open, such as "and then hang up". It is only
        # kept in memory, until the call ends.
        latest = call.latest_words()
        call.transcript.clear()
        if latest:
            call.transcript.append({"role": "elder", "text": latest})
        call.journal.clear()
        call.papers.clear()
        call.form = None
        call.facts.clear()
        call.paper_news = ""
        call.tasks = ""
        await call.finish_saving()
        await forget_elder(store, call.elder_id, call.session_id)
        if not asked_before:
            await count_forgotten(store, "voice")
        if call.delete_recordings:
            await call.delete_recordings()
        return {
            "forgotten": True,
            "advice": "Tell them in words that it is deleted, and stop using what you knew. "
            "Hang up only if they also asked for that.",
        }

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
            silent=True,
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
