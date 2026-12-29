"""Runs the tools the agent chooses, and logs what happened."""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema

from purti_shared.models import Language

from ..state import Call

logger = logging.getLogger(__name__)

MAX_TOOL_USES_PER_TURN = 5
TIMEOUT_SECONDS = 25

Result = dict[str, Any]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    run: Callable[..., Awaitable[Result]]
    parameters: dict[str, dict[str, Any]] = field(default_factory=dict)
    optional: tuple[str, ...] = ()
    slow: bool = False  # Purti says "one moment" first.
    private: bool = False  # Leaves the details out of the log and the live panel.
    logged: bool = True  # Not needed for what the transcript already shows.
    once_per_turn: bool = False  # Models sometimes do the same thing twice in one go.
    ends_call: bool = False
    # Changes nothing that Purti says, so it does not speak again if it already has.
    silent: bool = False
    # Spoken when the tool succeeds, instead of letting the agent reply.
    then_say: dict[Language, str] | None = None


class Toolbox:
    def __init__(self, call: Call, tools: list[Tool]):
        self._call = call
        self._tools = {tool.name: tool for tool in tools}
        self._uses = 0
        self._done: set[str] = set()
        self.running = 0

    def __getitem__(self, name: str) -> Tool:
        return self._tools[name]

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    @property
    def schema(self) -> ToolsSchema:
        return ToolsSchema(
            standard_tools=[
                FunctionSchema(
                    name=tool.name,
                    description=tool.description,
                    properties=tool.parameters,
                    required=[name for name in tool.parameters if name not in tool.optional],
                )
                for tool in self._tools.values()
            ]
        )

    def new_turn(self) -> None:
        self._uses = 0
        self._done.clear()

    async def execute(self, name: str, arguments: dict[str, Any]) -> Result:
        """Run a tool. Problems come back as an `error` the agent can work around."""
        tool = self._tools.get(name)
        if tool is None:
            return {"error": f"There is no tool called {name}."}
        # Models write "" for something they could have left out.
        arguments = {
            key: value
            for key, value in arguments.items()
            if not (key in tool.optional and isinstance(value, str) and not value.strip())
        }
        self._uses += 1
        if self._uses > MAX_TOOL_USES_PER_TURN and not tool.ends_call:
            stop = {"say": ""} if self._uses > 2 * MAX_TOOL_USES_PER_TURN else {}
            return {"error": "Enough tools for one turn. Answer now with what you have."} | stop
        if problem := _problem_with(tool, arguments):
            return {"error": problem}
        if tool.once_per_turn:
            if name in self._done:
                return {"error": "You have just done this. Wait for their reply.", "say": ""}
            self._done.add(name)

        call = self._call
        shown = {"private": True} if tool.private else arguments
        if tool.logged:
            call.record("tool_call", "agent", tool.name, payload=shown)
        started = time.monotonic()
        self.running += 1
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                result = await tool.run(**arguments)
        except Exception as error:
            # Log the type only: details can contain what the elder said.
            logger.warning("Tool %s failed: %s", name, type(error).__name__)
            result = {"error": "This did not work just now. Try another way to help."}
        finally:
            self.running -= 1
        if "error" in result:
            self._done.discard(name)
        else:
            call.facts.append(json.dumps(result, ensure_ascii=False, default=str))
        if not tool.logged:
            return result
        call.journal.append(f"[Purti used {name}{', which failed' if 'error' in result else ''}]")
        ok = "error" not in result
        latency_ms = round((time.monotonic() - started) * 1000)
        shown_result = {"ok": ok} if tool.private else result
        payload = shown_result | {"latency_ms": latency_ms}
        call.record("tool_result", "system", tool.name, payload=payload)
        row = {
            "call_id": call.id,
            "tool_name": tool.name,
            "arguments": shown,
            "result": shown_result,
            "ok": ok,
            "latency_ms": latency_ms,
        }
        call.save(call.store.insert("tool_calls", row))
        return result


def _problem_with(tool: Tool, arguments: dict[str, Any]) -> str | None:
    """Models sometimes leave out, invent or misspell arguments."""
    for name in arguments:
        if name not in tool.parameters:
            return f"{tool.name} has no argument called {name}."
    for name, schema in tool.parameters.items():
        if name not in arguments:
            if name not in tool.optional:
                return f"{tool.name} needs {name}."
            continue
        value = arguments[name]
        if schema["type"] == "string" and not (isinstance(value, str) and value.strip()):
            return f"{name} must be text."
        if schema["type"] == "boolean" and not isinstance(value, bool):
            return f"{name} must be true or false."
        if "enum" in schema and value not in schema["enum"]:
            return f"{name} must be one of: {', '.join(schema['enum'])}."
    return None
