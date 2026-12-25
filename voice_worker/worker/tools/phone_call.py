"""Lets the agent phone a clinic, shop or office on the elder's behalf."""

from purti_shared.documents import LANGUAGE_NAMES

from ..outbound import Errand, OutboundCalls
from ..state import Call
from .registry import Result, Tool


def phone_call_tool(call: Call, outbound: OutboundCalls) -> Tool:
    async def make_phone_call(
        who: str, question: str, speak: str, elder_agreed: bool = False
    ) -> Result:
        if not (elder_agreed and call.agreed_to_last_question()):
            return {"error": "Not called yet. First ask the elder if you should call them now."}
        return await outbound.start(call, Errand(who=who, question=question, language=speak))

    return Tool(
        name="make_phone_call",
        description="Phone a hospital, shop, office or helpline to ask something for the elder, "
        "when it is not online or needs confirming. You do not need a phone number: the system "
        "looks after that. Ask the elder first, and only call after they say yes.",
        run=make_phone_call,
        parameters={
            "who": {"type": "string", "description": "Who to call, e.g. City Hospital reception"},
            "question": {
                "type": "string",
                "description": "What the elder wants to know, in their words. Add no dates, names "
                "or details that they did not mention.",
            },
            "speak": {
                "type": "string",
                "enum": list(LANGUAGE_NAMES),
                "description": "The language they are most likely to speak there",
            },
            "elder_agreed": {
                "type": "boolean",
                "description": "Whether they said yes when you asked if you should call",
            },
        },
        optional=("elder_agreed",),
    )
