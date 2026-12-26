"""Lets the agent phone a clinic, shop or office on the elder's behalf."""

from purti_shared.documents import LANGUAGE_NAMES

from ..outbound import Errand, OutboundCalls
from ..state import Call
from .registry import Result, Tool


def phone_call_tools(call: Call, outbound: OutboundCalls) -> list[Tool]:
    async def make_phone_call(
        who: str, goal: str, speak: str, call_back: bool, background: str = ""
    ) -> Result:
        return await outbound.start(call, Errand(who, goal, speak, background, call_back))

    async def tell_phone_call(message: str, only_thanks: bool = False) -> Result:
        return await outbound.tell(call, message, only_thanks)

    tell = Tool(
        name="tell_phone_call",
        description="Pass something to the place you are on the phone with, or phoned last: the "
        "elder's answer to their question, or anything the elder wants to add, ask or confirm. "
        "If that call has ended, this phones them back.",
        run=tell_phone_call,
        parameters={
            "message": {
                "type": "string",
                "description": "What the elder decided or wants to know, complete and in English. "
                "Only what they said, with everything the place asked for that you already know.",
            },
            "only_thanks": {
                "type": "boolean",
                "description": "true if it is only thanks or a goodbye, with nothing to act on",
            },
        },
        optional=("only_thanks",),
    )
    make = Tool(
        name="make_phone_call",
        description="Phone a hospital, shop, office or helpline to get something done or find "
        "something out for the elder. You do not need a phone number: the system looks after "
        "that. If the elder asked for the call, use this straight away. If it is your own idea, "
        "ask them first. If you are still on another call, this one follows by itself.",
        run=make_phone_call,
        parameters={
            "who": {
                "type": "string",
                "description": "Who to call, e.g. City Hospital reception. "
                "Use the same name as before for the same place.",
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
    return [make, tell]
