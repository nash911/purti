"""Check that every Sarvam model Purti uses works with your key.

poetry run python scripts/smoke_sarvam.py
"""

import asyncio

from purti_shared.config import Settings
from purti_shared.llm import chat
from purti_shared.sarvam_speech import synthesize, transcribe_clip
from purti_shared.sarvam_translate import translate

SENTENCES = {
    "kn-IN": "ನನ್ನ ಪಿಂಚಣಿ ಪತ್ರ ಬಂದಿದೆ.",
    "hi-IN": "मेरा pension letter आया है, please समझाइए।",
    "en-IN": "What does encumbrance mean in this notice?",
}


async def check_language(settings: Settings, language, sentence: str) -> str:
    heard, detected = await transcribe_clip(
        settings, await synthesize(settings, sentence, language)
    )
    prompt = "Answer in one short sentence, in the user's language."
    reply = await chat(
        settings, [{"role": "system", "content": prompt}, {"role": "user", "content": sentence}]
    )
    return f"{language}\n  said:  {sentence}\n  heard: {heard} ({detected})\n  reply: {reply}"


async def main() -> None:
    settings = Settings()
    notice = "Submit your life certificate before 31 January. Otherwise your pension will stop."
    results = await asyncio.gather(
        *(check_language(settings, language, text) for language, text in SENTENCES.items()),
        translate(settings, notice, "kn-IN"),
    )
    print("\n".join(results[:-1]))
    print(f"translation\n  {results[-1]}")


if __name__ == "__main__":
    asyncio.run(main())
