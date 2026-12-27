"""Lets the agent phone a clinic, shop or office on the elder's behalf."""

import re
import time

from purti_shared.documents import LANGUAGE_NAMES

from ..outbound import Errand, OutboundCalls
from ..state import Call
from .registry import Result, Tool

# Labels the model is good at choosing. The code decides what each of them allows.
_CHOSEN = (
    "elder_asked_for_it",
    "elder_agreed_to_it",
    "elder_wants_any_nearby_one",
    "i_picked_it_myself",
)
_MEANT_FOR = ("answer_or_wish_for_the_place", "only_thanks", "elder_is_talking_to_purti")

_CAN_BE_TRUE = ("yes", "impossible_or_a_joke")
_PHONE_NUMBER = re.compile(r"(?:phone|mobile|contact)\D{0,30}(\+?\d[\d -]{4,}\d)", re.I)


def _odd_phone_number(message: str) -> str:
    """Models count digits badly, and speech recognition loses some."""
    for found in _PHONE_NUMBER.findall(message):
        digits = re.sub(r"\D", "", found)
        local = re.sub(r"^(?:91(?=\d{10}$)|0+)", "", digits)
        if not found.startswith("+") and len(local) not in (8, 10):
            return f"The phone number has {len(digits)} digits, but it should have 10."
    return ""


def phone_call_tools(call: Call, outbound: OutboundCalls) -> list[Tool]:
    asked_at: float | None = None  # When Purti was told to let the elder choose.
    # What was already pointed out, and after which words of the elder. The model may be right after
    # all, so it is only made to think again.
    raised: set[tuple[str, float]] = set()
    doubted = False

    def first_time(kind: str) -> bool:
        new = (kind, call.last_heard) not in raised
        raised.add((kind, call.last_heard))
        return new

    async def make_phone_call(
        elders_words: str,
        who: str,
        place_choice: str,
        goal: str,
        speak: str,
        call_back: bool,
        background: str = "",
    ) -> Result:
        nonlocal asked_at
        # In a long call the model may go back to an old wish instead of hearing the new one.
        stale = not call.news_came and not call.elder_said(elders_words, just_now=True)
        if stale and first_time("call"):
            return {
                "error": "Not called yet. The elder's latest words were: "
                f'"{call.latest_words()}" If these ask for this call, agree to it or answer your '
                "question about it, call again. If they are about something else, reply to that "
                "and do not call."
            }
        if (problem := _odd_phone_number(f"{goal} {background}")) and first_time("number"):
            return {"error": f"Not called yet. {problem} Ask the elder to say it again slowly."}
        # If the elder has spoken since then, they have had their say.
        had_their_say = asked_at is not None and call.last_heard > asked_at
        if place_choice == "i_picked_it_myself" and not call_back and not had_their_say:
            asked_at = time.monotonic()
            return {
                "error": f"Not called yet. The elder has not chosen {who}. Say in one short "
                "sentence that you found it, and ask if you should call there."
            }
        return await outbound.start(call, Errand(who, goal, speak, background, call_back))

    async def tell_phone_call(
        elders_words: str, message: str, meant_for: str, can_be_true: str
    ) -> Result:
        nonlocal doubted
        if meant_for == "elder_is_talking_to_purti":
            return {
                "error": "Not passed on, because the elder was speaking to you. Reply to them "
                "yourself. If the place is still waiting for an answer, then ask for it again."
            }
        if not call.elder_said(elders_words) and first_time("tell"):
            return {
                "error": "Not passed on. The elder has not said this on this call. What you "
                "remember from earlier may be out of date or was a joke, so ask them now. If they "
                "did say it, try again with their exact words."
            }
        if can_be_true == "impossible_or_a_joke":
            again, doubted = doubted, True
            if again:
                return {
                    "error": "Not passed on. Leave out that detail, and tell the place that you "
                    "do not have it."
                }
            return {
                "error": "Not passed on, because it cannot be true. It was a joke or was misheard. "
                "Say so lightly, and ask the elder for the real answer."
            }
        if (problem := _odd_phone_number(message)) and first_time("number"):
            return {"error": f"Not passed on. {problem} Ask the elder to say it again slowly."}
        return await outbound.tell(call, message, meant_for == "only_thanks")

    async def stop_phone_call() -> Result:
        return outbound.stop(call)

    tell = Tool(
        name="tell_phone_call",
        description="Pass something to the place you are on the phone with, or phoned last: the "
        "elder's answer to their question, or anything the elder wants to add, ask or confirm. "
        "If that call has ended, this phones them back.",
        run=tell_phone_call,
        parameters={
            "elders_words": {
                "type": "string",
                "description": "The two to six words of the elder on this call that say this most "
                "clearly, copied exactly as they stand, in the same language",
            },
            "message": {
                "type": "string",
                "description": "What the elder decided or wants to know, complete and in English. "
                "Only what they said, with everything the place asked for that you already know.",
            },
            "meant_for": {
                "type": "string",
                "enum": list(_MEANT_FOR),
                "description": "What the elder's latest words really were. A question, joke or "
                "remark addressed to you is elder_is_talking_to_purti.",
            },
            "can_be_true": {
                "type": "string",
                "enum": list(_CAN_BE_TRUE),
                "description": "Whether this can be true of a real person, taken literally. An "
                "impossible age, date or number is impossible_or_a_joke.",
            },
        },
    )
    stop = Tool(
        name="stop_phone_call",
        description="End the phone call you are making, and any that is due next, because the "
        "elder does not want it or that place any more.",
        run=stop_phone_call,
    )
    make = Tool(
        name="make_phone_call",
        description="Phone a hospital, shop, office or helpline to get something done or find "
        "something out for the elder. You do not need a phone number: the system looks after "
        "that. If the elder asked for the call, use this straight away. If it is your own idea, "
        "ask them first. If you are still on another call, this one follows by itself.",
        run=make_phone_call,
        parameters={
            "elders_words": {
                "type": "string",
                "description": "The two to six words in the elder's latest message that ask for "
                "this call, agree to it, or answer your question about it, copied exactly as they "
                "stand. After an [Update], the words from earlier that this call is for.",
            },
            "who": {
                "type": "string",
                "description": "Who to call, e.g. City Hospital reception. "
                "Use the same name as before for the same place.",
            },
            "place_choice": {
                "type": "string",
                "enum": list(_CHOSEN),
                "description": "How this place was chosen. elder_asked_for_it if they named "
                "it or described it, even if you found its full name. If they only want some place "
                "of a kind, such as a shop nearby, choose elder_wants_any_nearby_one and describe "
                "it that way in who. A particular company that only "
                "you came up with is i_picked_it_myself until the elder has agreed to it.",
            },
            "goal": {
                "type": "string",
                "description": "What the elder wants to find out, and what they are trying to do "
                "if they said so. Give every detail they mentioned, such as the date, "
                "and add none that they did not.",
            },
            "speak": {
                "type": "string",
                "enum": list(LANGUAGE_NAMES),
                "description": "The language they are most likely to speak there",
            },
            "call_back": {
                "type": "boolean",
                "description": "true only to phone the very same place that you phoned before. "
                "false for a new or a different place, even of the same kind.",
            },
            "background": {
                "type": "string",
                "description": "Anything already known that helps the call, such as what an "
                "earlier call found out. Include health details only if the call needs them.",
            },
        },
        optional=("background",),
    )
    return [make, tell, stop]
