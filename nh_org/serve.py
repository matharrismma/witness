"""The witness web server — serves narrowhighway.org by composing the core.

A small stdlib HTTP server (no framework). It renders the Console as a STILL page and carries every
other address to the engine. Every answer is the core's — found, verified, cited — never generated here.
The routing is a pure function, `handle(...)`, so it is tested without sockets; `main()` binds it to
an HTTPServer for deployment. The .org face opens the Gate by default (the Word is woven in).

  GET  /                      the desk (the engine's /desk.html); the still landing page (an ask box → /book)
                              when NH_ORG_DESK_HOME=0 or the engine does not hand the desk back
  GET  /book?q=<ask>          the answer as a still E-Ink page (server-rendered)
  GET  /health                {ok, surface, commit, doors}
  *    /mcp, /mcp/...         the agents' door: carried to the engine whole (method, body, MCP headers)
  *    everything else        the engine's answer as it gave it: every page, /console, /groups, /search, ...
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .console import book, dispatch
from .core_client import CORE_DOORS, CoreClient, CoreUnavailable, HttpTransport

MAX_BODY = 256 * 1024          # the core's own ceiling

_COMMIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")   # a sha-1 or sha-256 commit id


def _packed_ref(common: Path, ref: str) -> str:
    """The id packed-refs gives `ref`, or "" when it gives none."""
    p = common / "packed-refs"
    if not p.is_file():
        return ""
    for line in p.read_text(encoding="utf-8").splitlines():
        if line and line[0] not in "#^":
            sha, _, name = line.partition(" ")
            if name.strip() == ref:
                return sha.strip()
    return ""


def commit_of(root: Path) -> str:
    """The commit the git checkout at `root` is at: its HEAD, read from the files git keeps, never by running
    git. `root/.git` is the git directory, or a file naming it ("gitdir: <path>", as in a worktree). A detached
    HEAD holds the id itself; otherwise HEAD names a ref under refs/, read from its loose file (in the git
    directory, then in the common directory a worktree's "commondir" names) or else from packed-refs. Returns
    the 40 or 64 lowercase hex id, or "unknown" when `root` is not a git checkout or HEAD resolves to no id."""
    try:
        gitdir = Path(root) / ".git"
        if gitdir.is_file():
            line = gitdir.read_text(encoding="utf-8").strip()
            if not line.startswith("gitdir:"):
                return "unknown"
            gitdir = Path(root) / line[len("gitdir:"):].strip()   # an absolute path stays absolute
        head_file = gitdir / "HEAD"
        if not head_file.is_file():
            return "unknown"
        head = head_file.read_text(encoding="utf-8").strip()
        if head.startswith("ref:"):
            ref = head[len("ref:"):].strip()
            if not ref.startswith("refs/") or ".." in ref.split("/"):
                return "unknown"
            common = gitdir
            if (gitdir / "commondir").is_file():
                common = gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()
            for base in (gitdir, common):
                if (base / ref).is_file():
                    head = (base / ref).read_text(encoding="utf-8").strip()
                    break
            else:
                head = _packed_ref(common, ref)
        return head if _COMMIT_ID.fullmatch(head) else "unknown"
    except (OSError, UnicodeDecodeError, ValueError):
        return "unknown"


# Read once, at startup: the commit of the checkout that holds this package (where the service runs from).
COMMIT = commit_of(Path(__file__).resolve().parent.parent)

_LANDING = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Narrow Highway</title><style>
:root{--bg:#f7f6f1;--ink:#17150f;--soft:#5c574a;--accent:#6b4f1d}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#14130f;--ink:#ece7d9;--soft:#a39a84;--accent:#c9a34b;color-scheme:dark}}
html,body{margin:0;background:var(--bg);color:var(--ink)}
body{font:18px/1.6 Georgia,serif;padding:0 16px;min-height:100%}
main{max-width:34rem;margin:0 auto;padding:4rem 0}
h1{font-weight:600;letter-spacing:.01em}
p{color:var(--soft)}
form{margin-top:2rem;display:flex;gap:.5rem;flex-wrap:wrap}
input[name=q]{flex:1;min-width:0;font:inherit;padding:.6rem .8rem;border:1px solid var(--accent);border-radius:.3rem;background:transparent;color:var(--ink)}
button{font:inherit;padding:.6rem 1rem;border:1px solid var(--accent);border-radius:.3rem;background:var(--accent);color:var(--bg);cursor:pointer}
</style></head><body><main>
<h1>Narrow Highway</h1>
<p>Bring a word, a question, a claim, a verse. What comes back is found and verified, never generated.</p>
<form action="/book" method="get"><input name="q" placeholder="what do you bring?" autofocus>
<button>Ask</button></form>
</main></body></html>
"""


def _json(status: int, obj: Any) -> Tuple[int, str, bytes]:
    return status, "application/json; charset=utf-8", json.dumps(obj).encode("utf-8")


def _page(status: int, h: str) -> Tuple[int, str, bytes]:
    return status, "text/html; charset=utf-8", h.encode("utf-8")


def desk_home() -> bool:
    """Whether / is the desk (the default) or the still page. NH_ORG_DESK_HOME=0 (and a restart) puts the still
    page back; the desk stays at /desk.html either way, where ask's links point."""
    import os
    return os.environ.get("NH_ORG_DESK_HOME", "1").strip().lower() not in ("0", "false", "off", "no")


def sky_home() -> bool:
    """Whether / is the sky (the default). NH_ORG_SKY_HOME=0 (and a restart) puts the desk back at /; the sky stays
    at /sky.html either way."""
    import os
    return os.environ.get("NH_ORG_SKY_HOME", "1").strip().lower() not in ("0", "false", "off", "no")


def _is_page(answer) -> bool:
    return answer[0] == 304 or (answer[0] == 200 and "text/html" in (answer[1] or ""))


def home(client: CoreClient) -> Tuple[int, str, bytes]:
    """THE HEAVENS DECLARE (the owner, 2026-12-18: "Yes, .org opens on the Sky"). / is the engine's own /sky.html,
    passed through as it is: read at "/", the sky opens on the levels tour, atom to galaxy, a verse at each level,
    under Psalm 19:1. Every path it fetches (/music, /graph, /card/*, /passage, ...) passes through to the engine
    below, as it always has. The checker stays .com's front door.

    THE DESK (the owner, 2026-12-08: "make it the home") is the next fallback: shown when the sky is off, or when the
    engine does not hand the sky back. The still page below stays the last fallback: shown when both are off, and
    whenever the engine hands back neither, so the home never answers with an error page."""
    if sky_home():
        try:
            answer = client.passthrough("GET", "/sky.html")
        except CoreUnavailable:
            answer = (0, "", b"")
        if _is_page(answer):
            return answer
    if desk_home():
        try:
            answer = client.passthrough("GET", "/desk.html")
        except CoreUnavailable:
            answer = (0, "", b"")
        if answer[0] == 304 or (answer[0] == 200 and "text/html" in (answer[1] or "")):
            return answer
    return _page(200, _LANDING)


def _query(query: str) -> Dict[str, str]:
    import urllib.parse
    return {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}


def handle(method: str, path: str, query: str = "", body: Optional[Dict[str, Any]] = None, *,
           client: Optional[CoreClient] = None, gate_open: bool = True,
           forwarded_for: Optional[str] = None, reader: Optional[Dict[str, str]] = None) -> Tuple[int, str, bytes]:
    """Route one request. Pure: returns (status, content_type, body_bytes). Never raises on a core
    outage — it answers with an honest 503, never a fabricated page. `forwarded_for` is the client's
    address as this app received it (X-Forwarded-For, verbatim from Caddy); the core meets the real
    client through it, not this app — one rate-limit bucket per visitor, not one for all of .org. `reader` holds
    the browser's own headers a page depends on (HttpTransport.READER_HEADERS)."""
    client = client or CoreClient(forwarded_for=forwarded_for, reader=reader)
    q = _query(query)
    if method == "HEAD":
        # GET's answer without the body (the handler drops it). The app's own pages that compute nothing answer here;
        # every other path is the core's to answer: a page as its GET would, an engine route refused.
        if path in ("/", "/index.html", "/health"):
            method = "GET"
        elif path == "/book":
            return _page(200, _LANDING)
    try:
        if method == "GET" and path in ("/", "/index.html"):
            return home(client)
        if method == "GET" and path == "/health":
            return _json(200, {"ok": True, "surface": "witness", "commit": COMMIT, "doors": list(CORE_DOORS)})
        if method == "GET" and path == "/book":
            ask = (q.get("q") or "").strip()
            if not ask:
                return _page(200, _LANDING)
            out = dispatch(ask, client=client, gate_open=gate_open)
            return _page(200, book.render(out, title="The Console"))
        # POST /console is the engine's too (2026-12-10). From 2026-10-21 the app answered it with a payload of its own,
        # from the ask alone, and the pages that post there (Coach, the parable, the Console) read none of its fields: a
        # cry for help on .org's Coach showed the one word CRISIS and no number to call. /groups lost its ?q= the same way,
        # and /teachings its ?id=: the app asks for neither, nor for /mesh or /decks, which it only repeated.
        # THE .ORG FRONT: the app owns the enriched surfaces above; everything else is the core's —
        # the full witness site and its endpoints (/bible, /passage, /search, …) — passed through
        # verbatim so .org stays whole. Not a composed door; a transparent proxy to the one engine.
        # A fourth element is the core's headers the browser needs: a redirect's Location, a page's ETag.
        answer = client.passthrough(method, path, query, body)
        return (answer[0], answer[1] or "application/octet-stream", answer[2], *answer[3:])
    except CoreUnavailable as e:
        return _json(503, {"error": "the core is unavailable; nothing was fabricated", "detail": str(e)})


def is_mcp(path: str) -> bool:
    """The agents' door: /mcp and every door under it (/mcp/witness, a mounted plane). Not /mcp.html, a page."""
    return path == "/mcp" or path.startswith("/mcp/")


def handle_mcp(method: str, path: str, query: str = "", headers: Optional[Dict[str, str]] = None,
               raw: bytes = b"", *, client: Optional[CoreClient] = None,
               forwarded_for: Optional[str] = None) -> Tuple[int, Dict[str, str], bytes]:
    """Carry one MCP request to the engine whole and return (status, headers, bytes): the method, the body's
    bytes and the MCP headers go through, and the engine's session id, protocol and CORS headers come back
    (2026-12-08: through handle() the preflight met a 501 and no session id ever came back). The engine
    answers for itself, refusals included; an engine that does not answer is an honest 503."""
    client = client or CoreClient(forwarded_for=forwarded_for)
    try:
        return client.mcp(method, path, query, headers, raw)
    except CoreUnavailable as e:
        return (503, {"Content-Type": "application/json; charset=utf-8"},
                json.dumps({"error": "the core is unavailable; nothing was fabricated", "detail": str(e)}).encode())


def make_handler(gate: bool = True):
    """The HTTP handler main() binds: every path through handle(), except the agents' door, which goes whole
    through handle_mcp() for each method MCP uses. DELETE goes through for a conversation somebody wants
    forgotten (/thread); any other method, and OPTIONS and DELETE elsewhere, is 501."""
    from http.server import BaseHTTPRequestHandler
    from urllib.parse import urlsplit

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version, sys_version = "NarrowHighway", ""        # not the language and its version
        timeout = 60                                             # seconds an idle connection may hold its thread

        def handle(self):
            try:
                super().handle()
            except ConnectionError:       # a browser closing a connection it kept open: no request, and no fault to log
                pass

        def _refuse_the_body(self) -> bool:
            """A body that cannot be read whole is refused unread, and the connection closed with it: what was not read
            would be taken for the next request. A negative length used to wait on the socket until the caller left."""
            stated = (self.headers.get("content-length") or "0").strip()
            if self.headers.get("transfer-encoding"):
                status, why = 411, "send a Content-Length; a chunked body is not read"
            elif not (stated.isascii() and stated.isdigit()):
                status, why = 400, "Content-Length is not a whole number"
            elif len(stated) > 12 or int(stated) > MAX_BODY:
                status, why = 413, f"the body is over {MAX_BODY} bytes"
            else:
                return False
            self.close_connection = True
            _, ctype, data = _json(status, {"error": why})
            self._send(status, {"content-type": ctype, "connection": "close"}, data)
            return True

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("content-length") or 0))

        def _send(self, status: int, headers: Dict[str, str], data: bytes):
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            if status != 304 and (data or self.command != "HEAD"):       # no bytes of those are here to measure
                self.send_header("content-length", str(len(data)))
            self.send_header("x-content-type-options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _serve(self, method: str):
            if self._refuse_the_body():
                return
            u = urlsplit(self.path)
            raw = self._body()                       # a GET's too: unread, it would be taken for the next request
            if is_mcp(u.path):
                self._send(*handle_mcp(method, u.path, u.query, dict(self.headers.items()), raw,
                                       forwarded_for=self.headers.get("x-forwarded-for")))
                return
            if method not in ("GET", "HEAD", "POST") and (method, u.path) != ("DELETE", "/thread"):
                self.send_error(501, f"Unsupported method ({method!r})")
                return
            body = None
            if method == "POST":
                try:
                    body = json.loads(raw or b"{}")
                except (ValueError, TypeError, RecursionError):
                    body = {}
            status, ctype, data, *more = handle(method, u.path, u.query, body, gate_open=gate,
                                                forwarded_for=self.headers.get("x-forwarded-for"),
                                                reader={k: self.headers.get(k) for k in HttpTransport.READER_HEADERS})
            self._send(status, {"content-type": ctype, **(more[0] if more else {})}, data)

        def do_GET(self):
            self._serve("GET")

        def do_HEAD(self):
            self._serve("HEAD")

        def do_POST(self):
            self._serve("POST")

        def do_DELETE(self):
            self._serve("DELETE")

        def do_OPTIONS(self):
            self._serve("OPTIONS")

        def log_message(self, *a):  # quiet by default
            pass

    return Handler


def main() -> int:
    import os
    from http.server import ThreadingHTTPServer
    host = os.environ.get("NH_ORG_HOST", "127.0.0.1")
    port = int(os.environ.get("NH_ORG_PORT", "8010"))
    gate = os.environ.get("NH_ORG_GATE", "1") not in ("0", "false", "no")
    srv = ThreadingHTTPServer((host, port), make_handler(gate))
    print(f"witness serving on http://{host}:{port} (gate_open={gate}) → core {CoreClient().t.base}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
