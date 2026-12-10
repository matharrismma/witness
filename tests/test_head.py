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
        if self.headers.get("if-none-match") == 'W/"1"' and "page" in self.path:
            self.send_response(304)
            self.send_header("ETag", 'W/"1"')
            self.end_headers()
            return
        status = 404 if "gone" in self.path else 200
        self.send_response(status)
        self.send_header("ETag", 'W/"1"')
        self.send_header("Cache-Control", "no-cache")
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


def test_a_page_the_reader_has_is_not_sent_again(org):
    got = org("GET", "/page.html")
    assert got[0] == 200 and got[1]["etag"] == 'W/"1"' and got[1]["cache-control"] == "no-cache"
    again = org("GET", "/page.html", **{"If-None-Match": 'W/"1"'})
    assert again[0] == 304 and again[2] == b"" and again[1]["etag"] == 'W/"1"'
    assert org("GET", "/page.html")[2] == b"<page>"           # the same connection goes on


@pytest.mark.parametrize("length, status", [("-1", 400), ("abc", 400), ("99999999", 413)])
def test_a_body_that_cannot_be_read_is_refused_at_once(org, length, status):
    got = org("POST", "/console", **{"Content-Length": length})
    assert got[0] == status and got[1]["connection"] == "close"


def test_a_chunked_body_is_refused_rather_than_read_as_empty(org):
    assert org("POST", "/console", **{"Transfer-Encoding": "chunked"})[0] == 411


def test_the_server_names_no_language_version(org):
    assert "Python" not in org("GET", "/bible.html")[1]["server"]
