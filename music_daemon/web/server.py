# music_daemon/web/server.py
"""The local web page: a static front (static/) and a small JSON API, on 127.0.0.1 only.
api() holds the logic (tested without a server), serve() the I/O."""
import json
import logging
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from music_daemon.modules import stats

logger = logging.getLogger(__name__)

HOST = "127.0.0.1"  # never reachable from the network: the page writes to the database
STATIC = Path(__file__).parent / "static"
FILES = {  # the only files served: no path from the request ever reaches the disk
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


def allowed(method: str, host: str | None, content_type: str, port: int) -> bool:
    """Requests from another site open in the browser are refused: they name another host
    (DNS rebinding), or post a form or plain text (no CORS preflight)."""
    return host == f"{HOST}:{port}" and (method == "GET" or content_type == "application/json")


def api(config: dict, method: str, path: str, body: bytes = b"") -> tuple[int, dict | list]:
    """(HTTP status, JSON payload) for an API call."""
    if method == "GET" and path == "/api/stats":
        return 200, stats.collection_stats(Path(config["library"]["path"]))
    return 404, {"error": "not found"}


def serve(config: dict, port: int, open_browser: bool = True) -> int:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, data: bytes, kind: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _handle(self, method: str) -> None:
            if not allowed(method, self.headers.get("Host"), self.headers.get_content_type(), port):
                self._send(403, b'{"error": "forbidden"}', "application/json")
                return
            if method == "GET" and self.path in FILES:
                name, kind = FILES[self.path]
                self._send(200, (STATIC / name).read_bytes(), kind)
                return
            length = int(self.headers.get("Content-Length") or 0)
            status, payload = api(config, method, self.path, self.rfile.read(length))
            self._send(status, json.dumps(payload).encode(), "application/json")

        def do_GET(self) -> None:  # noqa: N802 (http.server naming)
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def log_message(self, fmt: str, *args) -> None:
            logger.debug("web: " + fmt, *args)

    # single threaded on purpose: one SQLite connection, one person at the page
    server = HTTPServer((HOST, port), Handler)
    url = f"http://{HOST}:{port}"
    logger.info("music_daemon on %s (Ctrl-C to stop)", url)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
