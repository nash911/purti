"""Finds printed words that Document AI missed, from the text inside a digital PDF.

Reading a crowded form, it sometimes leaves out a label, and then a date of birth looks like any
other date. Scans have no text inside, and some Indian fonts give nonsense, so this only ever adds.
"""

import io
import logging
import re

logger = logging.getLogger(__name__)

_MOST_PAGES = 20
_SHORTEST = 4  # Letters. Shorter pieces are mostly page numbers and marks.
_MOST_MISSING = 0.3  # With more than this, the text inside is probably not what is printed.


def missed_by(text: str, pdf: bytes) -> str:
    """The pages that have words which `text` lacks, with their numbers, laid out as printed."""
    # Only the voice worker has this package, and only it reads documents.
    from pypdf import PdfReader

    try:
        pages = [
            page.extract_text(extraction_mode="layout")
            for page in PdfReader(io.BytesIO(pdf)).pages[:_MOST_PAGES]
        ]
    except Exception as error:  # Damaged files fail in many ways.
        logger.warning("Could not look inside a PDF: %s", type(error).__name__)
        return ""
    have = _letters(text)
    printed = missing = 0
    incomplete = []
    for number, page in enumerate(pages, start=1):
        pieces = [_letters(piece) for piece in re.split(r"\s{2,}|\n", page)]
        pieces = [piece for piece in pieces if len(piece) >= _SHORTEST]
        gone = [piece for piece in pieces if piece not in have]
        printed, missing = printed + len(pieces), missing + len(gone)
        if gone:
            words = re.sub(r"\n\s*\n+", "\n", re.sub(r" {4,}", "    ", page)).strip()
            incomplete.append(f"[Page {number}]\n{words}")
    if not incomplete or missing > _MOST_MISSING * printed:
        return ""
    return "\n\n".join(incomplete)


def _letters(text: str) -> str:
    return "".join(char for char in text.lower() if char.isalnum())
