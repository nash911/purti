import asyncio
import io
import wave
from uuid import uuid4

import httpx
import numpy as np
import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    InputAudioRawFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    OutputAudioRawFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSUpdateSettingsFrame,
)
from pipecat.processors.filters.identity_filter import IdentityFilter
from pipecat.processors.frame_processor import FrameDirection
from pipecat.tests.utils import SleepFrame, run_test
from pipecat.transports.base_transport import BaseTransport

from purti_shared.config import Settings
from purti_shared.db import ResilientStore
from worker import calls, checks, memory
from worker.attention import Attention, CallerVAD, CallerVoice
from worker.browser_audio import BrowserSerializer
from worker.language import OPENING, OPENING_TO_PLACES, LanguageFollower, VoiceFollower
from worker.link_codes import Keypad, LinkCodes, PhoneSerializer
from worker.main import create_app
from worker.memory import visitor_elder
from worker.opening import Openings
from worker.pipeline import (
    BROWSER_AUDIO,
    PHONE_AUDIO,
    SilenceTrimmer,
    build_pipeline,
    build_stt,
    build_tts,
)
from worker.recordings import Recorder
from worker.state import Call, without_own_echo
from worker.visitors import end_browser_calls, is_on_the_phone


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


def test_speech_recognition_is_quick_and_knows_the_language(settings):
    stt = build_stt(settings, PHONE_AUDIO, "kn-IN")
    assert stt._settings.model == "saaras:v4"
    assert stt._settings.language == "kn-IN"
    assert stt._settings.silence_duration_ms == 300


@pytest.mark.parametrize(("audio", "rate"), [(PHONE_AUDIO, 24000), (BROWSER_AUDIO, 24000)])
def test_speech_rate_matches_the_channel(settings, audio, rate):
    assert build_tts(settings, audio, "kn-IN")._init_sample_rate == rate


def test_speaker_follows_the_language(settings):
    assert build_tts(settings, PHONE_AUDIO, "hi-IN")._settings.voice == "hindi-voice"


def spoken(text, language):
    return TranscriptionFrame(text=text, user_id="", timestamp="", language=language)


async def test_recognition_is_told_when_the_language_changes():
    follower = LanguageFollower("kn-IN")
    follower.clean = lambda text: "" if text == "echo" else text
    asked = []

    async def note(frame, direction):
        asked.append((frame.delta.language, direction))

    follower.push_frame = note
    await follower.follow("kn-IN")
    await follower.follow("hi-IN")
    assert asked == [("hi-IN", FrameDirection.UPSTREAM)]
    assert follower.language == "hi-IN"


async def test_echoes_are_not_passed_on():
    follower = LanguageFollower("kn-IN")
    follower.clean = lambda text: "" if text == "echo" else text
    down, _ = await run_test(
        follower, frames_to_send=[spoken("echo", "kn-IN"), spoken("ಹೌದು", "kn-IN")]
    )
    assert [f.text for f in down if isinstance(f, TranscriptionFrame)] == ["ಹೌದು"]


async def test_language_check_needs_evidence(monkeypatch):
    spoken, wish, sure = "", "No", True

    async def answer(settings, messages, **_):
        if "Which is it really" in messages[0]["content"]:
            return spoken.rpartition("| ")[2] if sure else "Kannada"
        return wish if "They name a language" in messages[0]["content"] else spoken

    async def check(text, heard_as="kn-IN"):
        return await checks.spoken_language(Settings(), text, heard_as)

    monkeypatch.setattr(checks, "chat", answer)
    spoken = "mujhe, hai | Hindi"
    assert await check("ಮುಝೆ ಡಾಕ್ಟರ್ ಸೆ ಮಿಲ್ನಾ ಹೈ") == "hi-IN"
    sure = False  # Only a few borrowed words, or laughter.
    assert await check("ಮುಝೆ ಡಾಕ್ಟರ್ ಸೆ ಮಿಲ್ನಾ ಹೈ") is None
    sure = True
    assert await check("ಓಕೆ ಥ್ಯಾಂಕ್ ಯು") is None  # Too short to tell.
    assert await check("ಓಕೆ ಓಕೆ ಥ್ಯಾಂಕ್ ಯು ವೆರಿ ಮಚ್") is None  # Said in every language.
    spoken = "hog, beku | Kannada"  # Joined into one word.
    assert await check("नाळे बेळिग्गे डॉक्टर होगबेकु", "hi-IN") == "kn-IN"
    spoken = "what, is | English"  # A translation, not what they said.
    assert await check("ಪಾಸ್ಪೋರ್ಟ್ ಆಫೀಸ್ ಟೈಮಿಂಗ್ ಏನು?") is None
    assert await check("English newspaper", "en-IN") is None
    spoken = "can, you, is | English"
    assert await check("ಕ್ಯಾನ್ ಯು ಚೆಕ್ ಇಫ್ ದ ಬ್ಯಾಂಕ್ ಇಸ್ ಓಪನ್") == "en-IN"
    wish = "Hindi"
    assert await check("Hindi cinema", "en-IN") is None
    assert await check("Please speak Hindi", "en-IN") == "hi-IN"
    wish = "Kannada"
    assert await check("मुझे हिंदी नहीं आती, कन्नड़", "hi-IN") == "kn-IN"


@pytest.mark.parametrize(("sounds_english", "language"), [(0.9, "en-IN"), (0.1, None)])
async def test_english_in_hindi_letters_is_known_by_its_sounds(
    monkeypatch, sounds_english, language
):
    async def answer(_settings, messages, **_):
        return (
            "English" if "Which is it really" in messages[0]["content"] else "is, there | English"
        )

    async def decide(_settings, state, _question):
        return {"English": sounds_english if state["words"].isascii() else 0.1}

    monkeypatch.setattr(checks, "chat", answer)
    monkeypatch.setattr(checks, "decide", decide)
    heard = "इज देयर अ पेंशन स्कीम फॉर मी?"
    assert await checks.spoken_language(Settings(), heard, "hi-IN") == language


async def test_long_silences_in_speech_are_shortened():
    sound, silence = b"\1\0" * 800, b"\0\0" * 8000 * 3
    frames = [TTSAudioRawFrame(sound + silence, 8000, 1), TTSAudioRawFrame(silence, 8000, 1)]
    frames.append(TTSAudioRawFrame(sound, 8000, 1))
    down, _ = await run_test(SilenceTrimmer(), frames_to_send=frames)
    audio = b"".join(f.audio for f in down if isinstance(f, TTSAudioRawFrame))
    assert len(audio) == 2 * len(sound) + int(0.6 * 8000) * 2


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
    assert parts.worker.params.audio_out_sample_rate == 24000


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


def closed_with(socket) -> int:
    with pytest.raises(WebSocketDisconnect) as closed:
        while True:
            socket.receive_text()
    return closed.value.code


def test_nobody_talks_to_purti_in_two_places(monkeypatch):
    started = []

    async def talk(call, *_, **__):
        started.append(call)
        while not call.over:  # noqa: ASYNC110
            await asyncio.sleep(0.01)

    monkeypatch.setattr("worker.calls.run_elder_call", talk)
    app = create_app(Settings(), ResilientStore(None))
    page = "/ws/voice/session-1"
    with TestClient(app) as client:
        with client.websocket_connect(page, headers=ORIGIN) as first:
            first.send_json({"name": ""})
            while not started:
                pass
            with client.websocket_connect(page, headers=ORIGIN) as second:
                second.send_json({"name": ""})
                assert closed_with(first) == 4002  # The newer one goes on.
                phone = Call("p", "session-1", "en-IN", ResilientStore(None), by_phone=True)
                app.state.elder_calls["p"] = phone
                with client.websocket_connect(page, headers=ORIGIN) as third:
                    third.send_json({"name": ""})
                    assert closed_with(third) == 4001
                client.portal.call(end_browser_calls, app.state, phone)
                assert closed_with(second) == 4002
                phone.over = True  # Still saving, but they can already start another call.
                assert not is_on_the_phone(app.state, "session-1")
                assert not is_on_the_phone(app.state, "session-2")
                for call in started:
                    call.over = True


def test_the_page_can_show_and_delete_what_is_remembered(monkeypatch):
    names = []

    async def talk(call, transport, *_, **__):
        profile = await call.store.fetch("elders", {"id": call.elder_id})
        names.append(profile.rows[0]["full_name"])

    monkeypatch.setattr("worker.calls.run_elder_call", talk)
    store = ResilientStore(None)
    client = TestClient(create_app(Settings(), store))
    page = "/visitors/session-1"
    assert client.get(page).json() == {
        "name": "",
        "remembered": False,
        "phone_linked": False,
        "recorded": False,
        "demo": False,
    }
    for message in ({"name": "Test Person"}, {"name": ""}):
        with client.websocket_connect("/ws/voice/session-1", headers=ORIGIN) as socket:
            socket.send_json(message)
            while len(names) == 0 or (message["name"] == "" and len(names) == 1):
                pass
    assert names == ["Test Person", "Test Person"]
    assert client.get(page).json() == {
        "name": "Test Person",
        "remembered": True,
        "phone_linked": False,
        "recorded": False,
        "demo": False,
    }
    assert client.get("/visitors/session-2").json()["remembered"] is False
    assert client.delete(page).status_code == 204
    [noted] = asyncio.run(store.fetch("forget_requests")).rows
    assert noted["asked_by"] == "button"
    assert client.get(page).json() == {
        "name": "",
        "remembered": False,
        "phone_linked": False,
        "recorded": False,
        "demo": False,
    }
    assert client.get("/visitors/bad!").status_code == 404


def test_the_page_also_forgets_phones_that_were_linked_to_it():
    store, phone, stranger, call_id = ResilientStore(None), str(uuid4()), str(uuid4()), str(uuid4())
    alone = str(uuid4())
    client = TestClient(create_app(Settings(), store))

    async def prepare():
        for elder in (phone, stranger):
            await store.insert("elders", {"id": elder, "full_name": "Test Person"})
            await store.insert("memory_notes", {"elder_id": elder, "content": "private"})
        mine = {"elder_id": phone, "summary": "private"}
        await store.insert("calls", mine | {"id": call_id, "session_id": call_id})
        await store.insert("calls", mine | {"id": str(uuid4()), "session_id": "older-call"})
        # Purti's own call to a place has the session of the call it was made in.
        other = {"elder_id": stranger, "summary": "private"}
        await store.insert("calls", other | {"id": alone, "session_id": alone})
        await store.insert("calls", other | {"id": str(uuid4()), "session_id": alone})
        call = Call(call_id, call_id, "en-IN", store, elder_id=phone)
        codes = LinkCodes()
        keypad = Keypad(call, codes)
        for key in codes.issue("session-1"):
            await keypad.press(key)
        await call.finish_saving()

    async def saved(table, column):
        return [row.get(column) for row in (await store.fetch(table)).rows]

    asyncio.run(prepare())
    # Without a code, the id of a call opens nothing.
    assert client.get(f"/visitors/{alone}").json()["phone_linked"] is False
    assert client.delete(f"/visitors/{alone}").status_code == 204
    assert client.get("/visitors/session-1").json()["phone_linked"] is True
    assert client.delete("/visitors/session-1").status_code == 204
    assert client.get("/visitors/session-1").json()["remembered"] is False
    assert asyncio.run(saved("memory_notes", "elder_id")) == [stranger]
    assert sorted(asyncio.run(saved("elders", "full_name"))) == ["", "Test Person"]
    assert asyncio.run(saved("calls", "summary")).count("private") == 2


def test_the_page_can_try_again_if_recordings_could_not_be_deleted():
    store, phone, tried = ResilientStore(None), str(uuid4()), []
    app = create_app(Settings(), store)
    client = TestClient(app)

    class Recordings:
        async def delete_all(self, elder_id):
            tried.append(elder_id)
            if len(tried) <= 1:
                raise httpx.ConnectError("no storage")

    app.state.recordings = Recordings()
    call = {"id": str(uuid4()), "elder_id": phone, "session_id": "session-1", "summary": "x"}
    asyncio.run(store.insert("calls", call))
    assert client.delete("/visitors/session-1").status_code == 503
    assert client.delete("/visitors/session-1").status_code == 204
    assert phone in tried[1:] and len(set(tried)) == 2


def test_missing_key_is_explained():
    with pytest.raises(RuntimeError, match="SARVAM_API_KEY"):
        build_stt(Settings(), PHONE_AUDIO, "kn-IN")


class Storage:
    def __init__(self, call, forget_after=99):
        self.saved, self.deleted, self._call, self._last = {}, [], call, forget_after

    async def save(self, path, audio):
        with wave.open(io.BytesIO(audio)) as wav:
            assert (wav.getnchannels(), wav.getframerate()) == (2, 24000)
            samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
        self.saved[path] = samples.reshape(-1, 2)
        self._call.forget = len(self.saved) == self._last

    async def delete_all(self, elder_id):
        self.deleted.append(elder_id)


def sound(kind, milliseconds, value):
    audio = np.full(16 * milliseconds, value, dtype="<i2").tobytes()
    return kind(audio=audio, sample_rate=16000, num_channels=1)


async def test_late_audio_leaves_no_gaps_in_a_recording():
    call = Call("c", "s", "en-IN", ResilientStore(None), "e")
    storage = Storage(call)
    late = [sound(InputAudioRawFrame, 100, 500) for _ in range(6)]
    frames = [
        late[0],
        SleepFrame(sleep=0.5),
        *late[1:],  # Held up on the way, then all at once.
        sound(OutputAudioRawFrame, 100, 900),
    ]
    await run_test(Recorder(call, storage), frames_to_send=frames)
    await call.finish_saving()
    caller, purti = storage.saved["e/c-01.wav"].T
    # The first moments go missing in the change of sample rate.
    assert np.all(np.abs(caller[24 * 10 : 24 * 550] - 500) <= 1)
    assert 24 * 450 < np.argmax(purti) < 24 * 700  # Where it was played.


async def test_a_call_to_a_place_is_not_kept_if_the_elder_wants_to_be_forgotten():
    elder = Call("c", "s", "en-IN", ResilientStore(None), "e")
    line = Call("p", "s", "en-IN", ResilientStore(None), "e", other_line=elder)
    for forgotten in (False, True):
        elder.forget, storage = forgotten, Storage(line)
        frames = [sound(InputAudioRawFrame, 100, 500)]
        await run_test(Recorder(line, storage), frames_to_send=frames)
        await line.finish_saving()
        assert list(storage.saved) == ([] if forgotten else ["e/p-01.wav"])


@pytest.mark.parametrize(
    ("elder", "record", "recorded"), [("e", True, True), (None, True, False), ("e", False, False)]
)
async def test_phone_calls_are_recorded_too(elder, record, recorded):
    app = create_app(Settings(record_calls=record), ResilientStore(None))
    app.state.recordings = Storage(None)
    call = Call("c", "s", "en-IN", app.state.store, elder)
    recorder = await calls._recorder(app.state, call, PHONE_AUDIO, bytes(1600), 0.0)
    assert bool(recorder) == recorded
    assert bool(call.delete_recordings) == bool(elder)  # Also earlier ones, if it is off now.


async def test_recordings_are_saved_in_parts_and_never_after_forgetting(monkeypatch):
    monkeypatch.setattr("worker.recordings._PART_BYTES", 3200)
    call = Call("c", "s", "en-IN", ResilientStore(None), "e")
    storage = Storage(call, forget_after=2)
    recorder = Recorder(call, storage)
    recorder._caller.extend(bytes(8000))
    for _ in range(3):
        recorder._save_part(3200)
        await call.finish_saving()
    assert list(storage.saved) == ["e/c-01.wav", "e/c-02.wav"]
    assert storage.deleted == ["e"]


def spoken_wav(seconds=1.0, rate=22050):
    """Speech with silence around it."""
    quiet, loud = np.zeros(rate, np.int16), np.full(int(rate * seconds), 5000, np.int16)
    file = io.BytesIO()
    with wave.open(file, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", ""))
        wav.writeframes(np.concatenate([quiet, loud, quiet]).tobytes())
    return file.getvalue()


@pytest.fixture
def ready_voice(monkeypatch):
    async def synthesize(*_):
        return spoken_wav()

    monkeypatch.setattr("worker.opening.synthesize", synthesize)


def test_purti_speaks_before_anything_else_is_ready(ready_voice, monkeypatch):
    async def slow(*_, **__):
        await asyncio.sleep(1)

    monkeypatch.setattr("worker.calls.visitor_elder", slow)
    app = create_app(Settings(), ResilientStore(None))
    with TestClient(app) as client:
        while len(app.state.openings._audio) < len(OPENING) + len(OPENING_TO_PLACES):
            pass
        with client.websocket_connect("/ws/voice/session-1", headers=ORIGIN) as page:
            page.send_json({"name": ""})
            assert np.abs(np.frombuffer(page.receive_bytes(), np.int16)).max() > 1000


async def test_first_words_reach_a_phone_and_fall_back_when_missing(ready_voice):
    sent = []

    async def send_text(text):
        sent.append(text)

    line = type("Line", (), {"send_text": staticmethod(send_text)})()
    serializer = PhoneSerializer(
        stream_sid="s", params=PhoneSerializer.InputParams(auto_hang_up=False)
    )
    call = Call("p", "s", "hi-IN", ResilientStore(None))
    openings = Openings(Settings())
    assert await openings.say(call, line, serializer, PHONE_AUDIO, OPENING) == b""
    assert call.opening == "" and not sent  # So it is said with the first reply instead.
    await openings.prepare()
    sound = await openings.say(call, line, serializer, PHONE_AUDIO, OPENING)
    assert call.opening == OPENING["hi-IN"]
    assert 1.0 < len(sound) / 2 / 24000 < 1.2  # Without the silence around it.
    assert '"media"' in sent[0]


def small_model(monkeypatch, *chances):
    async def decide_all(*_):
        if not chances:
            raise TimeoutError
        return {str(number): {"yes": chance} for number, chance in enumerate(chances)}

    monkeypatch.setattr(checks, "decide_all", decide_all)


async def test_only_names_are_taken_as_names(monkeypatch):
    for chances, fits in (((0.9, 0.9), True), ((0.1, 0.2), False), ((0.2, 0.7), True), ((), True)):
        small_model(monkeypatch, *chances)
        assert await checks.can_be_a_name(Settings(), "Lakshmi") is fits


async def test_a_refused_name_is_not_kept_even_if_it_was_saved_before(monkeypatch):
    store, settings = ResilientStore(None), Settings()
    small_model(monkeypatch, 0.9)
    elder = await visitor_elder(store, settings, "session-1", "Sample")
    small_model(monkeypatch, 0.02)
    assert await visitor_elder(store, settings, "session-1", "Sample") == elder
    assert (await store.fetch("elders", {"id": elder})).rows[0]["full_name"] == ""


async def test_a_refused_name_never_enters_the_conversation(monkeypatch):
    async def chat_json(*_):
        return memory._OwnName(elders_own_name="Sample")

    monkeypatch.setattr(memory, "chat_json", chat_json)
    small_model(monkeypatch, 0.02)
    call = Call("c", "s", "en-IN", ResilientStore(None), "e")
    heard = "Hello, my name is Sample."
    assert await memory.keep_out_what_is_no_name(call, Settings(), heard)
    assert call.without_refused(heard) == "Hello, my name is [removed]"
    assert call.without_refused(f'"{heard}"') == '"Hello, my name is [removed]"'
    assert call.without_refused("They took a sample.") == "They took a sample."


def test_a_refused_name_is_found_even_if_it_was_split_or_joined():
    call = Call("c", "s", "en-IN", ResilientStore(None), "e")
    for name, heard in (("Sampletext", "I am Sample Text."), ("Sample Text", "I am Sampletext.")):
        call.refuse_name(name, heard)
        assert call.without_refused(heard) == "I am [removed]"


def test_a_name_refused_later_is_taken_out_of_what_was_said():
    call = Call("c", "s", "kn-IN", ResilientStore(None), "e")
    call.transcript = [
        {"role": "elder", "text": "ಸ್ಯಾಂಪಲ್."},
        {"role": "elder", "text": "A sample was taken."},
    ]
    call.journal = ["Elder: ಸ್ಯಾಂಪಲ್.", "[Purti used remember]"]
    call.refuse_name("Sample")
    assert call.transcript[0]["text"] == "[removed]"
    assert call.journal == ["Elder: [removed]", "[Purti used remember]"]


async def test_only_faint_or_first_words_are_judged_and_order_is_kept():
    judged = []

    async def judge(text, below, over_agent):
        judged.append((text, None if below is None else round(below), over_agent))
        await asyncio.sleep(0.05)
        return "" if text == "television" else text

    attention = Attention(CallerVoice())
    attention.judge = judge
    frames = []
    for text, level in (("hello", 8000), ("television", 800), ("yes", 8000)):
        frames += [
            ProposedUserStartedSpeakingFrame(),
            SleepFrame(sleep=0.6),  # The sound of the last phrase must not count.
            *[sound(InputAudioRawFrame, 20, level) for _ in range(20)],
            ProposedUserStoppedSpeakingFrame(),
            spoken(text, "en-IN"),
        ]
    down, _ = await run_test(attention, frames_to_send=[*frames, SleepFrame(sleep=0.3)])
    assert [f.text for f in down if isinstance(f, TranscriptionFrame)] == ["hello", "yes"]
    assert judged == [("hello", None, None), ("television", 20, None), ("yes", 0, None)]


async def test_a_phrase_is_measured_even_if_the_next_has_begun():
    judged = []

    async def judge(text, below, over_agent):
        judged.append(below)
        return text

    voice = CallerVoice()
    voice.learn(-12.0)
    attention = Attention(voice)
    attention.judge = judge
    frames = [
        ProposedUserStartedSpeakingFrame(),
        *[sound(InputAudioRawFrame, 20, 500) for _ in range(20)],
        ProposedUserStoppedSpeakingFrame(),
        SleepFrame(sleep=0.05),
        ProposedUserStartedSpeakingFrame(),
        *[sound(InputAudioRawFrame, 20, 8000) for _ in range(20)],
        spoken("a remark from the kitchen", "en-IN"),
    ]
    await run_test(attention, frames_to_send=[*frames, SleepFrame(sleep=0.1)])
    assert judged[0] > 20


async def test_listening_goes_on_when_judging_fails():
    async def judge(*_):
        raise ValueError

    attention = Attention(CallerVoice())
    attention.judge = judge
    frames = [spoken("one", "en-IN"), spoken("two", "en-IN"), SleepFrame(sleep=0.1)]
    down, _ = await run_test(attention, frames_to_send=frames)
    assert [f.text for f in down if isinstance(f, TranscriptionFrame)] == ["one", "two"]


def test_far_voices_are_not_speech_once_the_caller_is_known(monkeypatch):
    monkeypatch.setattr("worker.attention.SileroVADAnalyzer.voice_confidence", lambda *_: 0.9)
    voice = CallerVoice()
    vad = CallerVAD(voice, VADParams())
    vad.set_sample_rate(16000)
    faint = sound(InputAudioRawFrame, 32, 500).audio
    assert vad.voice_confidence(faint) == 0.9  # Perhaps this is the caller.
    voice.learn(-10.0)
    assert vad.voice_confidence(faint) == 0.0
    assert vad.voice_confidence(sound(InputAudioRawFrame, 32, 8000).audio) == 0.9


async def test_ignoring_someone_takes_two_reasons(monkeypatch):
    chance, model = 0.05, "someone_else"

    async def decide(*_):
        if chance is None:
            raise TimeoutError
        return {"to_purti": chance}

    async def ask(_settings, _prompt, _text, answer):
        return answer(said_to=model)

    monkeypatch.setattr(checks, "decide", decide)
    monkeypatch.setattr(checks, "_ask", ask)
    call = Call("c", "s", "en-IN", ResilientStore(None))

    async def meant(below):
        return await checks.is_meant_for_purti(Settings(), call, "He scored again", below)

    assert await meant(3.0)  # As loud as the caller.
    assert not await meant(None)
    assert not await meant(10.0)
    assert await checks.is_meant_for_purti(Settings(), call, "Yes, correct", 10.0)
    model = "purti"
    assert await meant(None)
    chance = 0.4
    assert await meant(10.0)
    assert not await meant(20.0)
    chance = None
    assert await meant(20.0)  # It could not be checked.
    chance = 0.05
    call.passed_over.append("He scored again.")
    assert await meant(20.0)  # They repeat it, to be heard.


def test_own_voice_is_left_out_but_answers_are_not():
    said = "ನಮಸ್ಕಾರ Mahadev ಅವರೇ! ನಾನು ಪೂರ್ತಿ. ನಿಮಗೆ ಏನು ಸಹಾಯ ಬೇಕು?"
    assert without_own_echo("ನಮಸ್ಕಾರ ಮಹಾದೇವ ಅವರೇ.", said, faint=True) == ""
    assert without_own_echo("ಹೌದು ನಮಸ್ಕಾರ ಮಹಾದೇವ ಅವರೇ.", said, faint=True) == "ಹೌದು"
    asked = "Shall I book the doctor for nine tomorrow morning?"
    for answer in ("Yes, nine", "Yes please, book the doctor for ten", "tomorrow morning"):
        assert without_own_echo(answer, asked, faint=False) == answer
    assert without_own_echo("Sorry.", "Sorry, I missed that.", faint=False, at_start=True) == ""
    assert without_own_echo("No.", "Sorry, I missed that.", faint=False, at_start=True) == "No."
