"""When Purti answers, and when it lets itself be stopped."""

import asyncio
from types import SimpleNamespace

import pytest
from openai.types.chat import ChatCompletionChunk
from pipecat.audio.turn.base_turn_analyzer import EndOfTurnState
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)

from worker.agent import _one_tool_call_each
from worker.numbers import speakable
from worker.turns import TurnEnd, TurnStart, is_hum

STARTS, STOPS = VADUserStartedSpeakingFrame(start_secs=0.2), VADUserStoppedSpeakingFrame()


class Listener:
    finished = True

    async def analyze_end_of_turn(self):
        done = EndOfTurnState.COMPLETE if self.finished else EndOfTurnState.INCOMPLETE
        return done, None

    def update_vad_start_secs(self, seconds): ...

    def clear(self): ...


class Tasks:
    def create_task(self, work, name):
        return asyncio.create_task(work)

    async def cancel_task(self, task):
        task.cancel()


def says(text):
    return TranscriptionFrame(text=text, user_id="", timestamp="")


@pytest.fixture
def heard(monkeypatch):
    """A `TurnEnd` with short pauses, and what it did."""
    monkeypatch.setattr("worker.turns._WAIT_FOR_WORDS", 0.12)
    did = []
    turn = TurnEnd(Listener(), finished=0.04, unfinished=0.12, on_words=did.append)
    turn._task_manager = Tasks()

    async def prepare(speculation):
        did.append("prepare")

    async def drop():
        did.append("drop")

    async def end(*, enable_user_speaking_frames=None, confirms_speculation=False):
        did.append("speak" if confirms_speculation else "end")
        await turn.handle_user_turn_stopped()

    turn.start_user_turn_speculation = prepare
    turn.cancel_user_turn_speculation = drop
    turn.report_user_turn_stopped = end
    return SimpleNamespace(turn=turn, did=did)


async def send(strategy, *frames):
    for frame in frames:
        await strategy.process_frame(frame)


async def test_the_reply_is_prepared_during_the_pause(heard):
    await heard.turn.handle_user_turn_started()
    await send(heard.turn, STARTS, STOPS, says("Is it open?"))
    assert heard.did == ["Is it open?", "prepare"]
    await asyncio.sleep(0.08)
    assert heard.did[2:] == ["speak"]


async def test_an_unfinished_sentence_gets_more_time(heard):
    heard.turn._listener.finished = False
    await heard.turn.handle_user_turn_started()
    await send(heard.turn, STARTS, STOPS, says("I want to"))
    await asyncio.sleep(0.07)
    assert "speak" not in heard.did
    await send(heard.turn, STARTS)  # They carry on, so nothing is said yet.
    await asyncio.sleep(0.14)
    assert "speak" not in heard.did
    heard.turn._listener.finished = True
    await send(heard.turn, STOPS, says("see a doctor"))
    await asyncio.sleep(0.08)
    assert heard.did[2:] == ["I want to see a doctor", "prepare", "speak"]


async def test_words_that_arrive_late_are_waited_for(heard):
    await heard.turn.handle_user_turn_started()
    await send(heard.turn, STARTS, STOPS)
    await asyncio.sleep(0.07)
    assert heard.did == []
    await send(heard.turn, says("Yes"))
    await asyncio.sleep(0.03)
    assert heard.did == ["Yes", "prepare", "speak"]


async def test_a_noise_without_words_ends_quietly(heard):
    await heard.turn.handle_user_turn_started()
    await send(heard.turn, STARTS, STOPS)
    await asyncio.sleep(0.16)
    assert heard.did == ["end"]


async def test_the_reply_is_prepared_again_if_the_language_changed(heard):
    async def settled():
        await heard.turn.prepare_again()

    heard.turn.settled = settled
    await heard.turn.handle_user_turn_started()
    await send(heard.turn, STARTS, STOPS, says("Mujhe madad chahiye"))
    await asyncio.sleep(0.08)
    assert heard.did[1:] == ["prepare", "drop", "prepare", "speak"]


@pytest.fixture
def interrupted(monkeypatch):
    monkeypatch.setattr("worker.turns._LONG_SOUND", 0.04)
    monkeypatch.setattr("worker.turns._JUST_STARTED", 0)
    did = []
    start = TurnStart()
    start._task_manager = Tasks()

    async def begin(**_):
        did.append("begin")
        await start.handle_user_turn_started()

    async def ignore():
        did.append("ignore")

    start.report_user_turn_started, start.trigger_reset_aggregation = begin, ignore
    return SimpleNamespace(start=start, did=did)


async def test_only_words_or_long_speech_interrupt_purti(interrupted):
    start, did = interrupted.start, interrupted.did
    await send(start, BotStartedSpeakingFrame(), STARTS, STOPS, says("Hmm."))
    await asyncio.sleep(0.06)
    assert did == ["ignore"]
    await send(start, STARTS, STOPS, says("Stop"))
    assert did == ["ignore", "begin"]
    await start.handle_user_turn_stopped()
    await send(start, STARTS)
    await asyncio.sleep(0.06)
    assert did == ["ignore", "begin", "begin"]


async def test_only_words_interrupt_purti_when_it_hears_itself(interrupted):
    start, did = interrupted.start, interrupted.did
    start.needs_words = True
    await send(start, BotStartedSpeakingFrame(), STARTS)
    await asyncio.sleep(0.06)
    assert did == []
    await send(start, STOPS, says("Stop"))
    assert did == ["begin"]


async def test_speech_starts_a_turn_at_once_while_purti_is_quiet(interrupted):
    await send(interrupted.start, STARTS)
    assert interrupted.did == ["begin"]


@pytest.mark.parametrize("text", ["Hmm.", "mm, mm", "ಹ್ಮ್", "हम्म"])
def test_hums(text):
    assert is_hum(text)


@pytest.mark.parametrize("text", ["ಹೂಂ", "हूँ", "Haan", "Yes", "No", "ಆಯ್ತು", "", "Ok"])
def test_answers_are_not_hums(text):
    assert not is_hum(text)


def test_every_piece_of_a_tool_call_is_read():
    pieces = [
        {"index": 0, "id": "c1", "type": "function", "function": {"name": "speak"}},
        {"index": 0, "function": {"arguments": '{"'}},
    ]
    delta = {"role": "assistant", "content": None, "tool_calls": pieces}
    chunk = ChatCompletionChunk.model_validate(
        {"id": "1", "created": 0, "model": "m", "object": "chat.completion.chunk"}
        | {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
    )
    calls = [part.choices[0].delta.tool_calls for part in _one_tool_call_each(chunk)]
    assert [len(one) for one in calls] == [1, 1]
    assert calls[0][0].function.name == "speak" and calls[1][0].function.arguments == '{"'


@pytest.mark.parametrize(
    ("text", "spoken"),
    [
        ("ಇದು 650 ರೂಪಾಯಿ.", "ಇದು ಆರುನೂರ ಐವತ್ತು ರೂಪಾಯಿ."),
        ("ಸಂಜೆ 7:00 ಗಂಟೆಗೆ ಬನ್ನಿ", "ಸಂಜೆ 7 ಗಂಟೆಗೆ ಬನ್ನಿ"),
        ("ಸಂಜೆ 7:00 ಕ್ಕೆ ಇದೆ", "ಸಂಜೆ 7 ಗಂಟೆಗೆ ಇದೆ"),
        ("ಒಟ್ಟು 2,350", "ಒಟ್ಟು 2 ಸಾವಿರದ ಮುನ್ನೂರ ಐವತ್ತು"),
        ("ಒಟ್ಟು 1,10,250.", "ಒಟ್ಟು 1 ಲಕ್ಷದ 10 ಸಾವಿರದ ಇನ್ನೂರ ಐವತ್ತು."),
    ],
)
async def test_kannada_amounts_are_spoken_in_full(text, spoken):
    assert await speakable(text) == spoken


@pytest.mark.parametrize(
    "text",
    [
        "It costs 650 rupees",
        "ಫೋನ್ 9876543210",
        "ಸಮಯ 4:50, ದಿನ 28/12/2026",
        "ಒಟ್ಟು 1050, 657, 50, 600 ಮತ್ತು 12.650",
        "ರೈಲು KA-650",
        "ಟ್ರೈನ್ 7:00 PM ಗೆ ಇದೆ",
    ],
)
async def test_everything_else_is_left_to_the_voice(text):
    assert await speakable(text) == text


@pytest.mark.parametrize(
    ("text", "spoken"),
    [
        ('Tick "Less than SEK 25 000".', 'Tick "Less than SEK 25,000".'),
        ("यह SEK 250 001 - 500 000 वाला विकल्प है।", "यह SEK 250,001 - 500,000 वाला विकल्प है।"),
        ("ಸುಮಾರು 1 000 000 ಜನ", "ಸುಮಾರು 1,000,000 ಜನ"),
        ("It costs 1\u00a0250 EUR or €\u202f12 500.", "It costs 1,250 EUR or €12,500."),
        ("About 25 000 people", "About 25,000 people"),
    ],
)
async def test_amounts_with_spaces_are_spoken_as_one_number(text, spoken):
    assert (await speakable(text)).replace("€\u202f", "€") == spoken


@pytest.mark.parametrize(
    "text",
    [
        "Bengaluru 560 001",
        "Mysuru 570 000",
        "Call 1800 123 000",
        "Call +91 98 765 000",
        "Your PNR is 482 913 000 1",
        "Platform 2 123 metres on",
        "On 29 12 2026 at 10 300 people came",
    ],
)
async def test_codes_and_phone_numbers_with_spaces_stay_as_they_are(text):
    assert await speakable(text) == text
