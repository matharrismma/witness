"""How the app asks the engine, and what it carries (2026-12-10). Over real sockets: the faults were on the wire."""
import http.client
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from nh_org import serve
from nh_org.core_client import CoreUnavailable, HttpTransport


class _Engine(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _any(self):
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        self.server.seen.append((self.command, self.path, body))
        answers = self.server.answers
        status, headers = answers.pop(0) if answers else (200, {})
        if status == "drop":
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True
            return
        if status == "slow":
            threading.Event().wait(1.0)                   # the app's own sleep is stubbed below
            status = 200
        data = json.dumps({"asked": self.path}).encode()
        self.send_response(status)
        for k, v in {"Content-Type": "application/json", **headers}.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_DELETE = _any

    def log_message(self, *a):
        pass


@pytest.fixture
def engine(monkeypatch):
    s = ThreadingHTTPServer(("127.0.0.1", 0), _Engine)
    s.seen, s.answers = [], []
    threading.Thread(target=s.serve_forever, daemon=True).start()
    s.url = f"http://127.0.0.1:{s.server_address[1]}"
    monkeypatch.setenv("NH_CORE_URL", s.url)
    monkeypatch.setenv("NH_VERIFY_URL", s.url)
    monkeypatch.setattr("nh_org.core_client.time.sleep", lambda s: None)
    yield s
    s.shutdown()


@pytest.fixture
def org(engine):
    app = ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(gate=True))
    threading.Thread(target=app.serve_forever, daemon=True).start()
    c = http.client.HTTPConnection("127.0.0.1", app.server_address[1], timeout=10)

    def ask(method, path, body=None):
        c.request(method, path, body=body)
        r = c.getresponse()
        return r.status, r.headers, r.read()
    yield ask
    c.close()
    app.shutdown()


def test_a_conversation_can_be_forgotten(engine, org):
    assert org("DELETE", "/thread?id=abcdef0123456789")[0] == 200
    assert engine.seen == [("DELETE", "/thread?id=abcdef0123456789", b"")]
    assert org("DELETE", "/bible.html")[0] == 501 and len(engine.seen) == 1


@pytest.mark.parametrize("path", ["/teachings?id=x", "/mesh?x=1", "/decks?x=1", "/groups?q=x"])
def test_a_question_keeps_its_query(engine, org, path):
    """The app asked /teachings for the whole list whatever ?id= said."""
    assert json.loads(org("GET", path)[2]) == {"asked": path}


def test_the_body_of_a_get_is_not_the_next_request(engine, org):
    for _ in range(2):
        assert org("GET", "/a.html", b"GET /never HTTP/1.1\r\n\r\n")[0] == 200
    assert [p for _, p, _ in engine.seen] == ["/a.html", "/a.html"]


def test_what_a_receipt_page_may_run_crosses_with_it(engine, org):
    engine.answers.append((200, {"Content-Security-Policy": "script-src 'sha256-x'"}))
    assert org("GET", "/s/" + "a" * 64)[1]["Content-Security-Policy"] == "script-src 'sha256-x'"


def test_a_body_that_is_not_an_object_is_the_engines_to_refuse(engine, org):
    org("POST", "/ask", b"[1, 2]")
    assert engine.seen == [("POST", "/ask", b"[1, 2]")]


def test_a_visitor_over_the_limit_is_told_so_at_once(engine, org):
    """The app waited up to half a minute and asked five times more, holding a thread for each."""
    engine.answers.append((429, {"Retry-After": "30"}))
    status, headers, _ = org("GET", "/search?q=x")
    assert status == 429 and headers["Retry-After"] == "30" and len(engine.seen) == 1


def test_what_may_have_been_done_is_not_asked_twice(engine):
    t = HttpTransport(timeout=0.3)
    for answer in ("drop", "slow"):
        engine.seen.clear()
        engine.answers[:] = [(answer, {})]
        with pytest.raises(CoreUnavailable):
            t.passthrough("POST", "/ask", "", {"text": "note that"})
        assert len(engine.seen) == 1, answer


def test_a_read_that_lost_its_connection_is_asked_again(engine):
    engine.answers[:] = [("drop", {}), ("drop", {})]
    assert HttpTransport().passthrough("GET", "/card?id=1")[0] == 200 and len(engine.seen) == 3


def test_an_engine_that_is_starting_is_waited_for(monkeypatch):
    """Nothing was listening, so nothing was done: even a POST is asked again."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = f"http://127.0.0.1:{s.getsockname()[1]}"
    waits = []
    monkeypatch.setattr("nh_org.core_client.time.sleep", waits.append)
    with pytest.raises(CoreUnavailable):
        HttpTransport(base_url=closed, verify_url=closed).passthrough("POST", "/ask", "", {"text": "x"})
    assert waits == [1, 2, 4, 8, 16]


def test_a_composed_read_waits_as_long_as_it_is_told(engine, monkeypatch):
    waits = []
    monkeypatch.setattr("nh_org.core_client.time.sleep", waits.append)
    engine.answers[:] = [(429, {"Retry-After": "7"}), (503, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})]
    assert HttpTransport().get("/seals") == {"asked": "/seals"} and waits == [7, 2]
    engine.answers[:] = [(404, {})]
    with pytest.raises(CoreUnavailable) as e:
        HttpTransport().get("/seal", "hash=x")
    assert e.value.status == 404
