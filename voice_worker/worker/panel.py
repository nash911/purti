"""Shows a visitor live what Purti is doing: every event, and the sound of its phone calls.

All calls run in this process, so events reach the page directly and not through the database.
"""

import asyncio
import logging
from collections import defaultdict
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from pipecat.frames.frames import Frame, InputAudioRawFrame, OutputAudioRawFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

logger = logging.getLogger(__name__)

_MOST_WAITING = 500  # A page that cannot keep up misses something, instead of filling memory.
_MOST_PAGES = 5  # Open at the same time, for one visitor.

# The first byte of every sound message. The second is empty, to keep the samples aligned.
_PLACE, _PURTI = b"\x00\x00", b"\x01\x00"


class Panels:
    def __init__(self) -> None:
        self._pages: dict[str, set[asyncio.Queue]] = defaultdict(set)

    def is_watched(self, session_id: str) -> bool:
        return bool(self._pages.get(session_id))

    def show(self, session_id: str, message: dict[str, Any] | bytes) -> None:
        for waiting in self._pages.get(session_id, ()):
            try:
                waiting.put_nowait(message)
            except asyncio.QueueFull:
                logger.warning("A live panel is too slow and missed something")

    async def serve(self, session_id: str, websocket: WebSocket) -> None:
        """Send everything for this visitor until the page is closed."""
        if len(self._pages.get(session_id, ())) >= _MOST_PAGES:
            await websocket.close(1013)
            return
        waiting: asyncio.Queue = asyncio.Queue(_MOST_WAITING)
        self._pages[session_id].add(waiting)
        sending = asyncio.create_task(_send_all(waiting, websocket))
        try:
            while True:  # The page never says anything, but this notices when it goes.
                await websocket.receive_bytes()
        except (WebSocketDisconnect, KeyError, RuntimeError):
            pass
        finally:
            sending.cancel()
            self._pages[session_id].discard(waiting)
            if not self._pages[session_id]:
                del self._pages[session_id]


async def _send_all(waiting: asyncio.Queue, websocket: WebSocket) -> None:
    try:
        while True:
            message = await waiting.get()
            if isinstance(message, bytes):
                await websocket.send_bytes(message)
            else:
                await websocket.send_json(message)
    except (WebSocketDisconnect, RuntimeError):
        pass


class Relay(FrameProcessor):
    """Lets the visitor hear both sides of a phone call. Goes after the transport output."""

    def __init__(self, panels: Panels, call: Any):
        super().__init__()
        self._panels, self._call = panels, call  # Its page can change during the call.

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            self._panels.show(self._call.session_id, _PLACE + frame.audio)
        elif isinstance(frame, OutputAudioRawFrame):
            self._panels.show(self._call.session_id, _PURTI + frame.audio)
        await self.push_frame(frame, direction)
