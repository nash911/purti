"""Purti's reasoning: Sarvam 105B through LiteLLM, as a Pipecat service."""

import inspect
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from openai import NotGiven
from openai.types.chat import ChatCompletionChunk
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.services.openai.llm import OpenAILLMService

from purti_shared.config import Settings
from purti_shared.llm import stream_chat

SYSTEM_PROMPT = (Path(__file__).parent / "prompts" / "system_prompt.md").read_text("utf-8")


class LiteLLMService(OpenAILLMService):
    """Pipecat handles streaming, interruptions and tool calls. LiteLLM makes the request."""

    supports_developer_role = False

    def __init__(self, settings: Settings, system_prompt: str = SYSTEM_PROMPT):
        # The parent requires a key, but its own OpenAI client is never used.
        super().__init__(
            api_key="unused",
            settings=OpenAILLMService.Settings(
                model=settings.litellm_model, system_instruction=system_prompt
            ),
        )
        self._purti_settings = settings

    async def get_chat_completions(self, context: LLMContext):
        params = await self.get_llm_adapter().get_llm_invocation_params(
            context,
            system_instruction=self._settings.system_instruction,
            convert_developer_to_user=True,
        )
        options = {
            key: value
            for key, value in params.items()
            if key != "messages" and value and not isinstance(value, NotGiven)
        }
        return _chunks(await stream_chat(self._purti_settings, params["messages"], **options))


async def _chunks(stream: Any) -> AsyncIterator[ChatCompletionChunk]:
    """Convert LiteLLM's stream to the types Pipecat expects from OpenAI."""
    try:
        async for chunk in stream:
            yield ChatCompletionChunk.model_validate(chunk.model_dump())
    finally:
        # Ends the request early when the elder interrupts.
        if close := getattr(stream, "aclose", None):
            result = close()
            if inspect.isawaitable(result):
                await result
