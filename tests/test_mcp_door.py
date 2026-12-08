"""The agents' door on .org (/mcp), carried to the engine whole: tested over real sockets.

Measured 2026-12-08 on narrowhighway.org: a browser's preflight to /mcp and /mcp/witness met this app's
501 (.com's answers 204), `initialize` came back with no Mcp-Session-Id, so no .org client ever held a
session, and the client's Origin never reached the engine's DNS-rebinding check. Here a stand-in engine
records what reaches it and answers as the engine's Streamable-HTTP door does, and the app runs on a real
socket in front of it, as Caddy meets it.
"""
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from nh_org import core_client, serve
from nh_org.core_client import CoreClient, HttpTransport

CORS = {"Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "content-type, mcp-session-id, mcp-protocol-version, last-event-id",
        "Access-Control-Expose-Headers": "*",
        "Access-Control-Max-Age": "86400"}


class _Engine(BaseHTTPRequestHandler):
    """A stand-in for the engine's /mcp door. Every request is recorded on the server as
    (method, path, headers, body bytes)."""
    protocol_version = "HTTP/1.1"

    def _answer(self, status, headers, body=b""):
        self.send_response(status)
        for k, v in {**CORS, **headers}.items():
            self.send_header(k, v)
        self.send_header("Set-Cookie", "internal=1")        # an engine header that is not MCP's: never crosses
        self.send_header("X-Internal", "the engine's own")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _record(self):
        n = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(n) if n else b""
        self.server.seen.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        return body

    def do_OPTIONS(self):
        self._record()
        self._answer(204, {})

    def do_POST(self):
        body = self._record()
        if self.headers.get("Origin") == "https://evil.example":
            return self._answer(403, {"Content-Type": "application/json"}, b'{"error":"origin not allowed"}')
        out = {"MCP-Protocol-Version": "2025-03-26", "Content-Type": "application/json"}
        if b'"initialize"' in body:
            out["Mcp-Session-Id"] = "sid-1"
        self._answer(200, out, b'{"jsonrpc":"2.0","id":1,"result":{}}')

    def do_GET(self):
        self._record()
        if self.headers.get("Mcp-Session-Id") not in (None, "sid-1"):
            return self._answer(404, {"Content-Type": "application/json"}, b'{"error":"unknown or expired session"}')
        self._answer(200, {"Content-Type": "text/event-stream", "Cache-Control": "no-store"}, b"retry: 60000\n\n")

    def do_DELETE(self):
        self._record()
        self._answer(200, {})

    def log_message(self, *a):
        pass


def _serve(server):
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server


@pytest.fixture
def door(monkeypatch):
    """(engine server, app port): the stand-in engine, and the app in front of it on its own socket."""
    engine = ThreadingHTTPServer(("127.0.0.1", 0), _Engine)
    engine.seen = []
    _serve(engine)
    monkeypatch.setenv("NH_CORE_URL", f"http://127.0.0.1:{engine.server_address[1]}")
    app = _serve(ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(gate=True)))
    yield engine, app.server_address[1]
    app.shutdown()
    engine.shutdown()


def _ask(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    out = r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    c.close()
    return out


INIT = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-03-26", "capabilities": {}}}).encode()


def test_a_browser_preflight_is_answered_by_the_engine_not_refused(door):
    engine, port = door
    for path in ("/mcp", "/mcp/witness"):
        status, h, _ = _ask(port, "OPTIONS", path, headers={
            "Origin": "https://narrowhighway.com", "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,mcp-session-id"})
        assert status == 204, path                      # was 501 Not Implemented
        assert h["access-control-allow-origin"] == "*"
        assert "mcp-session-id" in h["access-control-allow-headers"]
        method, seen_path, seen, _ = engine.seen[-1]
        assert (method, seen_path) == ("OPTIONS", path)
        assert seen["access-control-request-method"] == "POST"
        assert seen["origin"] == "https://narrowhighway.com"


def test_initialize_hands_back_the_session_and_the_session_reaches_the_engine(door):
    engine, port = door
    status, h, body = _ask(port, "POST", "/mcp", INIT, {
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        "X-Forwarded-For": "203.0.113.9"})
    assert status == 200 and json.loads(body)["jsonrpc"] == "2.0"
    assert h["mcp-session-id"] == "sid-1"               # was dropped: no .org client ever held a session
    assert h["mcp-protocol-version"] == "2025-03-26"
    assert "set-cookie" not in h and "x-internal" not in h, "only the MCP headers come back"
    _ask(port, "POST", "/mcp/witness", b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}', {
        "Content-Type": "application/json", "Mcp-Session-Id": "sid-1", "MCP-Protocol-Version": "2025-03-26",
        "Origin": "https://narrowhighway.org", "X-Forwarded-For": "203.0.113.9", "Cookie": "a=b"})
    _, path, seen, _ = engine.seen[-1]
    assert path == "/mcp/witness"
    assert seen["mcp-session-id"] == "sid-1"
    assert seen["mcp-protocol-version"] == "2025-03-26"
    assert seen["origin"] == "https://narrowhighway.org"
    assert seen["x-forwarded-for"] == "203.0.113.9"      # the visitor's address, as before
    assert "cookie" not in seen, "only the MCP headers go through"


def test_the_body_reaches_the_engine_byte_for_byte(door):
    """The old path parsed the body and wrote it again: a body that did not parse became {}, so the engine
    never answered its own parse error."""
    engine, port = door
    for raw in (b'[{"jsonrpc":"2.0","id":1,"method":"ping"},{"jsonrpc":"2.0","id":2,"method":"ping"}]',
                b"{not json", "{\"text\": \"café\"}".encode("utf-8")):
        _ask(port, "POST", "/mcp", raw, {"Content-Type": "application/json"})
        assert engine.seen[-1][3] == raw


def test_the_engines_refusals_and_its_stream_stand(door):
    engine, port = door
    status, _, body = _ask(port, "POST", "/mcp", INIT, {"Content-Type": "application/json",
                                                       "Origin": "https://evil.example"})
    assert status == 403 and b"origin not allowed" in body   # the DNS-rebinding check now runs on .org
    status, _, _ = _ask(port, "GET", "/mcp", headers={"Mcp-Session-Id": "gone", "Accept": "text/event-stream"})
    assert status == 404                                # a stale session is told so, and the client re-initializes
    status, h, _ = _ask(port, "GET", "/mcp", headers={"Accept": "text/event-stream"})
    assert status == 200 and h["content-type"] == "text/event-stream"
    assert engine.seen[-1][2]["accept"] == "text/event-stream"
    status, _, _ = _ask(port, "DELETE", "/mcp", headers={"Mcp-Session-Id": "sid-1"})
    assert status == 200 and engine.seen[-1][:2] == ("DELETE", "/mcp")


def test_only_the_agents_door_is_carried_whole(door):
    """/mcp.html is a page, not the door; OPTIONS and DELETE anywhere but the door are refused as before."""
    engine, port = door
    assert not serve.is_mcp("/mcp.html") and not serve.is_mcp("/mcpx") and serve.is_mcp("/mcp/witness")
    for method in ("OPTIONS", "DELETE"):
        status, _, _ = _ask(port, method, "/bible.html")
        assert status == 501, method
    assert not any(p == "/bible.html" for _, p, _, _ in engine.seen)


def test_a_call_that_may_have_run_is_never_sent_twice(monkeypatch):
    """passthrough() retries a POST up to five times when the engine does not answer. A tool call can have run
    before its answer was lost, so the door sends it once and says the engine did not answer."""
    calls = []

    def no_answer(req, timeout=None):
        calls.append(req.get_method())
        raise core_client.urllib.error.URLError("no answer")

    monkeypatch.setattr(core_client.urllib.request, "urlopen", no_answer)
    status, h, body = serve.handle_mcp("POST", "/mcp", "", {"Content-Type": "application/json"}, INIT,
                                       client=CoreClient(HttpTransport(base_url="http://core.test")))
    assert calls == ["POST"]
    assert status == 503 and b"nothing was fabricated" in body
    assert h["Content-Type"].startswith("application/json")
