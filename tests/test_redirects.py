"""The core's redirects reach the browser on .org (2026-12-08, one address per page).

urllib followed a redirect inside this app, so .org served a retired page's successor at the retired address
(GET /library.html showed the console's page at /library.html, measured on the box), and once the core sends a
bare /x to /x.html, .org would have kept both addresses. A passed-through request's redirect is now handed back
with its Location. The composed doors, which read JSON, still follow. Over real sockets: the opener is the
thing under test, so urlopen is not stood in for here.
"""
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from nh_org import serve
from nh_org.core_client import CoreClient, HttpTransport


class _Core(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    MOVES = {"/golf": (301, "/golf.html"), "/library.html": (301, "/"), "/today": (302, "/card/today"),
             "/moved.json": (302, "/seals")}

    def _send(self, status, ctype, body, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in self.MOVES:
            status, where = self.MOVES[path]
            q = self.path[len(path):]
            return self._send(status, "text/html", b"moved", {"Location": where + q})
        if path == "/seals":
            return self._send(200, "application/json", b'{"minted": 7}')
        return self._send(200, "text/html; charset=utf-8", f"<page {path}>".encode())

    def log_message(self, *a):
        pass


@pytest.fixture
def core(monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Core)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setenv("NH_CORE_URL", base)
    monkeypatch.setenv("NH_VERIFY_URL", base)
    yield base
    srv.shutdown()


def _client(base):
    return CoreClient(HttpTransport(base_url=base, retries=0))


def test_a_passed_through_redirect_is_handed_back_with_its_location(core):
    status, ctype, body, headers = serve.handle("GET", "/golf", "hole=3", client=_client(core))
    assert (status, headers) == (301, {"Location": "/golf.html?hole=3"})
    status, _, _, headers = serve.handle("GET", "/library.html", client=_client(core))
    assert (status, headers) == (301, {"Location": "/"})       # was: the successor's page at the old address
    status, _, _, headers = serve.handle("GET", "/today", client=_client(core))
    assert (status, headers) == (302, {"Location": "/card/today"})
    # a page that does not move is served as before, with no fourth element
    assert serve.handle("GET", "/golf.html", client=_client(core)) == (200, "text/html; charset=utf-8",
                                                                         b"<page /golf.html>")


def test_the_browser_sees_the_redirect(core):
    app = ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(gate=True))
    threading.Thread(target=app.serve_forever, daemon=True).start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", app.server_address[1], timeout=10)
        c.request("GET", "/golf?hole=3")
        r = c.getresponse()
        r.read()
        assert r.status == 301 and r.getheader("Location") == "/golf.html?hole=3"
        c.close()
    finally:
        app.shutdown()


def test_the_composed_doors_still_follow(core):
    """Only a passed-through request is handed back: a composed door reads JSON and follows as before."""
    t = HttpTransport(base_url=core, retries=0)
    assert t.get("/moved.json") == {"minted": 7}
    assert json.loads(t.passthrough("GET", "/seals")[2]) == {"minted": 7}
