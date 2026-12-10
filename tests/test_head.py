"""HEAD and the reader's Accept on .org (2026-12-10, the gaps review).

Every .org page answered HEAD with 501, which a link checker or an uptime monitor reads as a dead site; and a person at
a mistyped address met the core's JSON, because this app did not say the reader was a browser. Over real sockets, the
handler being the thing under test.
"""
import http.client
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from nh_org import serve

SEEN = []


class _Core(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _answer(self, body):
        SEEN.append((self.command, self.path, self.headers.get("accept")))
        if self.path == "/search?q=x" and self.command == "HEAD":
            self.send_response(501)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        status = 404 if "gone" in self.path else 200
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self._answer(b"<page>")

    do_HEAD = do_GET

    def log_message(self, *a):
        pass


@pytest.fixture
def org(monkeypatch):
    SEEN.clear()
    core = ThreadingHTTPServer(("127.0.0.1", 0), _Core)
    app = ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(gate=True))
    for s in (core, app):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{core.server_address[1]}"
    monkeypatch.setenv("NH_CORE_URL", base)
    monkeypatch.setenv("NH_VERIFY_URL", base)
    c = http.client.HTTPConnection("127.0.0.1", app.server_address[1], timeout=10)

    def ask(method, path, **headers):
        c.request(method, path, headers=headers)          # one connection throughout: a stray byte after a HEAD shows
        r = c.getresponse()
        return r.status, r.headers, r.read()
    yield ask
    c.close()
    app.shutdown()
    core.shutdown()


def test_head_answers_as_get_does_without_the_body(org):
    for path in ("/", "/bible.html", "/health", "/book", "/gone.html"):
        status, headers, body = org("HEAD", path)
        got = org("GET", path)
        assert (status, body, headers["content-type"]) == (got[0], b"", got[1]["content-type"]), path


def test_head_never_runs_an_engine_route(org):
    """The core is asked with HEAD, which it refuses for a route that computes; it is never asked with GET instead."""
    assert org("HEAD", "/search?q=x")[0] == 501
    assert [m for m, p, _ in SEEN if p.startswith("/search")] == ["HEAD"]


def test_the_core_hears_what_the_reader_takes(org):
    org("GET", "/gone", Accept="text/html,*/*;q=0.8")
    assert SEEN[-1] == ("GET", "/gone", "text/html,*/*;q=0.8")


def test_the_server_names_no_language_version(org):
    assert "Python" not in org("GET", "/bible.html")[1]["server"]
