"""Explains notices that a visitor shares on the page, which stands in for their email inbox."""

import asyncio
import base64
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from purti_shared.config import Settings
from purti_shared.document_ai import UnreadableDocument, kind_of, read_document
from purti_shared.documents import Explanation, explain_notice
from purti_shared.forms import Box, read_form
from purti_shared.models import CallEvent, Language
from purti_shared.sarvam_speech import synthesize
from purti_shared.web_text import text_of

from .form_filling import FormGuide, on_the_page
from .language import language_of
from .memory import visitor_elder, with_summary
from .state import Call
from .visitors import calls_shown_to, visitor_of
from .web_pages import MAX_BYTES, fetch_page

logger = logging.getLogger(__name__)
router = APIRouter()

Source = Literal["upload", "url", "sample"]
_MOST_PER_VISITOR = 15  # In an hour.
_MOST_IN_ALL = 200
_SHORTEST_NOTICE = 40


def _count(request: Request, session_id: str) -> None:
    """Reading notices costs money, so cap how often one visitor and everyone together can."""
    limits = {session_id: _MOST_PER_VISITOR, "": _MOST_IN_ALL}
    if not request.app.state.notice_limits.allow(limits):
        raise HTTPException(429, "That is a lot of notices. Please try again in an hour.")


class Link(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(max_length=2000)


@router.post("/visitors/{session_id}/notices")
async def share_file(
    request: Request,
    session_id: str,
    language: Language = "kn-IN",
    source: Literal["upload", "sample"] = "upload",
) -> dict[str, Any]:
    """The file itself is the body of the request."""
    visitor_of(request, session_id)
    _count(request, session_id)
    data = bytearray()
    async for part in request.stream():
        data += part
        if len(data) > MAX_BYTES:
            raise HTTPException(413, "That file is too large. The limit is 10 MB.")
    return await _explain(request, session_id, source, bytes(data), "", language)


@router.post("/visitors/{session_id}/notices/link")
async def share_link(
    request: Request, session_id: str, link: Link, language: Language = "kn-IN"
) -> dict[str, Any]:
    visitor_of(request, session_id)
    _count(request, session_id)
    try:
        data, media_type = await fetch_page(link.url)
    except UnreadableDocument as problem:
        raise HTTPException(422, str(problem)) from None
    return await _explain(request, session_id, "url", data, media_type, language)


async def _explain(
    request: Request, session_id: str, source: Source, data: bytes, media_type: str, language: str
) -> dict[str, Any]:
    state = request.app.state
    elder_id = visitor_of(request, session_id)
    call = next(iter(calls_shown_to(state, session_id)), None)
    if call:
        language = call.language
    _show(state, session_id, call, "document_received", None, {"source": source})
    # Reading takes a while, and Purti should not say meanwhile that nothing has come.
    waiting = calls_shown_to(state, session_id)
    for one in waiting:
        one.papers_arriving += 1
        one.journal.append("[They are sharing a notice on the page. It is being read.]")
    read = False
    try:
        text = await _words_in(state.settings, data, media_type)
        written_in = language_of(text) or "en-IN"
        (found, translation), boxes = await asyncio.gather(
            explain_notice(state.settings, text, language, written_in),
            read_boxes(state.settings, text),
        )
        read = True
    except UnreadableDocument as problem:
        raise HTTPException(422, str(problem)) from None
    except Exception as error:
        # Log the type only: details can contain the notice.
        logger.error("Could not explain a notice: %s", type(error).__name__)
        raise HTTPException(
            502, "The notice could not be read just now. Please try again."
        ) from None
    finally:
        for one in waiting:
            one.papers_arriving -= 1
            if not read:
                one.save(_tell(one, _NOT_READ))
    # Purti knows it from here on, even in the middle of a conversation.
    call = next((one for one in calls_shown_to(state, session_id) if one.notify), None)
    if call:
        call.papers.insert(0, with_summary(found.action_required, text))
        call.form = FormGuide(boxes) if boxes else None
        call.show("form", on_the_page(call.form))
        call.paper_news, call.paper_news_given = _news(found, bool(boxes)), False
        call.journal.append(f"[They shared a notice on the page. {found.plain_summary}]")
    if call is None or not call.forget:
        await visitor_elder(state.store, state.settings, session_id)
        await state.store.insert(
            "documents",
            {
                "elder_id": elder_id,
                "call_id": call.id if call else None,
                "source": source,
                "raw_text": text,
                "translated_text": translation,
                "plain_summary": found.plain_summary,
                "action_required": found.action_required,
                "deadline_text": found.deadline,
                "target_language": language,
                "status": "explained",
                "created_at": datetime.now(UTC).isoformat(),
            },
        )
    details = {"original": text, "translation": translation} | found.model_dump()
    _show(state, session_id, call, "translation", found.plain_summary, details, language)
    if call:
        # They may ask about it before there is a pause. Then they have been told already.
        call.save(_tell(call, call.paper_news, lambda: bool(call.paper_news)))
    return {
        "language": language,
        "on_call": call is not None,
        "audio": None if call else await _spoken(state.settings, found, language),
    } | details


_NOT_READ = (
    "The elder shared a document on the page, but it could not be read. Tell them so in one short "
    "sentence, and ask for a clearer copy, or for them to read it to you."
)


async def read_boxes(settings: Settings, text: str) -> list[Box]:
    """Purti can still talk about a form that could not be taken apart."""
    try:
        return await read_form(settings, text)
    except Exception as error:
        logger.warning("Could not read the boxes of a form: %s", type(error).__name__)
        return []


def _news(found: Explanation, is_form: bool = False) -> str:
    if is_form:
        return (
            "The document that the elder shared on the page has now been read. It is an empty "
            f"form. What it is: {found.plain_summary} "
            f"By when: {found.deadline or 'it gives no date'}. "
            "Tell them in one short sentence what it is, and offer to go through it together, one "
            "box at a time. Do not list what is in it."
        )
    return (
        "The document that the elder shared on the page has now been read. All its words are in "
        f"your notes. What it is: {found.plain_summary} What is left to do: "
        f"{found.action_required} By when: {found.deadline or 'it gives no date'}. "
        f"If ignored: {found.if_ignored or 'it does not say'}. Tell them in two short sentences "
        "what it is, and what is left to do and by when, if anything. Then help them with it."
    )


async def _tell(call: Call, news: str, still_true: Callable[[], bool] | None = None) -> None:
    if call.notify:
        await call.notify(news, still_true)


async def _words_in(settings, data: bytes, media_type: str) -> str:
    if kind_of(data) or not media_type:
        text = await read_document(settings, data)
    elif media_type in ("text/html", "application/xhtml+xml", "text/plain"):
        decoded = data.decode("utf-8", errors="replace")
        text = decoded if media_type == "text/plain" else text_of(decoded)
    else:
        raise UnreadableDocument("That link is not a web page, PDF or picture.")
    if len(text.strip()) < _SHORTEST_NOTICE:
        raise UnreadableDocument("There is not enough text to read. Please try a clearer copy.")
    return text


async def _spoken(settings, found: Explanation, language: Language) -> str | None:
    """The explanation read aloud, as a WAV file in base64. The page works without it too."""
    words = found.spoken or f"{found.plain_summary} {found.action_required}"
    try:
        sound = await synthesize(settings, words, language)
    except Exception as error:
        logger.warning("Could not read a notice aloud: %s", type(error).__name__)
        return None
    return base64.b64encode(sound).decode()


def _show(
    state: Any,
    session_id: str,
    call: Call | None,
    event_type: str,
    text: str | None,
    payload: dict[str, Any],
    language: str | None = None,
) -> None:
    if call:
        call.record(event_type, "system", text, language, payload)
        return
    # Outside a call this goes only to the page, so nothing is left behind when they ask Purti
    # to forget them.
    event = CallEvent(
        session_id=session_id,
        event_type=event_type,
        speaker="system",
        text=text,
        language=language,
        payload=payload,
    )
    state.panels.show(session_id, event.model_dump(mode="json"))
