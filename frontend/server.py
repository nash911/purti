"""Serves the static site, plus /health and /config.js. Uses only the standard library."""

import json
import os
import re
from functools import partial
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATIC_DIR = Path(__file__).parent / "static"

# Everything listed here is visible to anyone who opens the site. Never add secrets.
PUBLIC_VARIABLES = (
    "PUBLIC_API_URL",
    "PUBLIC_VOICE_WS_URL",
    "PURTI_PHONE_NUMBER",
    "DEMO_WINDOW_START_IST",
    "DEMO_WINDOW_END_IST",
)


def config_js() -> str:
    config = {name: os.environ.get(name, "") for name in PUBLIC_VARIABLES}
    return f"window.PURTI_CONFIG = {json.dumps(config)};\n"


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self) -> None:
        if not self._send_generated() and not self._send_part():
            super().do_GET()

    def do_HEAD(self) -> None:
        if not self._send_generated():
            super().do_HEAD()

    def _send_generated(self) -> bool:
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send("application/json", json.dumps({"status": "ok", "service": "frontend"}))
        elif path == "/config.js":
            self._send("text/javascript; charset=utf-8", config_js())
        else:
            return False
        return True

    def _send_part(self) -> bool:
        """Answer a request for part of a file. Safari only plays videos from servers that can."""
        wanted = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        path = Path(self.translate_path(self.path))
        if not wanted or not any(wanted.groups()) or not path.is_file():
            return False
        size = path.stat().st_size
        first, last = wanted.groups()
        start = int(first) if first else max(0, size - int(last))
        end = min(int(last), size - 1) if first and last else size - 1
        if start > end:
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        self.send_response(HTTPStatus.PARTIAL_CONTENT)
        self.send_header("Content-Type", self.guess_type(str(path)))
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with path.open("rb") as file:
            file.seek(start)
            self.wfile.write(file.read(end - start + 1))
        return True

    def _send(self, content_type: str, text: str) -> None:
        body = text.encode()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def list_directory(self, path):
        self.send_error(HTTPStatus.NOT_FOUND)

    def end_headers(self) -> None:
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        super().end_headers()


def create_server(port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("0.0.0.0", port), partial(Handler, directory=str(STATIC_DIR)))


if __name__ == "__main__":
    server = create_server(int(os.environ.get("PORT", "8080")))
    print(f"Serving on port {server.server_port}", flush=True)
    server.serve_forever()
