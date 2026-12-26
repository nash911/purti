"""Runs conversations: with an elder, and with the places Purti phones for them."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from pipecat.frames.frames import (
    FunctionCallResultProperties,
    InterruptionFrame,
    LLMMessagesAppendFrame,
    OutputDTMFFrame,
    OutputTransportMessageUrgentFrame,
    TTSSpeakFrame,
)
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.services.llm_service import FunctionCallParams
from pipecat.transports.base_transport import BaseTransport
from pipecat.workers.runner import WorkerRunner

from purti_shared.config import Settings
from purti_shared.documents import LANGUAGE_NAMES
from purti_shared.llm import chat
from purti_shared.models import EventType, Language, Speaker

from .agent import LiteLLMService
from .language import GREETINGS, ONE_MOMENT, PLEASE_HOLD, THANK_YOU_GOODBYE, TIME_IS_UP
from .memory import load_context, save_takeaways, write_greeting
from .outbound import Errand, OutboundCall, OutboundCalls
from .pipeline import AudioFormat, CallPipeline, build_pipeline
from .state import Call
from .tools.documents import explain_document_tool
from .tools.emergency import emergency_tool
from .tools.memory import memory_tools
from .tools.phone_call import phone_call_tools
from .tools.registry import Result, Tool, Toolbox
from .tools.web_search import web_search_tool

logger = logging.getLogger(__name__)

_PROMPTS = Path(__file__).parent / "prompts"
SYSTEM_PROMPT = (_PROMPTS / "system_prompt.md").read_text("utf-8")
OUTBOUND_PROMPT = (_PROMPTS / "outbound_prompt.md").read_text("utf-8")

_INDIA = ZoneInfo("Asia/Kolkata")
_QUIET_SECONDS = 0.5
_LONGEST_WAIT_FOR_QUIET = 30
# People answering a business call reply faster than an elder who is thinking.
_THIRD_PARTY_SILENCE_MS = 1000
# After this many answers, an errand should be wrapping up.
_ENOUGH_ANSWERS = 8
# Purti says that time is running out, then says goodbye, before the line is cut.
_WRAP_UP_SECONDS = 90
_GOODBYE_SECONDS = 25


@dataclass(frozen=True)
class Roles:
    """How each side of the conversation is labelled in the transcript and live panel."""

    other: Speaker
    heard: EventType
    said: EventType


ELDER = Roles("elder", "user_transcript", "agent_transcript")
THIRD_PARTY = Roles("third_party", "third_party_speech", "agent_to_third_party")

Starter = Callable[[CallPipeline], Awaitable[None]]


async def run_elder_call(
    call: Call,
    transport: BaseTransport,
    audio: AudioFormat,
    settings: Settings,
    outbound: OutboundCalls,
    llm: FrameProcessor | None = None,
) -> None:
    """Hold the conversation until the caller leaves. The `calls` row must already exist."""
    known = await load_context(call)
    toolbox = elder_toolbox(call, settings, outbound)
    greeting = asyncio.create_task(write_greeting(settings, known, call.language))

    clock: asyncio.Task | None = None

    async def greet(parts: CallPipeline) -> None:
        nonlocal clock
        clock = asyncio.create_task(_end_on_time(call, parts, settings.max_call_seconds))
        text = await greeting or GREETINGS[call.language]
        await parts.worker.queue_frame(TTSSpeakFrame(text))

    try:
        await _converse(
            call,
            transport,
            audio,
            settings,
            toolbox,
            llm or LiteLLMService(settings, elder_prompt(known, toolbox), lambda: reminder(call)),
            ELDER,
            greet,
        )
    finally:
        greeting.cancel()
        if clock:
            clock.cancel()
        outbound.end_all_for(call)
    await save_takeaways(call, settings, known)


async def _end_on_time(call: Call, parts: CallPipeline, seconds: int) -> None:
    """Close a very long call politely, instead of cutting it off in the middle of a sentence."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    await asyncio.sleep(max(0, seconds - _WRAP_UP_SECONDS))
    if call.notify:
        await call.notify(
            "This call must end in about a minute. Tell the elder in one short sentence, and "
            "say that they can call again. Do not start anything new."
        )
    # Giving the news waits for a pause, so count from the clock and not from here.
    await asyncio.sleep(max(0, end - _GOODBYE_SECONDS - loop.time()))
    await parts.worker.queue_frame(TTSSpeakFrame(TIME_IS_UP[call.language]))
    await parts.worker.stop_when_done()


def elder_toolbox(call: Call, settings: Settings, outbound: OutboundCalls) -> Toolbox:
    tools = [
        explain_document_tool(call, settings),
        *phone_call_tools(call, outbound),
        *memory_tools(call),
        emergency_tool(call),
    ]
    if settings.search_api_key:
        tools.insert(0, web_search_tool(settings))
    return Toolbox(call, tools)


def elder_prompt(known: str, toolbox: Toolbox) -> str:
    now = datetime.now(_INDIA)
    tomorrow = now + timedelta(days=1)
    today = f"It is {now:%A, %d %B %Y, %I:%M %p} in India. Tomorrow is {tomorrow:%A, %d %B}."
    parts = [
        SYSTEM_PROMPT,
        f"# Right now\n{today}",
    ]
    if "web_search" not in toolbox:
        parts.append("You cannot search the web at the moment. Offer to phone the place instead.")
    parts.append(f"# What you know about them\n{known or 'Nothing yet. This is a new caller.'}")
    return "\n\n".join(parts)


def reminder(call: Call) -> str:
    """What matters most for the next reply. Without it, the model often misses these."""
    language = LANGUAGE_NAMES[call.language]
    if call.language == "en-IN" and call.indian_language:
        home = LANGUAGE_NAMES[call.indian_language]
        reply = (
            f"Reply in English, unless they were reading something aloud: then reply in {home}. "
            f"To explain what they read, use explain_document with {call.indian_language}."
        )
    else:
        reply = f"Reply in {language}."
    return (
        f"{reply} If they may be in danger, unwell, or being cheated, use flag_emergency before "
        "you answer, once. Use a tool for facts. Keep it to three short sentences at most."
    )


async def run_outbound_call(
    outbound: OutboundCall,
    calls: OutboundCalls,
    transport: BaseTransport,
    audio: AudioFormat,
    settings: Settings,
    llm: FrameProcessor | None = None,
) -> None:
    """Talk to the place Purti has phoned, and report back what they said."""
    parent, errand = outbound.parent, outbound.errand
    call = Call(
        id=outbound.id,
        session_id=parent.session_id,
        language=errand.language,
        store=parent.store,
        elder_id=parent.elder_id,
    )
    outbound.line = call
    outbound.answered.set()
    call.record("outbound_connected", "system", errand.who)
    if llm is None:
        prompt = outbound_prompt(errand)
        llm = LiteLLMService(settings, prompt, lambda: outbound_reminder(call, outbound.on_hold))
    watcher: asyncio.Task | None = None

    async def speak_first(parts: CallPipeline) -> None:
        nonlocal watcher
        watcher = asyncio.create_task(_hang_up_when_asked(outbound, parts))
        opening = {"role": "user", "content": "[Update] They have answered. Start speaking."}
        await parts.worker.queue_frame(LLMMessagesAppendFrame([opening], run_llm=True))

    try:
        await _converse(
            call,
            transport,
            audio,
            settings,
            Toolbox(call, _outbound_tools(outbound, calls, call, transport)),
            llm,
            THIRD_PARTY,
            speak_first,
            silence_ms=_THIRD_PARTY_SILENCE_MS,
        )
    finally:
        if watcher:
            watcher.cancel()
        if not outbound.outcome.done():
            outbound.finish(await _outcome_from_transcript(call, outbound, settings))


def outbound_prompt(errand: Errand) -> str:
    return OUTBOUND_PROMPT.format(
        who=errand.who,
        goal=errand.goal,
        background=errand.background or "None",
        language=LANGUAGE_NAMES[errand.language],
        today=f"{datetime.now(_INDIA):%A, %d %B %Y}",
    )


def outbound_reminder(call: Call, on_hold: bool = False) -> str:
    """Keeps an errand between two mistakes: hanging up too early, and pestering a busy person."""
    speak = f"Speak {LANGUAGE_NAMES[call.language]}."
    if on_hold:
        return (
            f"{speak} You are still waiting for the elder's answer, and it will come as an "
            "[Update]. Until "
            "then, only thank them for holding, in a few words. If they cannot wait, ask until "
            "when the elder can decide, then use finish_call."
        )
    answers = sum(line["role"] == "third_party" for line in call.transcript)
    if answers >= _ENOUGH_ANSWERS:
        return (
            f"{speak} You have taken enough of their time. Use finish_call now with what you have."
        )
    return (
        f"{speak} Only the place can hear you, not the elder. If this is a wrong number, or they "
        "have twice said they do not know, use finish_call. If they need a choice, a yes or a "
        "detail from the elder that you were not given, use ask_elder. If their answer leaves the "
        "elder stuck, ask for the most useful way forward. If the elder could act on what you "
        "know, use finish_call. Ask only one short question."
    )


async def _hang_up_when_asked(outbound: OutboundCall, parts: CallPipeline) -> None:
    await outbound.hang_up.wait()
    await parts.worker.cancel()


# The model asks far too often when only told not to, but it labels its reasons well.
_REASONS_TO_ASK = ("choose_an_option", "accept_a_price_or_condition", "give_a_missing_detail")
_NO_NEED_TO_ASK = {
    "confirm_what_they_already_asked_for": "They already want this, so go ahead and agree to it.",
    "check_if_they_need_anything_else": "Use finish_call if the elder could act on what you know.",
}


def _outbound_tools(
    outbound: OutboundCall, calls: OutboundCalls, call: Call, transport: BaseTransport
) -> list[Tool]:
    async def ask_elder(reason: str, question: str) -> Result:
        if advice := _NO_NEED_TO_ASK.get(reason):
            return {"error": f"The elder was not asked. {advice}"}
        return calls.ask_elder(outbound, question)

    async def finish_call(outcome: str) -> Result:
        outbound.finish(outcome)
        return {"done": True}

    async def press_keys(keys: str) -> Result:
        if not all(key in "0123456789*#" for key in keys):
            return {"error": "Use only digits, * and #."}
        call.record("ivr_prompt", "agent", keys, payload={"pressed": keys})
        await transport.output().queue_frame(OutputDTMFFrame.from_string(keys))
        return {"pressed": keys, "advice": "Say nothing. Wait for the menu to continue."}

    return [
        Tool(
            name="finish_call",
            description="End this phone call, once the elder could act on what you have learned or "
            "you have tried every sensible way forward.",
            run=finish_call,
            parameters={
                "outcome": {
                    "type": "string",
                    "description": "What they said, in English, with every time, date, price, "
                    "condition and anything the elder should bring, and what the elder can do "
                    "next. If something is still unknown, say what you asked and why.",
                }
            },
            ends_call=True,
            then_say=THANK_YOU_GOODBYE,
        ),
        Tool(
            name="ask_elder",
            description="Ask the elder something while this person holds, when only the elder can "
            "decide or knows the answer. It asks the person to hold for you, so say nothing else.",
            run=ask_elder,
            parameters={
                "reason": {
                    "type": "string",
                    "enum": [*_REASONS_TO_ASK, *_NO_NEED_TO_ASK],
                    "description": "Why you are asking. Choose the one that is really true.",
                },
                "question": {
                    "type": "string",
                    "description": "What the elder must decide or tell you, in English, with every "
                    "choice and what they need to know to choose, such as times and prices.",
                },
            },
            then_say=PLEASE_HOLD,
        ),
        Tool(
            name="press_keys",
            description="Press phone keys to choose an option in a recorded menu.",
            run=press_keys,
            parameters={"keys": {"type": "string", "description": "For example 1 or 204#"}},
        ),
    ]


async def _outcome_from_transcript(call: Call, outbound: OutboundCall, settings: Settings) -> str:
    """They hung up before Purti could finish, but may already have answered."""
    if not any(line["role"] == "third_party" for line in call.transcript):
        return "Someone picked up, but the call ended before they said anything."
    conversation = "\n".join(f"{line['role']}: {line['text']}" for line in call.transcript)
    prompt = (
        f"This phone call ended early. The elder wanted: {outbound.errand.goal}\n"
        "In one or two English sentences, say what the third party answered. Use only what they "
        "said. If they did not answer, say so."
    )
    messages = [{"role": "system", "content": prompt}, {"role": "user", "content": conversation}]
    fast = settings.model_copy(update={"litellm_model": settings.litellm_structured_model})
    try:
        return await chat(fast, messages) or "The call ended before they answered."
    except Exception as error:
        logger.warning("Could not read an outbound call: %s", type(error).__name__)
        return "The call ended early, so there is no clear answer."


async def _converse(
    call: Call,
    transport: BaseTransport,
    audio: AudioFormat,
    settings: Settings,
    toolbox: Toolbox,
    llm: FrameProcessor,
    roles: Roles,
    start: Starter,
    silence_ms: int | None = None,
) -> None:
    parts = build_pipeline(
        settings,
        transport,
        llm,
        audio=audio,
        language=call.language,
        tools=toolbox.schema,
        silence_ms=silence_ms,
    )
    worker = parts.worker
    said_one_moment = False
    # From when the other person starts speaking until Purti has started to reply.
    their_turn = False

    async def record(event_type: EventType, speaker: Speaker, text: str | None, language) -> None:
        if not text or not text.strip():
            return
        at = datetime.now(UTC).isoformat()
        call.transcript.append({"role": speaker, "text": text, "lang": language, "t": at})
        if language not in call.languages_used:
            call.languages_used.append(language)
        message = {"type": "transcript", "speaker": speaker, "text": text, "language": language}
        await worker.queue_frame(OutputTransportMessageUrgentFrame(message=message))
        call.record(event_type, speaker, text, language)

    async def run_tool(params: FunctionCallParams) -> None:
        name = params.function_name
        # Shielded, so an interruption cannot stop something halfway, such as deleting data.
        result = await asyncio.shield(toolbox.execute(name, dict(params.arguments)))
        succeeded = "error" not in result
        phrase = toolbox[name].then_say if succeeded else None
        await params.result_callback(
            result, properties=FunctionCallResultProperties(run_llm=False) if phrase else None
        )
        if phrase:
            await worker.queue_frame(TTSSpeakFrame(phrase[call.language]))
        if succeeded and toolbox[name].ends_call:
            await worker.stop_when_done()

    async def notify(news: str) -> None:
        """Pass on news as soon as nobody is speaking."""
        quiet_since = None
        loop = asyncio.get_running_loop()
        give_up = loop.time() + _LONGEST_WAIT_FOR_QUIET
        while loop.time() < give_up:
            if their_turn or parts.speaking.agent_is_speaking or toolbox.running:
                quiet_since = None
            else:
                quiet_since = quiet_since or loop.time()
                if loop.time() - quiet_since >= _QUIET_SECONDS:
                    break
            await asyncio.sleep(0.1)
        message = {"role": "user", "content": f"[Update] {news}"}
        await worker.queue_frame(LLMMessagesAppendFrame([message], run_llm=True))

    async def say(phrases: dict[Language, str]) -> None:
        if not their_turn and not parts.speaking.agent_is_speaking:
            await worker.queue_frame(TTSSpeakFrame(phrases[call.language]))

    call.notify, call.say = notify, say
    if isinstance(llm, LiteLLMService):
        for name in toolbox.names:
            llm.register_function(name, run_tool)

        @llm.event_handler("on_function_calls_started")
        async def on_tools_started(_service, calls) -> None:
            nonlocal said_one_moment
            slow = any(c.function_name in toolbox and toolbox[c.function_name].slow for c in calls)
            if slow and not said_one_moment and not parts.voice.reply_has_words:
                said_one_moment = True
                # Someone reading out an English letter still speaks Kannada or Hindi to Purti.
                language = calls[0].arguments.get("explain_in")
                language = language if language in ONE_MOMENT else call.language
                await llm.push_frame(TTSSpeakFrame(ONE_MOMENT[language], append_to_context=False))

    @parts.aggregators.user().event_handler("on_user_turn_started")
    async def on_user_started(_aggregator, _strategy) -> None:
        nonlocal their_turn
        their_turn = True
        # Pipecat interrupts the pipeline too, but that waits up to a second for the speech
        # service to reconnect. Going straight to the output makes Purti stop at once.
        await transport.output().queue_frame(InterruptionFrame())

    @parts.aggregators.user().event_handler("on_user_turn_stopped")
    async def on_user_turn(_aggregator, _strategy, message) -> None:
        nonlocal said_one_moment
        said_one_moment = False
        toolbox.new_turn()
        call.heard(parts.language.language)
        await record(roles.heard, roles.other, message.content, call.language)

    @parts.aggregators.assistant().event_handler("on_assistant_turn_started")
    async def on_agent_started(_aggregator) -> None:
        nonlocal their_turn
        their_turn = False

    @parts.aggregators.assistant().event_handler("on_assistant_turn_stopped")
    async def on_agent_turn(_aggregator, message) -> None:
        await record(roles.said, "agent", message.content, parts.voice.language)

    @parts.latency.event_handler("on_latency_measured")
    async def on_latency(_observer, seconds: float) -> None:
        logger.info("Call %s: replied %.2fs after the caller stopped speaking", call.id, seconds)

    @transport.event_handler("on_client_connected")
    async def on_connected(_transport, _client) -> None:
        await start(parts)

    @transport.event_handler("on_client_disconnected")
    async def on_disconnected(_transport, _client) -> None:
        await worker.cancel()

    @transport.event_handler("on_session_timeout")
    async def on_timeout(_transport, _client) -> None:
        logger.info("Call %s reached the maximum length", call.id)
        await worker.cancel()

    status = "failed"
    call.record("call_started", "system")
    try:
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        await runner.run()
        status = "completed"
    finally:
        call.notify = call.say = None
        call.record("call_ended", "system")
        await call.finish_saving()
        await call.store.update(
            "calls",
            {"id": call.id},
            {
                "status": status,
                "ended_at": datetime.now(UTC).isoformat(),
                "transcript": [] if call.forget else call.transcript,
                "languages_used": call.languages_used,
            },
        )
