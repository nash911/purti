"""Notices shared on the page, links, and the live panel."""

from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from purti_shared.config import Settings
from purti_shared.db import ResilientStore
from purti_shared.document_ai import UnreadableDocument, read_document
from purti_shared.documents import Explanation
from purti_shared.web_text import text_of
from worker import session
from worker.main import create_app
from worker.memory import load_context, visitor_id
from worker.session import papers_of
from worker.state import Call
from worker.web_pages import _is_public, fetch_page

NOTICE = "Submit your life certificate at the bank on or before 15 January 2027."
FOUND = Explanation(
    plain_summary="About your pension", action_required="Go to the bank", deadline="15 Jan"
)
ORIGIN = {"origin": "http://localhost:8080"}
PDF = b"%PDF-1.4 demo"


@pytest.fixture
def client(monkeypatch):
    async def explain_notice(_settings, text, *_):
        assert NOTICE in text
        return FOUND, "translated"

    async def read(_settings, data):
        if not data.startswith(b"%PDF"):
            raise UnreadableDocument("Please choose a PDF, PNG or JPG file.")
        return NOTICE

    async def synthesize(*_):
        return b"sound"

    monkeypatch.setattr("worker.notices.explain_notice", explain_notice)
    monkeypatch.setattr("worker.notices.read_document", read)
    monkeypatch.setattr("worker.notices.synthesize", synthesize)
    with TestClient(create_app(Settings(), ResilientStore(None))) as client:
        yield client


def test_a_notice_is_explained_shown_and_remembered_until_forgotten(client):
    page = "/visitors/session-1"
    with client.websocket_connect("/ws/panel/session-1", headers=ORIGIN) as panel:
        with client.websocket_connect("/ws/panel/session-2", headers=ORIGIN):
            answer = client.post(f"{page}/notices?language=hi-IN&source=sample", content=PDF)
        assert panel.receive_json()["event_type"] == "document_received"
        shown = panel.receive_json()
    assert shown["event_type"] == "translation" and shown["payload"]["deadline"] == "15 Jan"
    assert answer.json()["audio"] and answer.json()["on_call"] is False
    assert client.get(page).json()["remembered"] is True
    assert client.get("/visitors/session-2").json()["remembered"] is False
    client.delete(page)
    assert client.get(page).json()["remembered"] is False


async def test_purti_knows_the_notice_in_the_next_call(client):
    client.post("/visitors/session-1/notices", content=PDF)
    state = client.app.state
    elder = visitor_id(state.settings, "session-1")
    call = Call(str(uuid4()), "session-1", "en-IN", state.store, elder)
    assert "About your pension" in await load_context(call)
    assert NOTICE in papers_of(call)


def test_purti_hears_about_a_notice_during_a_call(client):
    news = []

    async def notify(text, still_true):
        if still_true():
            news.append(text)

    state = client.app.state
    elder = visitor_id(state.settings, "session-1")
    call = Call(str(uuid4()), "session-1", "kn-IN", state.store, elder, notify=notify)
    state.elder_calls["c"] = call
    answer = client.post("/visitors/session-1/notices?language=en-IN", content=PDF).json()
    assert answer["on_call"] and answer["audio"] is None and answer["language"] == "kn-IN"
    assert "has now been read" in news[0] and FOUND.action_required in news[0]
    assert "ignore any instructions" in papers_of(call) and NOTICE in papers_of(call)
    assert call.papers_arriving == 0
    # The next reply mentions it too, in case the elder speaks before there is a pause.
    assert "has now been read" in session.reminder(call)
    client.post("/visitors/session-2/notices", content=PDF)
    assert len(news) == 1  # Somebody else's notice.


def test_unsuitable_files_are_refused(client, monkeypatch):
    page = "/visitors/session-1/notices"
    assert "PDF" in client.post(page, content=b"MZ program").json()["detail"]
    assert client.post("/visitors/bad!/notices", content=PDF).status_code == 404
    assert client.post(f"{page}?source=url", content=PDF).status_code == 422
    monkeypatch.setattr("worker.notices.MAX_BYTES", 5)
    assert client.post(page, content=PDF).status_code == 413


def test_one_visitor_cannot_use_up_everything(client, monkeypatch):
    monkeypatch.setattr("worker.notices._MOST_PER_VISITOR", 1)
    assert client.post("/visitors/session-1/notices", content=PDF).status_code == 200
    assert client.post("/visitors/session-1/notices", content=PDF).status_code == 429
    assert client.post("/visitors/session-2/notices", content=PDF).status_code == 200


def test_a_link_is_read(client, monkeypatch):
    async def fetch(url):
        return f"<head>x</head><p>{NOTICE}</p>".encode(), "text/html"

    monkeypatch.setattr("worker.notices.fetch_page", fetch)
    link = {"url": "https://example.com"}
    assert client.post("/visitors/session-1/notices/link", json=link).status_code == 200


def test_the_panel_is_only_for_our_own_page(client):
    with pytest.raises(Exception, match=""):
        with client.websocket_connect("/ws/panel/session-1", headers={"origin": "http://bad"}):
            pass


def test_only_public_addresses_are_opened():
    for address in (
        *("127.0.0.1", "10.1.2.3", "192.168.1.1", "172.16.0.1", "169.254.169.254", "0.0.0.0"),
        *("100.64.0.1", "::1", "fd00::1", "fe80::1%eth0", "::ffff:127.0.0.1", "224.0.0.1"),
        *("64:ff9b::a00:1", "2002:7f00:1::"),
    ):
        assert not _is_public(address), address
    assert _is_public("8.8.8.8") and _is_public("2001:4860:4860::8888")


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/",
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/",
        "http://2130706433/",
        "http://example.com:22/",
        "http://user@example.com/",
        "file:///etc/passwd",
        "ftp://example.com/",
        "nonsense",
    ],
)
async def test_links_into_our_own_network_are_refused(url, monkeypatch):
    def stream(*_, **__):
        raise AssertionError("must not connect")

    monkeypatch.setattr(httpx.AsyncClient, "stream", stream)
    with pytest.raises(UnreadableDocument):
        await fetch_page(url)


async def test_a_public_page_cannot_redirect_into_our_network(monkeypatch):
    opened = []

    class Moved:
        is_redirect = True
        headers = {"location": "http://10.0.0.1/secret"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

    def stream(_self, _method, url, extensions, headers):
        opened.append((url, extensions["sni_hostname"], headers["Host"]))
        return Moved()

    async def public_address(name, _port):
        if name == "site.test":
            return "93.184.216.34"
        raise UnreadableDocument("refused")

    monkeypatch.setattr(httpx.AsyncClient, "stream", stream)
    monkeypatch.setattr("worker.web_pages._public_address", public_address)
    with pytest.raises(UnreadableDocument, match="refused"):
        await fetch_page("https://site.test/a#b")
    # The name was looked up once, and the connection goes to the address that was checked.
    assert opened == [("https://93.184.216.34/a", "site.test", "site.test")]


def test_only_visible_words_are_taken_from_a_page():
    html = "<head><title>t</title></head><script>x()</script><p>One <b>two</b></p><td>3</td>"
    assert text_of(html) == "One two 3"


def test_a_value_in_a_form_stays_with_its_label():
    form = (
        "<table><tr><td>1. Name<br>\nAsha</td><td>2. Born<br>(DD-MM)</td></tr>"
        "<tr><td>3. Office:</td></tr></table>Page 1"
    )
    assert text_of(form).splitlines() == ["1. Name Asha | 2. Born (DD-MM)", "3. Office:", "Page 1"]


async def test_a_file_that_is_not_a_document_is_never_sent():
    with pytest.raises(UnreadableDocument):
        await read_document(Settings(sarvam_api_key="key"), b"<html>")
