import importlib.util
import threading
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).parent.parent
spec = importlib.util.spec_from_file_location("frontend_server", ROOT / "frontend/server.py")
frontend_server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(frontend_server)


@pytest.fixture
def url(monkeypatch):
    monkeypatch.setenv("PUBLIC_API_URL", "https://api.example")
    monkeypatch.setenv("SARVAM_API_KEY", "do-not-leak")
    server = frontend_server.create_server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_pages(url):
    assert httpx.get(f"{url}/health").json() == {"status": "ok", "service": "frontend"}
    assert "Purti" in httpx.get(url).text


def test_config_exposes_only_public_values(url):
    body = httpx.get(f"{url}/config.js").text
    assert "https://api.example" in body
    assert "do-not-leak" not in body


def test_files_outside_static_are_not_served(url):
    assert httpx.get(f"{url}/%2e%2e/server.py").status_code == 404
