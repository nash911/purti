from uuid import uuid4

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from pipecat.frames.frames import (
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSUpdateSettingsFrame,
)
from pipecat.processors.filters.identity_filter import IdentityFilter
from pipecat.tests.utils import run_test
from pipecat.transports.base_transport import BaseTransport

from purti_shared.config import Settings
from purti_shared.db import ResilientStore
from worker.browser_audio import BrowserSerializer
from worker.language import LanguageFollower, VoiceFollower
from worker.main import create_app
from worker.pipeline import BROWSER_AUDIO, PHONE_AUDIO, build_pipeline, build_stt, build_tts


class FakeTransport(BaseTransport):
    def __init__(self):
        super().__init__()
        self._input, self._output = IdentityFilter(), IdentityFilter()

    def input(self):
        return self._input

    def output(self):
        return self._output


@pytest.fixture
def settings():
    return Settings(sarvam_api_key="test-key", sarvam_tts_speaker_hi="hindi-voice")


def test_health():
    with TestClient(create_app(Settings(), ResilientStore(None))) as client:
        assert client.get("/health").json() == {"status": "ok", "service": "voice-worker"}


def test_speech_recognition_waits_for_pauses_and_detects_language(settings):
    stt = build_stt(settings, PHONE_AUDIO)
    assert stt._settings.model == "saaras:v4"
    assert stt._settings.language is None
    assert stt._settings.silence_duration_ms == 2500


@pytest.mark.parametrize(("audio", "rate"), [(PHONE_AUDIO, 8000), (BROWSER_AUDIO, 24000)])
def test_speech_rate_matches_the_channel(settings, audio, rate):
    assert build_tts(settings, audio, "kn-IN")._init_sample_rate == rate


def test_speaker_follows_the_language(settings):
    assert build_tts(settings, PHONE_AUDIO, "hi-IN")._settings.voice == "hindi-voice"


def spoken(text, language):
    return TranscriptionFrame(text=text, user_id="", timestamp="", language=language)


async def test_language_follows_the_speaker_but_not_single_words():
    follower = LanguageFollower("kn-IN")
    heard = [spoken("OK", "en-IN"), spoken("mala madat pahije", "mr-IN")]
    await run_test(follower, frames_to_send=heard)
    assert follower.language == "kn-IN"
    await run_test(follower, frames_to_send=[spoken("मुझे मदद चाहिए", "hi-IN")])
    assert follower.language == "hi-IN"


async def test_one_misheard_phrase_does_not_change_the_language():
    follower = LanguageFollower("kn-IN")
    kannada, short = spoken("ನನಗೆ ಸಹಾಯ ಬೇಕು", "kn-IN"), "next to the shop"
    await run_test(follower, frames_to_send=[kannada, spoken(short, "en-IN")])
    assert follower.language == "kn-IN"
    await run_test(follower, frames_to_send=[spoken(short, "en-IN")])  # Twice in a row.
    assert follower.language == "en-IN"
    await run_test(follower, frames_to_send=[spoken("ಕನ್ನಡ ಮಾತಾಡಿ", "kn-IN")])  # They ask for it.
    assert follower.language == "kn-IN"
    follower.locked = lambda: True
    down, _ = await run_test(
        follower, frames_to_send=[spoken("someone else is talking in this room", "en-IN")]
    )
    assert follower.language == "kn-IN"
    assert not any(isinstance(frame, TranscriptionFrame) for frame in down)


def reply(*words):
    return [
        LLMFullResponseStartFrame(),
        *(LLMTextFrame(word) for word in words),
        LLMFullResponseEndFrame(),
    ]


async def test_voice_matches_the_language_of_the_reply(settings):
    voice = VoiceFollower(settings, "kn-IN")
    down, _ = await run_test(
        voice,
        frames_to_send=[
            *reply("OPD ", "ಸಮಯ ಒಂಬತ್ತು."),  # An English word does not make it English.
            *reply("यह ", "OPD का समय है।"),
            *reply("Yes."),
            *reply("ಸರಿ."),
            *reply("Local Tours company ", "ಅವರು ಬರುತ್ತಾರೆ."),
        ],
    )
    changes = [f.delta.language for f in down if isinstance(f, TTSUpdateSettingsFrame)]
    assert changes == ["hi-IN", "en-IN", "kn-IN"]
    first_hindi = next(i for i, f in enumerate(down) if getattr(f, "text", "") == "यह ")
    assert isinstance(down[first_hindi - 1], TTSUpdateSettingsFrame)


async def test_labels_are_never_spoken(settings):
    down, _ = await run_test(
        VoiceFollower(settings, "en-IN"), frames_to_send=reply("[Upd", "ate] They", " are open.")
    )
    spoken_text = "".join(f.text for f in down if isinstance(f, LLMTextFrame))
    assert spoken_text == "They are open."


async def test_whole_pipeline_assembles(settings):
    parts = build_pipeline(
        settings, FakeTransport(), IdentityFilter(), audio=PHONE_AUDIO, language="kn-IN"
    )
    assert parts.worker.params.audio_in_sample_rate == 8000
    assert parts.worker.params.audio_out_sample_rate == 8000


async def test_malformed_browser_audio_is_ignored():
    serializer = BrowserSerializer()
    assert await serializer.deserialize(b"\0" * 3) == []
    assert await serializer.deserialize("text") == []
    assert await serializer.serialize(InterruptionFrame()) == ['{"type": "clear"}']


ORIGIN = {"origin": "http://localhost:8080"}


@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/ws/voice/session-1", {"origin": "https://evil.example"}),
        ("/ws/voice/session-1", {}),
        ("/ws/voice/bad!", ORIGIN),
    ],
)
def test_browser_calls_from_elsewhere_are_refused(path, headers):
    client = TestClient(create_app(Settings(), ResilientStore(None)))
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(path, headers=headers):
        pass


def test_phone_streams_without_a_valid_token_are_refused():
    app = create_app(Settings(internal_api_token="internal"), ResilientStore(None))
    start = {"streamSid": "MZ", "callSid": "CA", "customParameters": {"token": "1.bad"}}
    with TestClient(app).websocket_connect(f"/ws/telephony/{uuid4()}") as socket:
        socket.send_json({"event": "connected", "protocol": "Call"})
        socket.send_json({"event": "start", "streamSid": "MZ", "start": start})
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()
    assert closed.value.code == 1008


def test_calls_beyond_the_limit_are_turned_away():
    app = create_app(Settings(), ResilientStore(None))
    app.state.active_calls = 20
    with TestClient(app).websocket_connect("/ws/voice/session-1", headers=ORIGIN) as socket:
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()
    assert closed.value.code == 1013
    assert app.state.active_calls == 20


def test_missing_key_is_explained():
    with pytest.raises(RuntimeError, match="SARVAM_API_KEY"):
        build_stt(Settings(), PHONE_AUDIO)
