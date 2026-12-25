"""The audio format for browser calls: raw 16-bit mono PCM, plus JSON messages."""

import json

from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
)
from pipecat.serializers.base_serializer import FrameSerializer


class BrowserSerializer(FrameSerializer):
    async def serialize(self, frame: Frame) -> list[str | bytes]:
        if isinstance(frame, OutputAudioRawFrame):
            return [frame.audio]
        if isinstance(frame, InterruptionFrame):
            return [json.dumps({"type": "clear"})]  # Stop playing: the elder is speaking.
        if isinstance(frame, OutputTransportMessageFrame | OutputTransportMessageUrgentFrame):
            if self.should_ignore_frame(frame):
                return []
            return [json.dumps(frame.message, ensure_ascii=False)]
        return []

    async def deserialize(self, data: str | bytes) -> list[Frame]:
        # Audio is 16-bit, so an odd number of bytes is malformed.
        if not isinstance(data, bytes) or not data or len(data) % 2:
            return []
        return [InputAudioRawFrame(audio=data, num_channels=1, sample_rate=self._sample_rate)]
