import litellm
import pytest

from purti_shared.config import Settings
from purti_shared.llm import chat
from purti_shared.sarvam_translate import split_text


def reply(text):
    return litellm.ModelResponse(choices=[{"message": {"role": "assistant", "content": text}}])


async def test_reasoning_is_really_off_and_fallback_is_used(monkeypatch):
    requests = []

    async def fake(**request):
        requests.append(request)
        if request["model"] == "sarvam/sarvam-105b":
            raise ConnectionError
        return reply("ok")

    monkeypatch.setattr(litellm, "acompletion", fake)
    assert await chat(Settings(sarvam_api_key="k"), [{"role": "user", "content": "hi"}]) == "ok"
    assert requests[0]["extra_body"] == {"reasoning_effort": None}
    assert requests[1]["model"] == "sarvam/sarvam-105b-conversations"
    assert "extra_body" not in requests[1]


async def test_failure_of_every_model_is_raised(monkeypatch):
    async def fake(**_):
        raise ConnectionError

    monkeypatch.setattr(litellm, "acompletion", fake)
    with pytest.raises(ConnectionError):
        await chat(Settings(sarvam_api_key="k"), [])


@pytest.mark.parametrize(
    ("text", "limit", "expected"),
    [
        ("One. Two. Three.", 9, ["One. Two.", "Three."]),
        ("एक। दो।", 4, ["एक।", "दो।"]),
        ("aaa bbb ccc", 7, ["aaa bbb", "ccc"]),
        ("abcdefgh", 3, ["abc", "def", "gh"]),
        ("  \n ", 10, []),
    ],
)
def test_split_text(text, limit, expected):
    assert split_text(text, limit) == expected
