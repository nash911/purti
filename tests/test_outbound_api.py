from datetime import datetime, time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.telephony import INDIA, third_party_window_is_open
from purti_shared.config import Settings
from purti_shared.db import ResilientStore

TOKEN = {"X-Internal-Token": "internal"}
ALL_DAY = {"demo_window_start_ist": time(0, 0), "demo_window_end_ist": time(0, 0)}


@pytest.fixture
def dialled(monkeypatch):
    calls = []

    class FakeClient:
        def __init__(self, *_):
            self.calls = self

        def create(self, **details):
            calls.append(details)
            return type("Call", (), {"sid": "CA1"})

    monkeypatch.setattr("app.services.telephony.Client", FakeClient)
    return calls


def client(**changes):
    values = {
        "internal_api_token": "internal",
        "twilio_account_sid": "AC1",
        "twilio_auth_token": "twilio",
        "purti_phone_number": "+15005550001",
        "woz_third_party_number": "+15005550006",
        **ALL_DAY,
        **changes,
    }
    return TestClient(create_app(Settings(**values), ResilientStore(None)))


def test_only_the_approved_number_can_be_called(dialled):
    api, call_id = client(), str(uuid4())
    for field in ("to", "number", "phone"):
        body = {"call_id": call_id, field: "+15005550009"}
        assert api.post("/internal/outbound-call", json=body, headers=TOKEN).status_code == 422
    assert dialled == []
    response = api.post("/internal/outbound-call", json={"call_id": call_id}, headers=TOKEN)
    assert response.status_code == 200
    assert [call["to"] for call in dialled] == ["+15005550006"]
    assert "5550006" not in response.text
    assert call_id in dialled[0]["twiml"]


@pytest.mark.parametrize("headers", [{}, {"X-Internal-Token": "wrong"}])
def test_internal_endpoints_need_the_token(dialled, headers):
    body = {"call_id": str(uuid4())}
    assert client().post("/internal/outbound-call", json=body, headers=headers).status_code == 401
    assert dialled == []


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"woz_third_party_number": None}, 503),
        ({"demo_window_start_ist": time(3, 0), "demo_window_end_ist": time(3, 0)}, 409),
        ({"max_third_party_calls_per_hour": 0}, 429),
    ],
)
def test_calls_are_refused(dialled, changes, status):
    body = {"call_id": str(uuid4())}
    response = client(**changes).post("/internal/outbound-call", json=body, headers=TOKEN)
    assert response.status_code == status
    assert dialled == []


def test_window_can_be_turned_off_for_development(dialled):
    closed = {"demo_window_start_ist": time(3, 0), "demo_window_end_ist": time(3, 0)}
    api = client(**closed, third_party_window_enforced=False)
    body = {"call_id": str(uuid4())}
    assert api.post("/internal/outbound-call", json=body, headers=TOKEN).status_code == 200
    assert len(dialled) == 1


@pytest.mark.parametrize(
    ("now", "is_open"), [((11, 59), False), ((12, 0), True), ((23, 59), True), ((0, 0), False)]
)
def test_window_is_noon_to_midnight_in_india(now, is_open):
    moment = datetime(2026, 12, 27, *now, tzinfo=INDIA)
    assert third_party_window_is_open(Settings(), moment) is is_open
