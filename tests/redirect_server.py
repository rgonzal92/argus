"""A recording HTTP server on a loopback address, for the network layer's redirect tests.

`/r<code>?to=<url>` answers with that redirect status and Location (`?to=hex:<hex>` names the Location in hex, so
nothing in the first URL spells it), `/html?fetch=<url>` with a page that fetches the URL, `/sse` with an event
stream that sends one event and stays open; anything else answers 200 'ok'. Every request it receives is kept in
`hits`. It listens on the loopback address it is given, so '127.0.0.1' and '127.0.0.2' are two origins, one of which
can be staging and the other not. Addresses, not names: a direct request (Playwright's APIRequestContext) looks a
name such as 'localhost' up for IPv6 and IPv4 and waits for both, and a corporate resolver can sit on the IPv6 query
past the request's timeout."""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@dataclass(frozen=True)
class Hit:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


@dataclass
class Server:
    origin: str
    hits: list[Hit] = field(default_factory=list)

    def url(self, path: str) -> str:
        return self.origin + path


class _Handler(BaseHTTPRequestHandler):
    server: "_Http"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _answer(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.server.record.hits.append(Hit(self.command, self.path, headers, body))
        status, extra, payload = 200, {"content-type": "text/plain"}, b"ok"
        if self.path.startswith("/r") and "?to=" in self.path:
            if self.path.startswith("/r302slow"):
                time.sleep(2.2)
            to = self.path.split("?to=", 1)[1]
            location = bytes.fromhex(to[4:]).decode() if to.startswith("hex:") else to
            status, extra, payload = int(self.path[2:5]), {"location": location}, b""
        elif self.path in ("/sse", "/unfinished"):
            self._stream()
            return
        elif self.path.startswith("/current?"):
            extra, payload = {"content-type": "application/json"}, b'{"agencyId":"north"}'
        elif self.path == "/picker":
            extra = {"content-type": "text/html"}
            payload = b"""<button>Menu</button><script>
            fetch('/current?agencyId='+sessionStorage.getItem('activeAgency:7'))
            </script>"""
        elif self.path.startswith("/html?fetch="):  # a page that calls the given URL as soon as it loads
            extra, payload = {"content-type": "text/html"}, f"<script>fetch({self.path[12:]!r})</script>".encode()
        self.send_response(status)
        for k, v in {**extra, "access-control-allow-origin": "*", "access-control-allow-headers": "*"}.items():
            self.send_header(k, v)
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _stream(self) -> None:
        """One event, then a comment line every 100 ms for up to 20 s: a stream whose body never ends on its own."""
        self.send_response(200)
        mime = "text/event-stream" if self.path == "/sse" else "text/plain"
        for k, v in {"content-type": mime, "cache-control": "no-cache"}.items():
            self.send_header(k, v)
        self.send_header("access-control-allow-origin", "*")
        self.end_headers()
        try:
            self.wfile.write(b"data: hello\n\n")
            for _ in range(200):
                self.wfile.flush()
                time.sleep(0.1)
                self.wfile.write(b": keep-alive\n\n")
        except OSError:  # the client went away
            return

    do_GET = do_POST = do_PUT = do_DELETE = do_OPTIONS = _answer


class _Http(ThreadingHTTPServer):
    record: Server


@contextmanager
def serving(host: str) -> Iterator[Server]:
    httpd = _Http((host, 0), _Handler)
    httpd.record = Server(f"http://{host}:{httpd.server_address[1]}")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.record
    finally:
        httpd.shutdown()
        httpd.server_close()
