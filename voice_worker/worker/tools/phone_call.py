"""Lets the agent phone a clinic, shop or office on the elder's behalf."""

import re
import time

from purti_shared.config import Settings
from purti_shared.documents import LANGUAGE_NAMES

from ..checks import prepare_call
from ..outbound import Errand, OutboundCalls, same_place
from ..state import Call, secret_in, was_said
from .registry import Result, Tool

# Labels the model is good at choosing. The code decides what each of them allows.
_CHOSEN = (
    "elder_asked_for_it",
    "elder_agreed_to_it",
    "elder_wants_any_nearby_one",
    "i_picked_it_myself",
)
_ABOUT = (
    "their_work_or_service",
    "a_personal_chat_or_message",
    "unknown_because_they_gave_only_digits",
)
_DIALLED = re.compile(r"\d[\d -]{5,}\d")
_MEANT_FOR = ("answer_or_wish_for_the_place", "only_thanks", "elder_is_talking_to_purti")

_KEEP_SECRET = (
    "No place may be told a {}. Leave it out completely and try again now. Then tell the elder "
    "never to say it to anyone."
)
_CAN_BE_TRUE = ("yes", "impossible_or_a_joke")
_PHONE_NUMBER = re.compile(r"(phone|mobile|contact)\D{0,30}(\+?\d[\d -]{4,}\d)", re.I)


def _odd_phone_number(message: str) -> str:
    """Models count digits badly, and speech recognition loses some."""
    for kind, found in _PHONE_NUMBER.findall(message):
        digits = re.sub(r"\D", "", found)
        local = re.sub(r"^(?:91(?=\d{10}$)|0+)", "", digits)
        # Only a landline can have 8 digits, without its area code.
        lengths = (10,) if kind.lower() == "mobile" else (8, 10)
        if not found.startswith("+") and len(local) not in lengths:
            return f"The phone number has {len(digits)} digits, but it should have 10."
    return ""


def _not_a_place(who: str, call_is_about: str) -> str:
    if call_is_about == _ABOUT[0] and not _DIALLED.search(who):
        return ""
    return (
        "Not called. You cannot make personal calls to family, friends or neighbours, or dial a "
        "number that someone gives you. Tell the elder so plainly in one short sentence, and do "
        "not ask for a name or number. If this was about someone's work, or the number of a "
        "business, phone them by their name or trade instead."
    )


def _ask_for(who: str, missing: list[str]) -> str:
    return (
        f"{who} will probably need this from the elder: {'; '.join(missing)}. Ask for all of it "
        "together now, in one or two short and simple sentences, and add nothing else. When they "
        "have answered, use make_phone_call at once, with their answers in goal. If they do not "
        "know something or do not want to say it, call without it and do not ask again."
    )


def _ask_first(who: str, unchosen: bool, missing: list[str]) -> str:
    steps = ["Not called yet."]
    if unchosen:
        steps.append(
            f"The elder has not chosen {who}. Say in one short sentence that you found it, and "
            "ask if you should call there."
        )
    if missing:
        steps.append(_ask_for(who, missing))
    return " ".join(steps)


def phone_call_tools(call: Call, outbound: OutboundCalls, settings: Settings) -> list[Tool]:
    asked_at: float | None = None  # When Purti was told to let the elder choose.
    # Places whose call was thought through, with what they will need that is known already.
    prepared: dict[str, list[str]] = {}
    asked_twice: set[str] = set()  # Never a third time.
    unanswered: tuple[float, list[str]] | None = None  # What the elder was asked, and when.
    # What was already pointed out, and after which words of the elder. The model may be right after
    # all, so it is only made to think again.
    raised: set[tuple[str, float]] = set()
    doubted = False

    def first_time(kind: str) -> bool:
        new = (kind, call.last_heard) not in raised
        raised.add((kind, call.last_heard))
        return new

    def cannot_help_the_ill() -> str:
        """In the demo no real doctor would answer. After a second look it may be something else."""
        if not (settings.demo and call.unwell and first_time("unwell")):
            return ""
        return (
            "Not called. They may be unwell, and in this demo version the call would only reach "
            "the developer, who is no doctor and cannot send help. Say so plainly, and ask them "
            "to call 112 themselves now, or their own doctor if it is not urgent, and to have "
            "someone come to them. Only if this call has nothing to do with their health, try "
            "again."
        )

    async def prepare(
        place: str, goal: str, background: str = "", again: bool = False
    ) -> list[str]:
        nonlocal unanswered
        missing, prepared[place] = await prepare_call(
            settings, call, place, goal, background, again
        )
        unanswered = (call.last_heard, missing) if missing else None
        call.call_planned = place, len(call.transcript)
        return missing

    async def prepare_phone_call(what_they_want: str, place: str, call_is_about: str) -> Result:
        if refusal := _not_a_place(place, call_is_about):
            return {"error": refusal}
        if refusal := cannot_help_the_ill():
            return {"error": refusal}
        # A call that is under way needs the elder's attention more than the next one does.
        missing = [] if outbound.busy(call) else await prepare(place, what_they_want)
        if missing:
            return {"ask_the_elder": missing, "advice": _ask_for(place, missing)}
        return {"ask_the_elder": [], "advice": "Nothing is missing. Use make_phone_call now."}

    async def make_phone_call(
        elders_words: str,
        who: str,
        call_is_about: str,
        place_choice: str,
        goal: str,
        speak: str,
        call_back: bool,
        background: str = "",
    ) -> Result:
        nonlocal asked_at, unanswered
        if refusal := _not_a_place(who, call_is_about):
            return {"error": refusal}
        if refusal := cannot_help_the_ill():
            return {"error": refusal}
        # In a long call the model may go back to an old wish instead of hearing the new one.
        latest = call.latest_words()
        is_latest = call.elder_said(elders_words, just_now=True) or (
            was_said(latest, [elders_words]) if latest else False  # Together with earlier ones.
        )
        stale = not call.news_came and not is_latest
        if stale and first_time("call"):
            return {
                "error": "Not called yet. The elder's latest words were: "
                f'"{call.latest_words()}" If these ask for this call, agree to it or answer your '
                "question about it, call again. If they are about something else, reply to that "
                "and do not call."
            }
        if secret := secret_in(f"{who} {goal} {background}"):
            return {"error": f"Not called yet. {_KEEP_SECRET.format(secret)}"}
        if (problem := _odd_phone_number(f"{goal} {background}")) and first_time("number"):
            call.call_planned = who, len(call.transcript)  # Their next words are for this call.
            return {"error": f"Not called yet. {problem} Ask the elder to say it again slowly."}
        # If the elder has spoken since then, they have had their say.
        had_their_say = asked_at is not None and call.last_heard > asked_at
        unchosen = place_choice == "i_picked_it_myself" and not call_back and not had_their_say
        missing: list[str] = []
        place = next((name for name in prepared if same_place(name, who)), None)
        if place is None and call.is_planning_a_call and call.call_planned:
            place = call.call_planned[0]  # "A taxi company" may have a name by now.
        if place is None and not call_back and not outbound.busy(call):
            missing, place = await prepare(who, goal, background), who
        elif unanswered and call.last_heard <= unanswered[0]:
            missing = unanswered[1]
        elif unanswered and who not in asked_twice:
            # They often answer only a part, or with "from my home".
            missing, place = await prepare(who, goal, background, again=True), who
            asked_twice.add(who)
        # Under the name it has now, which may be a more exact one.
        known = prepared[who] = prepared.get(place or who, [])
        if unchosen or missing:
            asked_at = time.monotonic()
            call.call_planned = who, len(call.transcript)
            return {"error": _ask_first(who, unchosen, missing)}
        if known:
            background = f"{background}\nThey may ask for: {'; '.join(known)}".strip()
        unanswered = None
        call.call_planned = None
        result = await outbound.start(call, Errand(who, goal, speak, background, call_back))
        if "advice" in result:
            result["advice"] += outbound.demo_to_tell(call)
        return result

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
        if secret := secret_in(message):
            return {"error": f"Not passed on. {_KEEP_SECRET.format(secret)}"}
        if (problem := _odd_phone_number(message)) and first_time("number"):
            return {"error": f"Not passed on. {problem} Ask the elder to say it again slowly."}
        return await outbound.tell(call, message, meant_for == "only_thanks")

    async def stop_phone_call() -> Result:
        call.call_planned = None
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
    about_label = {
        "type": "string",
        "enum": list(_ABOUT),
        "description": "What the call is about. Asking a tailor, plumber, doctor or shop for "
        "something they do or sell is their_work_or_service, also if the elder knows them by name. "
        "Greeting or telling something to family, a friend or a neighbour is "
        "a_personal_chat_or_message.",
    }
    make = Tool(
        name="make_phone_call",
        description="Phone a hospital, shop, office or helpline to get something done or find "
        "something out for the elder. You do not need a phone number: the system looks after "
        "that. If the elder asked for the call, use this straight away after prepare_phone_call. "
        "If it is your own idea, ask them first. If you are still on another call, this one "
        "follows by itself.",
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
            "call_is_about": about_label,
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
                "earlier call found out, and every answer the elder gave for this. Include health "
                "details only if the call needs them.",
            },
        },
        optional=("background",),
        slow=True,
    )
    think_ahead = Tool(
        name="prepare_phone_call",
        description="Always the first step when the elder wants something booked, ordered, "
        "repaired, delivered or arranged, or a place phoned. Works out what that place will ask "
        "for, and tells you what to ask the elder, if anything. It needs no details, so use it at "
        "once instead of asking the elder something yourself. Then use make_phone_call.",
        run=prepare_phone_call,
        parameters={
            "what_they_want": {
                "type": "string",
                "description": "In English, with every detail they gave",
            },
            "place": {
                "type": "string",
                "description": "The place they named, or its kind, such as a taxi company",
            },
            "call_is_about": about_label,
        },
        slow=True,
    )
    return [think_ahead, make, tell, stop]
