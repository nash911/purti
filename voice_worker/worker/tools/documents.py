"""Explains an official notice that the elder reads aloud."""

from datetime import UTC, datetime

from purti_shared.config import Settings
from purti_shared.documents import LANGUAGE_NAMES, explain_notice

from ..state import Call
from .registry import Result, Tool


def explain_document_tool(call: Call, settings: Settings) -> Tool:
    async def explain_document(document_text: str, explain_in: str) -> Result:
        if call.papers and not call.elder_said(document_text):
            return {
                "error": "They did not read this aloud. It was shared on the page, has been "
                "explained already, and is in your notes. Answer from its words there."
            }
        explanation, translation = await explain_notice(settings, document_text, explain_in)
        call.save(
            call.store.insert(
                "documents",
                {
                    "elder_id": call.elder_id,
                    "call_id": call.id,
                    "source": "read_aloud",
                    "raw_text": document_text,
                    "translated_text": translation,
                    "plain_summary": explanation.plain_summary,
                    "action_required": explanation.action_required,
                    "deadline_text": explanation.deadline,
                    "target_language": explain_in,
                    "status": "explained",
                    "created_at": datetime.now(UTC).isoformat(),
                },
            )
        )
        call.record(
            "translation",
            "agent",
            explanation.plain_summary,
            language=explain_in,
            payload={"original": document_text, "translation": translation}
            | explanation.model_dump(),
        )
        return explanation.model_dump() | {
            "advice": "Say what it asks for and by when, then offer to help do it."
        }

    return Tool(
        name="explain_document",
        description="Work out what an official letter, notice, bill or form asks for and by when. "
        "Use it only when the elder has finished reading one aloud, never for one shared on the "
        "page. If they are still reading, wait.",
        run=explain_document,
        parameters={
            "document_text": {
                "type": "string",
                "description": "Everything they read aloud, word for word, from all their messages",
            },
            "explain_in": {
                "type": "string",
                "enum": list(LANGUAGE_NAMES),
                "description": "The language the elder talks to you in, not the notice's language",
            },
        },
        slow=True,
    )
