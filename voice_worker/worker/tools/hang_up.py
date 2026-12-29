"""Lets Purti end its own call with the elder, who may not manage to press a button."""

from purti_shared.config import Settings

from ..checks import before_hanging_up
from ..language import GOODBYE
from ..outbound import OutboundCalls
from ..state import Call
from .registry import Result, Tool

# Labels the model is good at choosing. The code decides which of them end the call.
_ENDS = ("they_asked_to_hang_up", "they_said_goodbye")
_TIMES_TO_REFUSE = 2  # The check can be wrong, and the elder must be able to leave.
_GOES_ON = ("they_only_said_thanks_or_ok", "they_want_another_call_stopped", "my_own_idea")


def hang_up_tool(call: Call, settings: Settings, outbound: OutboundCalls) -> Tool:
    async def hang_up(elders_words: str, why: str) -> Result:
        if why == "they_want_another_call_stopped":
            return {"error": "Not ended. Use stop_phone_call for a call to another place."}
        if why not in _ENDS or not call.elder_said(elders_words, just_now=True):
            return {"error": "Not ended. They have not asked to stop talking, so reply to them."}
        # Hanging up is the last thing Purti does, so what they asked for must be done by now.
        doubt = ("hang up now", call.last_heard)
        problem = ""
        if call.doubted[doubt] < _TIMES_TO_REFUSE:
            problem = await before_hanging_up(settings, call.latest_words())
        if problem == "stay" and not call.doubted[doubt]:
            call.doubted[doubt] += 1
            return {
                "error": "Not ended. They want to stop what you were doing or talking about, not "
                "this call. Say in a few words that you leave it, and stay on the line."
            }
        if problem == "forget" and not call.forget:
            call.doubted[doubt] += 1
            return {
                "error": "Not ended yet. They asked you to forget them, and nothing has been "
                "deleted. Use forget_everything first. Then hang up only if they asked for that "
                "too, or said goodbye."
            }
        asked = ("hang up", 0.0)
        if outbound.busy(call) and not call.doubted[asked]:
            call.doubted[asked] += 1
            return {
                "error": "Not ended yet. You are still arranging something by phone for them, and "
                "it stops if you hang up. Say so in one short sentence, and ask if they want to "
                "wait. If they still want to go, use this again."
            }
        return {"done": True}

    return Tool(
        name="hang_up",
        description="End this call with the elder. Use it as soon as they ask you to hang up, cut "
        "the call or stop, or say goodbye. It says goodbye for you. Nothing else ends the call, so "
        "never say that you are hanging up without using it.",
        run=hang_up,
        parameters={
            "elders_words": {
                "type": "string",
                "description": "The words in their latest message that show it, copied exactly",
            },
            "why": {
                "type": "string",
                "enum": [*_ENDS, *_GOES_ON],
                "description": "Choose the one that is really true.",
            },
        },
        ends_call=True,
        then_say=GOODBYE,
    )
