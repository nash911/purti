"""Sarvam 105B through LiteLLM."""

import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
import litellm
from pydantic import BaseModel, ValidationError

from .config import Settings

logger = logging.getLogger(__name__)
litellm.suppress_debug_info = True

MAX_TOKENS = 1024
# Reasoning counts towards the limit, and with 1024 it sometimes left no room for the answer.
MAX_TOKENS_WITH_REASONING = 4096
TIMEOUT_SECONDS = 20


async def chat(settings: Settings, messages: list[dict[str, Any]], **options: Any) -> str:
    """Return the whole reply. `options` are passed to LiteLLM, e.g. `response_format`."""
    response = await _complete(settings, messages, stream=False, **options)
    return response.choices[0].message.content or ""


async def chat_json[T: BaseModel](
    settings: Settings, messages: list[dict[str, Any]], model: type[T], **options: Any
) -> T:
    """Return a reply in the shape of a Pydantic model."""
    schema = model.model_json_schema()
    schema["additionalProperties"] = False
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": model.__name__, "schema": schema, "strict": True},
    }
    settings = settings.model_copy(
        update={
            "litellm_model": settings.litellm_structured_model,
            "litellm_fallback_model": settings.litellm_model,
        }
    )
    try:
        reply = await chat(settings, messages, response_format=response_format, **options)
        return model.model_validate_json(reply)
    except ValidationError:
        logger.warning("Reply did not match %s, asking again", model.__name__)
    reply = await chat(settings, messages, response_format=response_format, **options)
    return model.model_validate_json(reply)


async def stream_chat(
    settings: Settings, messages: list[dict[str, Any]], **options: Any
) -> AsyncIterator[Any]:
    """Return OpenAI-style chunks as the reply is generated."""
    return await _complete(
        settings, messages, stream=True, stream_options={"include_usage": True}, **options
    )


async def _complete(settings: Settings, messages: list[dict[str, Any]], **options: Any) -> Any:
    if settings.sarvam_api_key is None:
        raise RuntimeError("SARVAM_API_KEY is not set")
    max_tokens = MAX_TOKENS_WITH_REASONING if settings.litellm_reasoning_effort else MAX_TOKENS
    options = {"max_tokens": max_tokens, "timeout": TIMEOUT_SECONDS} | options
    models = [settings.litellm_model]
    if settings.litellm_fallback_model:
        models.append(settings.litellm_fallback_model)
    for attempt, model in enumerate(models, start=1):
        try:
            return await litellm.acompletion(
                model=model,
                messages=messages,
                api_key=settings.sarvam_api_key.get_secret_value(),
                **_reasoning(settings, model),
                **options,
            )
        except Exception as error:
            if attempt == len(models):
                raise
            logger.warning("%s failed (%s), trying the fallback", model, type(error).__name__)


def _reasoning(settings: Settings, model: str) -> dict[str, Any]:
    if model != "sarvam/sarvam-105b":
        return {}
    if settings.litellm_reasoning_effort:
        return {"reasoning_effort": settings.litellm_reasoning_effort}
    # LiteLLM drops `reasoning_effort=None`, which would leave reasoning on. An explicit null
    # in the request body is what turns it off.
    return {"extra_body": {"reasoning_effort": None}}


async def decide(settings: Settings, state: Any, question: dict[str, Any]) -> dict[str, float]:
    """Ask Sarvam's small decision model to choose. Returns how likely each option is."""
    return (await decide_all(settings, state, {"it": question}))["it"]


async def decide_all(
    settings: Settings, state: Any, questions: dict[str, dict[str, Any]]
) -> dict[str, dict[str, float]]:
    """Ask Sarvam's small decision model several questions at once.

    It writes no text, so it answers in about 0.3 seconds.
    """
    if settings.sarvam_api_key is None:
        raise RuntimeError("SARVAM_API_KEY is not set")
    # LiteLLM and the installed `sarvamai` do not offer this endpoint yet.
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
        response = await client.post(
            "https://api.sarvam.ai/v2/systemone",
            headers={"api-subscription-key": settings.sarvam_api_key.get_secret_value()},
            json={
                "model": settings.sarvam_decision_model,
                "state": state,
                "questions": questions,
            },
        )
    answers = response.raise_for_status().json()["answers"]
    return {name: answer["probabilities"] for name, answer in answers.items()}
