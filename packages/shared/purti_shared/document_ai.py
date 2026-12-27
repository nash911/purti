"""Reads PDFs and photos with Sarvam Document AI.

Called directly, because the SDK version that the voice pipeline needs does not include it yet.
"""

import asyncio

import httpx

from .config import Settings
from .web_text import text_of

_URL = "https://api.sarvam.ai/doc-ai/v1/job"
_SECONDS = 60
_POLL_SECONDS = 1
_READ = ("completed", "partially_completed")
_FINISHED = (*_READ, "failed", "rejected")

# How each kind of file begins. The type that a browser or website claims can be wrong.
_KINDS = ((b"%PDF-", "pdf", "application/pdf"), (b"\x89PNG\r\n", "png", "image/png"))
_JPEG = (b"\xff\xd8\xff", "jpg", "image/jpeg")


class UnreadableDocument(Exception):
    """The message can be shown to the person who sent the document."""


def kind_of(data: bytes) -> tuple[str, str] | None:
    """The file ending and media type, if this is a kind of document that can be read."""
    for start, ending, media_type in (*_KINDS, _JPEG):
        if data.startswith(start):
            return ending, media_type
    return None


async def read_document(settings: Settings, data: bytes) -> str:
    """Return the words of a PDF, PNG or JPEG, in reading order."""
    kind = kind_of(data)
    if kind is None:
        raise UnreadableDocument("Please choose a PDF, PNG or JPG file.")
    if settings.sarvam_api_key is None:
        raise RuntimeError("SARVAM_API_KEY is not set")
    ending, media_type = kind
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
    blocks = [
        block["text"]
        for document in found["documents"]
        for page in document.get("pages") or []
        for block in sorted(page.get("blocks") or [], key=lambda one: one["reading_order"])
        if block.get("text")
    ]
    return text_of("\n".join(blocks))
