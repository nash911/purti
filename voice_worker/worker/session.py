"""Runs one call from greeting to goodbye, and records it."""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from pipecat.frames.frames import (
    InterruptionFrame,
    OutputTransportMessageUrgentFrame,
    TTSSpeakFrame,
)
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.transports.base_transport import BaseTransport
from pipecat.workers.runner import WorkerRunner

from purti_shared.config import Settings
from purti_shared.db import ResilientStore
from purti_shared.events import record_event
from purti_shared.models import CallEvent, Language

from .agent import LiteLLMService
from .language import GREETINGS
from .pipeline import AudioFormat, build_pipeline

logger = logging.getLogger(__name__)


@dataclass
class Call:
    """What is known about a call, and what has been said so far."""

    id: str
    session_id: str
    language: Language
    transcript: list[dict[str, str]] = field(default_factory=list)
    languages_used: list[str] = field(default_factory=list)


async def run_call(
    call: Call,
    transport: BaseTransport,
    audio: AudioFormat,
    settings: Settings,
    store: ResilientStore,
    llm: FrameProcessor | None = None,
) -> None:
    """Hold the conversation until the caller leaves. The `calls` row must already exist."""
    parts = build_pipeline(
        settings,
        transport,
        llm or LiteLLMService(settings),
        audio=audio,
        language=call.language,
    )
    worker = parts.worker

    async def record(event_type: str, speaker: str, text: str | None) -> None:
        if not text or not text.strip():
            return
        language = parts.language.language
        call.transcript.append(
            {
                "role": speaker,
                "text": text,
                "lang": language,
                "t": datetime.now(UTC).isoformat(),
            }
        )
        if language not in call.languages_used:
            call.languages_used.append(language)
        message = {"type": "transcript", "speaker": speaker, "text": text, "language": language}
        await worker.queue_frame(OutputTransportMessageUrgentFrame(message=message))
        await record_event(
            store,
            CallEvent(
                session_id=call.session_id,
                call_id=call.id,
                event_type=event_type,
                speaker=speaker,
                text=text,
                language=language,
            ),
        )

    @parts.aggregators.user().event_handler("on_user_turn_started")
    async def on_user_started(_aggregator, _strategy) -> None:
        # Pipecat interrupts the pipeline too, but that waits up to a second for the speech
        # service to reconnect. Going straight to the output makes Purti stop at once.
        await transport.output().queue_frame(InterruptionFrame())

    @parts.aggregators.user().event_handler("on_user_turn_stopped")
    async def on_user_turn(_aggregator, _strategy, message) -> None:
        await record("user_transcript", "elder", message.content)

    @parts.aggregators.assistant().event_handler("on_assistant_turn_stopped")
    async def on_agent_turn(_aggregator, message) -> None:
        await record("agent_transcript", "agent", message.content)

    @parts.latency.event_handler("on_latency_measured")
    async def on_latency(_observer, seconds: float) -> None:
        logger.info("Call %s: replied %.2fs after the caller stopped speaking", call.id, seconds)

    @transport.event_handler("on_client_connected")
    async def on_connected(_transport, _client) -> None:
        await worker.queue_frame(TTSSpeakFrame(GREETINGS[call.language]))

    @transport.event_handler("on_client_disconnected")
    async def on_disconnected(_transport, _client) -> None:
        await worker.cancel()

    @transport.event_handler("on_session_timeout")
    async def on_timeout(_transport, _client) -> None:
        logger.info("Call %s reached the maximum length", call.id)
        await worker.cancel()

    status = "failed"
    await _record_lifecycle(store, call, "call_started")
    try:
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        await runner.run()
        status = "completed"
    finally:
        await store.update(
            "calls",
            {"id": call.id},
            {
                "status": status,
                "ended_at": datetime.now(UTC).isoformat(),
                "transcript": call.transcript,
                "languages_used": call.languages_used,
            },
        )
        await _record_lifecycle(store, call, "call_ended")


async def _record_lifecycle(store: ResilientStore, call: Call, event_type: str) -> None:
    await record_event(
        store,
        CallEvent(
            session_id=call.session_id, call_id=call.id, event_type=event_type, speaker="system"
        ),
    )
