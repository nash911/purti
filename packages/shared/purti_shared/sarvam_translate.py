"""Translation with Sarvam Translate or Mayura."""

import asyncio
import re

from .config import Settings
from .models import Language
from .sarvam_speech import sarvam_client

_MAX_CHARS = {"sarvam-translate:v1": 2000, "mayura:v1": 1000}
# After sentence punctuation (including the Devanagari danda) or a line break.
_SENTENCE_BREAK = re.compile(r"(?<=[.!?।])\s+|\n+")


async def translate(
    settings: Settings, text: str, target: Language, source: Language = "en-IN"
) -> str:
    client = sarvam_client(settings)
    model = settings.sarvam_translate_model
    results = await asyncio.gather(
        *(
            client.text.translate(
                input=chunk,
                source_language_code=source,
                target_language_code=target,
                model=model,
            )
            for chunk in split_text(text, _MAX_CHARS[model])
        )
    )
    return "\n".join(result.translated_text for result in results)


def split_text(text: str, limit: int) -> list[str]:
    """Split at sentence ends into chunks of at most `limit` characters."""
    chunks: list[str] = []
    current = ""
    for sentence in filter(None, (part.strip() for part in _SENTENCE_BREAK.split(text))):
        while len(sentence) > limit:  # One huge sentence: break at a space if there is one.
            if current:
                chunks.append(current)
                current = ""
            cut = sentence.rfind(" ", 1, limit + 1)
            cut = cut if cut > 0 else limit
            chunks.append(sentence[:cut])
            sentence = sentence[cut:].strip()
        if current and len(current) + 1 + len(sentence) > limit:
            chunks.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    return [*chunks, current] if current else chunks
