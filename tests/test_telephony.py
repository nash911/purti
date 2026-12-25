from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient
from test_db import FakeBackend
from twilio.request_validator import RequestValidator

from app.main import create_app
from app.routers.telephony import _elder_with_number
from purti_shared.config import Settings
from purti_shared.db import ResilientStore
from purti_shared.stream_tokens import create_stream_token, is_valid_stream_token

FORM = {"CallSid": "CA1", "From": "+15005550006", "To": "+15005550001"}


@pytest.fixture
def settings():
    return Settings(
        public_api_url="https://api.example",
        public_voice_ws_url="wss://voice.example",
        internal_api_token="internal",
        twilio_auth_token="twilio",
    )


@pytest.fixture
def store():
    return ResilientStore(None)


@pytest.fixture
def post(settings, store):
    client = TestClient(create_app(settings, store))

    def send(path, form, token="twilio"):
        signature = RequestValidator(token).compute_signature(f"https://api.example{path}", form)
        return client.post(path, data=form, headers={"X-Twilio-Signature": signature})

    return send


async def test_inbound_call_connects_to_the_voice_worker(post, settings, store):
    elder = await store.insert(
        "elders", {"phone_e164": FORM["From"], "preferred_language": "hi-IN", "full_name": "X"}
    )
    response = post("/telephony/inbound", FORM)
    stream = ElementTree.fromstring(response.text).find("./Connect/Stream")
    parameters = {item.get("name"): item.get("value") for item in stream}

    [call] = (await store.fetch("calls")).rows
    assert stream.get("url") == f"wss://voice.example/ws/telephony/{call['id']}"
    assert is_valid_stream_token(settings, call["id"], parameters["token"])
    assert parameters["language"] == "hi-IN"
    assert (call["elder_id"], call["channel"]) == (elder["id"], "phone_inbound")
    assert (call["caller_number"], call["external_attempt_id"]) == (FORM["From"], "CA1")


async def test_unknown_callers_get_a_profile_unless_the_database_is_down(settings):
    """An in-memory store looks the same as an outage: the caller may already have a profile."""
    assert await _elder_with_number(ResilientStore(None), FORM["From"]) is None

    store = ResilientStore(FakeBackend())
    first = await _elder_with_number(store, FORM["From"])
    assert await _elder_with_number(store, FORM["From"]) == first
    for hidden in ("+266696687", "anonymous", ""):
        assert await _elder_with_number(store, hidden) is None


def test_requests_not_signed_by_twilio_are_refused(post):
    assert post("/telephony/inbound", FORM, token="wrong").status_code == 403
    assert post("/telephony/status", FORM, token="wrong").status_code == 403


def test_unconfigured_telephony_is_refused():
    client = TestClient(create_app(Settings(), ResilientStore(None)))
    assert client.post("/telephony/inbound", data=FORM).status_code == 503


@pytest.mark.parametrize(("reported", "saved"), [("no-answer", "no_answer"), ("ringing", "active")])
async def test_final_status_is_saved(post, store, reported, saved):
    await store.insert("calls", {"external_attempt_id": "CA1", "status": "active"})
    assert post("/telephony/status", {"CallSid": "CA1", "CallStatus": reported}).status_code == 204
    assert (await store.fetch("calls")).rows[0]["status"] == saved


def test_stream_tokens(settings, monkeypatch):
    token = create_stream_token(settings, "call-1")
    assert is_valid_stream_token(settings, "call-1", token)
    assert not is_valid_stream_token(settings, "call-2", token)
    for bad in ("", ".", "9999999999.bad", "²." + token.partition(".")[2]):
        assert not is_valid_stream_token(settings, "call-1", bad)
    assert not is_valid_stream_token(Settings(), "call-1", token)
    monkeypatch.setattr("time.time", lambda: 9_999_999_999)
    assert not is_valid_stream_token(settings, "call-1", token)
