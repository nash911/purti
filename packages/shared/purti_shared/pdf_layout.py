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
# Document AI can take a page for a picture, and then it only describes it. The text inside the PDF
# is what is printed there, if the description names some of the same things.
_DESCRIBED = re.compile(r"\W*(?:The|This|An?) (?:\w+ ){0,3}(?:image|picture|photo|form)\b", re.I)
_FEWEST_NAMED = 0.1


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
    read = text.split("\f")
    printed = missing = 0
    incomplete = {}
    certain = set()
    for number, page in enumerate(pages, start=1):
        pieces = [_letters(piece) for piece in re.split(r"\s{2,}|\n", page)]
        pieces = [piece for piece in pieces if len(piece) >= _SHORTEST]
        own = read[number - 1] if len(read) == len(pages) else ""
        if _DESCRIBED.match(own):
            named = sum(piece in _letters(own) for piece in pieces)
            if named > _FEWEST_NAMED * len(pieces):
                certain.add(number)
        gone = [piece for piece in pieces if piece not in have]
        printed, missing = printed + len(pieces), missing + len(gone)
        if gone:
            words = re.sub(r"\n\s*\n+", "\n", re.sub(r" {4,}", "    ", page)).strip()
            incomplete[number] = f"[Page {number}]\n{words}"
    if missing > _MOST_MISSING * printed:
        incomplete = {number: page for number, page in incomplete.items() if number in certain}
    return "\n\n".join(incomplete.values())


def _letters(text: str) -> str:
    return "".join(char for char in text.lower() if char.isalnum())
