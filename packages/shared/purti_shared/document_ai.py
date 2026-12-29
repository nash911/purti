"""Reads PDFs and photos with Sarvam Document AI.

Called directly, because the SDK version that the voice pipeline needs does not include it yet.
"""

import asyncio

import httpx

from .config import Settings
from .pdf_layout import missed_by
from .web_text import text_of

_URL = "https://api.sarvam.ai/doc-ai/v1/job"
_SECONDS = 60
_POLL_SECONDS = 1
AS_PRINTED = (
    "[Some pages again, laid out as printed, because words were missed above. A value stands "
    "below or beside its label. Ticks are only shown above.]"
)
PAGE_BREAK = "\f"
_READ = ("completed", "partially_completed")
_FINISHED = (*_READ, "failed", "rejected")

_START_OF_A_PDF = b"%PDF-"
_BEFORE_A_PDF = 1024  # Other bytes can come first, and PDF readers allow this many.

# How each kind of file begins. The type that a browser or website claims can be wrong.
_KINDS = ((b"\x89PNG\r\n", "png", "image/png"),)
_JPEG = (b"\xff\xd8\xff", "jpg", "image/jpeg")


class UnreadableDocument(Exception):
    """The message can be shown to the person who sent the document."""


def kind_of(data: bytes) -> tuple[str, str] | None:
    """The file ending and media type, if this is a kind of document that can be read."""
    for start, ending, media_type in (*_KINDS, _JPEG):
        if data.startswith(start):
            return ending, media_type
    if _START_OF_A_PDF in data[:_BEFORE_A_PDF]:
        return "pdf", "application/pdf"
    return None


def _is_print_mark(block: dict) -> bool:
    """Page numbers and codes in the margin. One was taken for an application number."""
    margin = block.get("layout_tag") in ("sidebar", "page-number", "header", "footer")
    return margin and not any(char.isalpha() for char in block["text"])


async def read_document(settings: Settings, data: bytes) -> str:
    """Return the words of a PDF, PNG or JPEG, in reading order."""
    kind = kind_of(data)
    if kind is None:
        raise UnreadableDocument("Please choose a PDF, PNG or JPG file.")
    if settings.sarvam_api_key is None:
        raise RuntimeError("SARVAM_API_KEY is not set")
    ending, media_type = kind
    if ending == "pdf":
        data = data[data.index(_START_OF_A_PDF) :]
    headers = {"api-subscription-key": settings.sarvam_api_key.get_secret_value()}
    async with asyncio.timeout(_SECONDS), httpx.AsyncClient(headers=headers, timeout=30) as client:
        started = await client.post(
            f"{_URL}/parse",
            files={"file": (f"notice.{ending}", data, media_type)},
            data={"output_format": "md"},
        )
        if started.status_code in (400, 413, 422):  # Such as damaged, locked or over 20 pages.
            raise UnreadableDocument("This file could not be read. It may be damaged or too long.")
        job = f"{_URL}/{started.raise_for_status().json()['job_id']}"
        while True:
            status = (await client.get(f"{job}/status")).raise_for_status().json()["status"]
            if status in _FINISHED:
                break
            await asyncio.sleep(_POLL_SECONDS)
        if status not in _READ:
            raise UnreadableDocument("This file could not be read. Please try a clearer copy.")
        found = (await client.get(f"{job}/results")).raise_for_status().json()
    pages = [
        "\n".join(
            block["text"]
            for block in sorted(page.get("blocks") or [], key=lambda one: one["reading_order"])
            if block.get("text") and not _is_print_mark(block)
        )
        for document in found["documents"]
        for page in document.get("pages") or []
    ]
    text = PAGE_BREAK.join(text_of(page) for page in pages)
    if ending == "pdf" and (missed := await asyncio.to_thread(missed_by, text, data)):
        text += f"\n\n{AS_PRINTED}\n{missed}"
    return text
