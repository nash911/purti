import pytest
from fastapi.testclient import TestClient
from pipecat.processors.filters.identity_filter import IdentityFilter
from pipecat.transports.base_transport import BaseTransport

from purti_shared.config import Settings
from purti_shared.db import ResilientStore
from worker.main import create_app
from worker.pipeline import BROWSER_AUDIO, PHONE_AUDIO, build_stt, build_tts, build_worker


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
    assert build_tts(settings, PHONE_AUDIO, "hi-IN")._settings.pace == 0.9


async def test_whole_pipeline_assembles(settings):
    worker = build_worker(settings, FakeTransport(), IdentityFilter(), "Hi", audio=PHONE_AUDIO)
    assert worker.params.audio_in_sample_rate == 8000
    assert worker.params.audio_out_sample_rate == 8000


def test_missing_key_is_explained():
    with pytest.raises(RuntimeError, match="SARVAM_API_KEY"):
        build_stt(Settings(), PHONE_AUDIO)
