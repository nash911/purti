"""Phone calls that a visitor asks for, link codes, and the simulated family alert."""

import inspect
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import telephony
from purti_shared.config import Settings
from purti_shared.db import ResilientStore
from worker.link_codes import Keypad, LinkCodes, PhoneSerializer
from worker.panel import Panels
from worker.state import Call
from worker.tools.emergency import emergency_tool

# A usual placeholder. Nothing is dialled here.
NUMBER = "+919876543210"
ASK = {"phone": NUMBER, "session_id": "session-1", "language": "hi-IN"}
INTERNAL = {"X-Internal-Token": "internal"}


@pytest.fixture
def twilio(monkeypatch):
    """Notes what Twilio is asked to do, instead of doing it."""
    asked = SimpleNamespace(calls=[], messages=[])

    def create_call(**details):
        asked.calls.append(details)
        return SimpleNamespace(sid="CA1")

    client = SimpleNamespace(
        calls=SimpleNamespace(create=create_call),
        messages=SimpleNamespace(create=lambda **details: asked.messages.append(details)),
    )
    monkeypatch.setattr(telephony, "Client", lambda *_: client)
    return asked


@pytest.fixture
def store():
    return ResilientStore(None)


@pytest.fixture
def client(store, twilio):
    settings = Settings(
        internal_api_token="internal",
        twilio_account_sid="AC1",
        twilio_auth_token="twilio",
        purti_phone_number="+15005550006",
        woz_third_party_number="+15005550001",
    )
    return TestClient(create_app(settings, store))


async def test_a_visitor_is_called_and_the_page_follows(client, store, twilio):
    answer = client.post("/api/callback", json=ASK | {"phone": "98765 43210"})
    assert answer.status_code == 202 and "98765" not in answer.text
    [call] = twilio.calls
    assert call["to"] == NUMBER
    assert 'value="session-1"' in call["twiml"] and 'value="hi-IN"' in call["twiml"]
    [row] = (await store.fetch("calls")).rows
    assert (row["channel"], row["session_id"], row["external_attempt_id"]) == (
        *("callback", "session-1"),
        "CA1",
    )


@pytest.mark.parametrize(
    "phone",
    ["+15005550006", "+442079460000", "12345", "abc", "", "+91 1800 123 4567", "+91 112"],
)
def test_other_countries_and_special_numbers_are_refused(client, twilio, phone):
    assert client.post("/api/callback", json=ASK | {"phone": phone}).status_code == 422
    assert not twilio.calls


def test_nobody_can_be_called_again_and_again(client, twilio):
    for n in range(5):  # The same number, from different browsers.
        client.post("/api/callback", json=ASK | {"session_id": f"session-{n}"})
    assert len(twilio.calls) == 3
    for n in range(5):  # The same browser, with different numbers.
        client.post("/api/callback", json=ASK | {"phone": f"+91987654322{n}"})
    assert len(twilio.calls) == 3 + 2  # The first of those five came from session-1 before.
    for n in range(20):
        client.post(
            "/api/callback", json={"phone": f"+9198765433{n:02}", "session_id": f"visitor-{n}"}
        )
    assert len(twilio.calls) == 10  # All from one address.


def test_the_agents_own_path_cannot_choose_a_number():
    assert list(inspect.signature(telephony.place_third_party_call).parameters) == [
        "settings",
        "call_id",
    ]


def test_callbacks_need_a_phone_number_for_purti():
    client = TestClient(create_app(Settings(), ResilientStore(None)))
    assert client.post("/api/callback", json=ASK).status_code == 503
    assert client.get("/api/qr").status_code == 503


def test_the_qr_code_is_a_picture(client):
    answer = client.get("/api/qr")
    assert answer.headers["content-type"] == "image/svg+xml" and b"<svg" in answer.content


@pytest.mark.parametrize(
    ("channel", "column", "sent"),
    [
        ("phone_inbound", "caller_number", True),
        ("callback", "callee_number", True),
        ("browser", "caller_number", False),
        ("outbound_third_party", "callee_number", False),
    ],
)
async def test_an_alert_only_goes_to_the_person_on_the_call(
    client, store, twilio, channel, column, sent
):
    call_id = str(uuid4())
    await store.insert("calls", {"id": call_id, "channel": channel, column: NUMBER})
    for _ in range(2):
        client.post("/internal/emergency-alert", json={"call_id": call_id}, headers=INTERNAL)
    assert [message["to"] for message in twilio.messages] == [NUMBER] * sent
    assert all("SIMULATED ALERT" in message["body"] for message in twilio.messages)
    body = {"call_id": call_id, "number": "+15005550009"}
    assert client.post("/internal/emergency-alert", json=body, headers=INTERNAL).status_code == 422
    assert client.post("/internal/emergency-alert", json={"call_id": call_id}).status_code == 401


@pytest.fixture
def shown(monkeypatch):
    messages = []
    show = lambda _, session, message: messages.append((session, message))  # noqa: E731
    monkeypatch.setattr(Panels, "show", show)
    return messages


async def test_a_phone_call_can_be_linked_to_the_page(shown):
    call = Call(str(uuid4()), "phone-call", "en-IN", ResilientStore(None), panels=Panels())
    call.transcript = [{"role": "agent", "text": "Namaste", "lang": "en-IN"}]
    codes = LinkCodes()
    old, code = codes.issue("session-1"), codes.issue("session-1")
    serializer = PhoneSerializer("MZ1", params=PhoneSerializer.InputParams(auto_hang_up=False))
    serializer.keypad = Keypad(call, codes)
    for key in f"{old}12#{code}":
        event = f'{{"event": "dtmf", "dtmf": {{"digit": "{key}"}}}}'
        assert await serializer.deserialize(event) == []
    assert call.session_id == "session-1"
    assert [message["text"] for _, message in shown] == [None, "Namaste"]
    assert codes.redeem(code) is None  # Each code works once.


async def test_codes_cannot_be_guessed_for_long():
    call = Call(str(uuid4()), "phone-call", "en-IN", ResilientStore(None))
    codes = LinkCodes()
    code = codes.issue("session-1")
    wrong = f"{(int(code) + 1) % 1_000_000:06}"
    keypad = Keypad(call, codes)
    for key in wrong * 3 + code:
        await keypad.press(key)
    assert call.session_id == "phone-call"


async def test_family_is_alerted_once_and_only_when_it_matters(shown):
    call = Call(str(uuid4()), "session-1", "en-IN", ResilientStore(None), panels=Panels())
    tool = emergency_tool(call, Settings())
    for severity in ("low", "high", "critical"):
        result = await tool.run("health_scare", severity, "My chest hurts")
        assert result["family_contacted"] is False
    await call.finish_saving()
    assert [message["payload"]["alert"] for _, message in shown] == [False, True, False]
    flags = (await call.store.fetch("emergency_flags")).rows
    assert [flag["notification_status"] for flag in flags if "notification_status" in flag] == [
        "panel_shown"
    ]
