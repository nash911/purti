"""Purti's reasoning: Sarvam 105B through LiteLLM, as a Pipecat service."""

import inspect
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from openai import NotGiven
from openai.types.chat import ChatCompletionChunk
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.services.openai.llm import OpenAILLMService

from purti_shared.config import Settings
from purti_shared.llm import stream_chat

logger = logging.getLogger(__name__)

_TRIES = 2


_SECONDS_UNTIL_HEARD = 1.5  # A written reply still has to be turned into speech.


class LiteLLMService(OpenAILLMService):
    """Pipecat handles streaming, interruptions and tool calls. LiteLLM makes the request."""

    supports_developer_role = False

    def __init__(
        self,
        settings: Settings,
        system_prompt: str,
        reminder: Callable[[], str] | None = None,
        has_time_to_think: Callable[[], bool] = lambda: False,
        papers: Callable[[], str] = lambda: "",
        always_use_a_tool: bool = False,
        clean: Callable[[str], str] | None = None,
    ):
        """`reminder` is added to every request, after the conversation, and never saved.
        `papers` is added to the prompt, and can grow during the call.

        `clean` removes from every request what the model must not see.

        With `always_use_a_tool` even speaking is a tool, so that code can check every sentence.
        Left the choice, the model often just talks, and then makes up what it does not know.

        Thinking makes a reply start seconds later, so it needs a moment when nobody is waiting.
        """
        # The parent requires a key, but its own OpenAI client is never used.
        super().__init__(
            api_key="unused",
            settings=OpenAILLMService.Settings(
                model=settings.litellm_model, system_instruction=system_prompt
            ),
        )
        self._purti_settings = settings
        self._quick_settings = settings.model_copy(update={"litellm_reasoning_effort": None})
        self._reminder = reminder
        self._has_time_to_think = has_time_to_think
        self._papers = papers
        self._always_use_a_tool = always_use_a_tool
        self._clean = clean
        self._replies_underway = 0
        self._replied_at = -_SECONDS_UNTIL_HEARD

    @property
    def is_replying(self) -> bool:
        """Whether a reply is being written, or was just written and is about to be heard."""
        since = time.monotonic() - self._replied_at
        return self._replies_underway > 0 or since < _SECONDS_UNTIL_HEARD

    async def _process_context(self, context: LLMContext) -> None:
        self._replies_underway += 1
        try:
            await super()._process_context(context)
        finally:
            self._replies_underway -= 1
            self._replied_at = time.monotonic()

    async def get_chat_completions(self, context: LLMContext):
        params = await self.get_llm_adapter().get_llm_invocation_params(
            context,
            system_instruction=f"{self._settings.system_instruction}{self._papers()}",
            convert_developer_to_user=True,
        )
        options = {
            key: value
            for key, value in params.items()
            if key != "messages" and value and not isinstance(value, NotGiven)
        }
        if self._always_use_a_tool and "tools" in options:
            options["tool_choice"] = "required"
        messages = params["messages"]
        settings = self._purti_settings if self._has_time_to_think() else self._quick_settings
        if self._reminder:
            messages = with_reminder(messages, self._reminder())
        if self._clean:
            messages = [_cleaned(message, self._clean) for message in messages]
        return _chunks(lambda: stream_chat(settings, messages, **options))


def with_reminder(messages: list[dict[str, Any]], reminder: str) -> list[dict[str, Any]]:
    """Add a note to the last thing the elder said, where the model pays most attention."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message["role"] == "user" and isinstance(message["content"], str):
            noted = message | {
                "content": f"{message['content']}\n\n[Note from the system: {reminder}]"
            }
            return [*messages[:index], noted, *messages[index + 1 :]]
    return messages


def _cleaned(message: dict[str, Any], clean: Callable[[str], str]) -> dict[str, Any]:
    message = dict(message)
    if isinstance(message.get("content"), str):
        message["content"] = clean(message["content"])
    if calls := message.get("tool_calls"):
        message["tool_calls"] = [
            call
            | {"function": call["function"] | {"arguments": clean(call["function"]["arguments"])}}
            for call in calls
        ]
    return message


def _one_tool_call_each(chunk: ChatCompletionChunk) -> list[ChatCompletionChunk]:
    """Sarvam can send a tool's name and the start of its arguments together, in two pieces.

    Pipecat reads only the first piece of a chunk, so the arguments would be cut off.
    """
    calls = chunk.choices[0].delta.tool_calls if chunk.choices else None
    if not calls or len(calls) == 1:
        return [chunk]
    parts = []
    for number, call in enumerate(calls):
        part = chunk.model_copy(deep=True)
        part.choices[0].delta.tool_calls = [call]
        if number:
            part.choices[0].delta.content = None
        if number < len(calls) - 1:
            part.choices[0].finish_reason = None
        parts.append(part)
    return parts


async def _chunks(ask: Callable[[], Awaitable[Any]]) -> AsyncIterator[ChatCompletionChunk]:
    """Convert LiteLLM's stream to the types Pipecat expects from OpenAI.

    Now and then the model returns nothing at all, which would leave the other person in silence.
    """
    for _ in range(_TRIES):
        stream = await ask()
        answered = False
        try:
            async for chunk in stream:
                converted = ChatCompletionChunk.model_validate(chunk.model_dump())
                answered = answered or any(
                    (choice.delta.content or "").strip() or choice.delta.tool_calls
                    for choice in converted.choices
                )
                for part in _one_tool_call_each(converted):
                    yield part
        finally:
            # Ends the request early when the elder interrupts.
            if close := getattr(stream, "aclose", None):
                result = close()
                if inspect.isawaitable(result):
                    await result
        if answered:
            return
        logger.warning("The model returned an empty reply")
