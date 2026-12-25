import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from purti_shared.config import Settings
from purti_shared.db import ResilientStore

DEMO_ID = "00000000-0000-0000-0000-00000000de30"
OTHER_ID = "11111111-1111-1111-1111-111111111111"


class ElderBackend:
    down = False

    async def select(self, table, filters, order_by, desc, limit):
        if self.down:
            raise ConnectionError
        rows = [
            {"id": DEMO_ID, "full_name": "Lakshmi (demo)", "phone_e164": "+910000000000"},
            {"id": OTHER_ID, "full_name": "Someone else"},
        ]
        return [row for row in rows if filters.get("id") in (None, row["id"])]


@pytest.fixture
def backend():
    return ElderBackend()


@pytest.fixture
def client(backend):
    settings = Settings(internal_api_token="secret-token", app_env="production")
    with TestClient(create_app(settings, ResilientStore(backend, cooldown=0))) as client:
        yield client


def test_health(client, backend):
    assert client.get("/health").json() == {"status": "ok", "service": "api", "db": "ok"}
    backend.down = True
    response = client.get("/health")
    assert (response.status_code, response.json()["db"]) == (200, "error")


def test_demo_elder_is_public_without_the_phone_number(client):
    body = client.get(f"/api/elders/{DEMO_ID}").json()
    assert body["full_name"] == "Lakshmi (demo)"
    assert "phone_e164" not in body


def test_other_elders_need_the_internal_token(client):
    url = f"/api/elders/{OTHER_ID}"
    assert client.get(url).status_code == 404
    assert client.get(url, headers={"X-Internal-Token": "wrong"}).status_code == 404
    assert client.get(url, headers={"X-Internal-Token": "secret-token"}).status_code == 200


def test_unknown_elder_and_outage_are_reported_differently(client, backend):
    headers = {"X-Internal-Token": "secret-token"}
    url = "/api/elders/22222222-2222-2222-2222-222222222222"
    assert client.get(url, headers=headers).status_code == 404
    backend.down = True
    assert client.get(url, headers=headers).status_code == 503


def test_only_the_website_may_call_the_api_from_a_browser(client):
    def allowed(origin):
        response = client.get("/health", headers={"Origin": origin})
        return response.headers.get("access-control-allow-origin")

    assert allowed("https://evil.example") is None
    assert allowed("http://localhost:8080") == "http://localhost:8080"
