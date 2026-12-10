"""nh_org.core_client — the ONE link from the .org app to the Narrow Highway core.

V3 boundary (2026-10-20). The .org app NEVER imports `concordance`. Every verification and
every seal goes through the core engine's public HTTP door, `POST /verify`:

  * structured  {"steps": [ {id, domain, spec} ... ]}  → a trail of CONFIRMED / MISMATCH / ...
  * free text   {"claim": "<plain sentence>"}          → found + verified across the engine's domains
  * ?seal=0 (default here) is read-only; ?seal=1 mints the permanent, re-checkable receipt whose
    cite_url points at narrowhighway.org/s/<hash> (the RECORD lives on .org).

One engine, one corpus, two surfaces: the .org app holds no verifier and no corpus of its own.
Transport is a seam so tests can replay recorded core responses offline; the default speaks real HTTP.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

DEFAULT_CORE = "https://api.narrowhighway.com"

# The core doors the .org app is allowed to call. Each is a verification/retrieval primitive the
# engine already exposes; the app COMPOSES them (e.g. the Console) but reimplements none. Adding a
# door here is a reviewed decision (tests/test_boundary.py pins the set); a direct `import concordance`
# is never allowed. Read-only doors (GET) carry no side effect; /verify?seal=1 is the only write.
CORE_DOORS = ("/verify", "/ask", "/search", "/read", "/resolve", "/word_study", "/speak",
              "/seal", "/seals", "/badges", "/mesh", "/mesh/map", "/groups",
              "/teachings", "/decks", "/coach/overview", "/coach/next", "/playbook")


def request_key(path: str, body: Dict[str, Any], query: str = "") -> str:
    """A stable key for (path, body, query) so a recorder and a replayer agree byte-for-byte."""
    blob = f"{path}?{query}\n" + json.dumps(body, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class CoreUnavailable(RuntimeError):
    """The core could not be reached. The .org app must degrade honestly, never fabricate a verdict."""


class _HandBack(urllib.request.HTTPRedirectHandler):
    """A redirect the core answers to a PASSED-THROUGH request goes back to the browser, never followed here.

    urllib followed it inside this app, so on .org a retired page served its successor at the old address, and
    /x served /x.html's page at /x: two addresses for one page, where .com answers 301 (2026-12-08, one address
    per page). Only a request marked `hand_back_redirects` is handed back; every other call this app makes (the
    composed doors, which read JSON) follows as before. The redirect then reaches the passthrough as an
    HTTPError carrying its status and Location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if getattr(req, "hand_back_redirects", False):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# The process's opener: the stdlib's own, with the redirect handler above in place of the default one.
urllib.request.install_opener(urllib.request.build_opener(_HandBack))


class HttpTransport:
    """The real door: one POST to the core over HTTP. stdlib only — no third-party client."""

    # V3 (2026-10-23): verification and seals go to the lean engine (github.com/matharrismma/Concordance-V3),
    # which serves exactly these doors; everything else (/ask, /search, /read, the mesh, coach, …) stays
    # with the v2 app engine at NH_CORE_URL. Set NH_VERIFY_URL to the v3 engine; unset, it falls back to
    # NH_CORE_URL so a single-engine deployment keeps working.
    # A path goes to V3 only when, with any trailing slashes stripped, it IS one of these nine doors, or
    # sits under one of the two directory doors. V3's http_api.route strips slashes for its POST doors
    # (POST /verify/ is /verify there) and matches its GET doors exactly (GET /seals/ is its 404), so a
    # door with trailing slashes stays with V3 either way. A prefix is not a door: /find_verifier,
    # /audit.html and /seal.html are the keeping's, and as prefixes they reached V3's 404 (measured
    # 2026-11-02).
    VERIFY_DOORS = ("/verify", "/seal", "/seals", "/discern", "/audit", "/scribe", "/find",
                    "/capabilities", "/ledger/verify")
    VERIFY_DIRS = ("/s/", "/schema/")
    # The one fallback. A receipt the keeping's engine sealed lives in its own ledger, not V3's, so a
    # seal V3 does not hold is asked of the keeping's engine: only these two requests, only GET, and only
    # after V3 answers 404 (see _asks_the_keeping).
    SEAL_PATH = re.compile(r"/s/[0-9a-f]{64}")
    SEAL_QUERY = re.compile(r"hash=[0-9a-f]{64}")

    def __init__(self, base_url: Optional[str] = None, timeout: float = 30.0, retries: int = 5,
                 verify_url: Optional[str] = None, forwarded_for: Optional[str] = None,
                 accept: Optional[str] = None):
        self.base = (base_url or os.environ.get("NH_CORE_URL") or DEFAULT_CORE).rstrip("/")
        self.verify_base = (verify_url or os.environ.get("NH_VERIFY_URL") or self.base).rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.forwarded_for = (forwarded_for or "").strip() or None
        self.accept = (accept or "").strip() or None          # what the reader's browser asked for; passthrough only

    def _base_for(self, path: str) -> str:
        if path.rstrip("/") in self.VERIFY_DOORS or path.startswith(self.VERIFY_DIRS):
            return self.verify_base
        return self.base

    def _asks_the_keeping(self, method: str, path: str, query: str) -> bool:
        """Whether V3's 404 to this request is asked again of the keeping's engine: only GET
        /s/<64 lowercase hex> with no query and GET /seal?hash=<64 lowercase hex> with exactly that
        query, and only when V3 and the keeping are different engines (one engine is asked once). Both
        forms route to V3 first. The keeping's answer is then returned unchanged; any other V3 outcome
        (200, any other 4xx, 5xx, no answer) stands, and the keeping is never asked."""
        if method != "GET" or self.verify_base == self.base:
            return False
        if path == "/seal":
            return self.SEAL_QUERY.fullmatch(query) is not None
        return not query and self.SEAL_PATH.fullmatch(path) is not None

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """Every request to the core carries the CLIENT's address as X-Forwarded-For — verbatim as Caddy
        handed it to this app (its LAST hop is the real client), never with this app's own peer appended.
        The engine keys its rate limiter on that last hop and trusts the header only from loopback, which
        this app is. Without it every narrowhighway.org visitor shared ONE 127.0.0.1 bucket — 120 writes a
        minute — with the deploy gate itself (measured 2026-11-01). A request that reached this app with
        no such header (a local call) sends none, and the engine keys the peer as before."""
        h = dict(extra or {})
        if self.forwarded_for:
            h["X-Forwarded-For"] = self.forwarded_for
        return h

    def post(self, path: str, body: Dict[str, Any], query: str = "") -> Dict[str, Any]:
        url = f"{self._base_for(path)}{path}" + (f"?{query}" if query else "")
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers=self._headers({"content-type": "application/json"}), method="POST")
        last = None
        for attempt in range(self.retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                last = e
                # The core rate-limits /verify. Back off and retry rather than fabricate a verdict.
                if e.code in (429, 503) and attempt < self.retries:
                    wait = float(e.headers.get("Retry-After") or 0) or (2 ** attempt)
                    time.sleep(min(wait, 30.0))
                    continue
                raise CoreUnavailable(f"{url}: {e}") from e
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = e
                if attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                raise CoreUnavailable(f"{url}: {e}") from e
        raise CoreUnavailable(f"{url}: {last}")

    def get(self, path: str, query: str = "") -> Dict[str, Any]:
        """GET a read-only core door (the record: /seal, /seals, …). Same backoff as post. A seal V3
        answers 404 for (/seal?hash=<64 lowercase hex>) is asked of the keeping's engine, and its answer
        stands: its record, or its own error (see _asks_the_keeping)."""
        try:
            return self._get_at(self._base_for(path), path, query)
        except CoreUnavailable as e:
            v3_404 = isinstance(e.__cause__, urllib.error.HTTPError) and e.__cause__.code == 404
            if not (v3_404 and self._asks_the_keeping("GET", path, query)):
                raise
        return self._get_at(self.base, path, query)

    def _get_at(self, base: str, path: str, query: str = "") -> Dict[str, Any]:
        url = f"{base}{path}" + (f"?{query}" if query else "")
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        for attempt in range(self.retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code in (429, 503) and attempt < self.retries:
                    time.sleep(min(float(e.headers.get("Retry-After") or 0) or (2 ** attempt), 30.0))
                    continue
                raise CoreUnavailable(f"{url}: {e}") from e
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                raise CoreUnavailable(f"{url}: {e}") from e
        raise CoreUnavailable(url)

    def passthrough(self, method: str, path: str, query: str = "",
                    body: Optional[Dict[str, Any]] = None):
        """Forward a request to the core verbatim and return (status, content_type, bytes).

        The transparent .org front: the app owns a few enriched surfaces (the Console) and hands
        EVERYTHING ELSE to the core — the full witness site and its endpoints (/bible, /passage,
        /search, …) — so .org stays whole. The core's own status (incl. 404) is returned as-is, never
        raised. This is a transparent proxy, not a composed door, so it carries no fixed path. One
        fallback: a seal V3 answers 404 for (GET /s/<hash>, GET /seal?hash=<hash>) is asked of the
        keeping's engine, whose answer is returned unchanged (see _asks_the_keeping)."""
        answer = self._passthrough_at(self._base_for(path), method, path, query, body)
        if answer[0] == 404 and self._asks_the_keeping(method, path, query):
            return self._passthrough_at(self.base, method, path, query, body)
        return answer

    def _passthrough_at(self, base: str, method: str, path: str, query: str = "",
                        body: Optional[Dict[str, Any]] = None):
        """(status, content type, bytes), and for a redirect a fourth element, {"Location": ...}: the core's
        redirect is handed back to the browser as it was answered (see _HandBack)."""
        url = f"{base}{path}" + (f"?{query}" if query else "")
        data = None
        headers = {}
        if method == "POST":
            data = json.dumps(body or {}).encode("utf-8")
            headers["content-type"] = "application/json"
        elif self.accept:
            headers["accept"] = self.accept     # the core answers a missing page as a page only to a reader who takes one
        req = urllib.request.Request(url, data=data, headers=self._headers(headers), method=method)
        req.hand_back_redirects = True
        for attempt in range(self.retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return resp.status, resp.headers.get("content-type", ""), resp.read()
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < self.retries:
                    time.sleep(min(float(e.headers.get("Retry-After") or 0) or (2 ** attempt), 30.0))
                    continue
                where = (e.headers or {}).get("Location") if 300 <= e.code < 400 else None
                if where:
                    return e.code, e.headers.get("content-type", ""), (e.read() or b""), {"Location": where}
                return e.code, e.headers.get("content-type", ""), (e.read() or b"")  # forward the core's status
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                raise CoreUnavailable(f"{url}: {e}") from e
        raise CoreUnavailable(url)

    # THE AGENTS' DOOR, CARRIED WHOLE (2026-12-08). /mcp on .org went through passthrough(), which sends only a
    # re-serialized JSON body and hands back only the content type, for GET and POST alone. So a browser's
    # preflight met this app's 501, initialize came back with no Mcp-Session-Id (no .org client ever held a
    # session), the client's Origin never reached the engine's DNS-rebinding check, and its Accept never chose
    # the stream. These are the headers the engine's Streamable-HTTP door reads and writes; nothing else crosses.
    MCP_REQUEST_HEADERS = ("Content-Type", "Accept", "Origin", "Mcp-Session-Id", "MCP-Protocol-Version",
                           "Last-Event-ID", "Access-Control-Request-Method", "Access-Control-Request-Headers")
    MCP_RESPONSE_HEADERS = ("Content-Type", "Mcp-Session-Id", "MCP-Protocol-Version", "Allow", "Cache-Control",
                            "Retry-After", "Access-Control-Allow-Origin", "Access-Control-Allow-Methods",
                            "Access-Control-Allow-Headers", "Access-Control-Expose-Headers",
                            "Access-Control-Max-Age")

    def mcp(self, method: str, path: str, query: str = "", headers: Optional[Dict[str, str]] = None,
            raw: bytes = b""):
        """One MCP request, carried to the keeping's engine as it came: the method (GET, POST, DELETE, OPTIONS),
        the body's bytes unread (a batch, or a body that does not parse, reaches the engine as sent), and the
        MCP headers both ways. Returns (status, headers, bytes); the engine's own status stands, 4xx and 5xx
        included. ONE attempt: a POST may have run a tool before its answer was lost, so it is never sent twice
        (an MCP client retries itself). No answer at all raises CoreUnavailable."""
        given = {k.lower(): v for k, v in (headers or {}).items() if v}
        fwd = {k: given[k.lower()] for k in self.MCP_REQUEST_HEADERS if k.lower() in given}
        url = f"{self.base}{path}" + (f"?{query}" if query else "")
        req = urllib.request.Request(url, data=(raw if method in ("POST", "PUT", "PATCH") else None),
                                     headers=self._headers(fwd), method=method)

        def kept(h) -> Dict[str, str]:
            return {k: h.get(k) for k in self.MCP_RESPONSE_HEADERS if h.get(k) is not None}

        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, kept(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, kept(e.headers or {}), (e.read() or b"")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise CoreUnavailable(f"{url}: {e}") from e

    def post_raw(self, path: str, body: Dict[str, Any], query: str = ""):
        """POST expecting a raw (possibly binary) response. Returns (status, bytes, content_type).
        Used by the voice door (/speak returns audio/mpeg, or 503 when the ceiling is unavailable —
        that 503 is the engine's documented FLOOR, returned here as status 503, not raised)."""
        url = f"{self.base}{path}" + (f"?{query}" if query else "")
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers=self._headers({"content-type": "application/json"}), method="POST")
        for attempt in range(self.retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return resp.status, resp.read(), resp.headers.get("content-type", "")
            except urllib.error.HTTPError as e:
                if e.code == 503:
                    return 503, b"", e.headers.get("content-type", "")  # the floor, not a failure
                if e.code == 429 and attempt < self.retries:
                    time.sleep(min(float(e.headers.get("Retry-After") or 0) or (2 ** attempt), 30.0))
                    continue
                raise CoreUnavailable(f"{url}: {e}") from e
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                raise CoreUnavailable(f"{url}: {e}") from e
        raise CoreUnavailable(url)


class RecordedTransport:
    """Replays a {request_key: response} map captured from the live core. Offline + deterministic.

    A missing key is an error, not a silent empty verdict: the fixture must cover every call the
    test makes, or the test is lying about what the core said."""

    def __init__(self, recording: Dict[str, Any]):
        self.recording = recording
        self.seen: List[str] = []

    def post(self, path: str, body: Dict[str, Any], query: str = "") -> Dict[str, Any]:
        return self._replay(path, body, query)

    def get(self, path: str, query: str = "") -> Dict[str, Any]:
        return self._replay(path, {}, query)

    def _replay(self, path: str, body: Dict[str, Any], query: str = "") -> Dict[str, Any]:
        k = request_key(path, body, query)
        self.seen.append(k)
        if k not in self.recording:
            raise CoreUnavailable(
                f"no recorded core response for {path}?{query} (key {k[:12]}…); re-record the fixture")
        return self.recording[k]


class RecordingTransport:
    """Wraps a real transport and captures every (key -> response) for later offline replay."""

    def __init__(self, inner: Optional[HttpTransport] = None, delay: float = 0.25):
        self.inner = inner or HttpTransport()
        self.recording: Dict[str, Any] = {}
        self.delay = delay  # be polite to the core's rate limiter while recording a whole batch

    def post(self, path: str, body: Dict[str, Any], query: str = "") -> Dict[str, Any]:
        out = self.inner.post(path, body, query)
        self.recording[request_key(path, body, query)] = out
        if self.delay:
            time.sleep(self.delay)
        return out

    def get(self, path: str, query: str = "") -> Dict[str, Any]:
        out = self.inner.get(path, query)
        self.recording[request_key(path, {}, query)] = out
        if self.delay:
            time.sleep(self.delay)
        return out


class CoreClient:
    """The engine, as the .org app sees it: verify (read-only) and seal (opt-in, a write)."""

    def __init__(self, transport: Optional[Any] = None, forwarded_for: Optional[str] = None,
                 accept: Optional[str] = None):
        # `forwarded_for`: the client's address as this app received it (X-Forwarded-For from Caddy), so
        # the core meets the real client, not this app — see HttpTransport._headers.
        self.t = transport or HttpTransport(forwarded_for=forwarded_for, accept=accept)

    def verify(self, steps: List[Dict[str, Any]], *, seal: bool = False) -> Dict[str, Any]:
        """Run a structured derivation through the core. Returns {verdict, trail:[...], house:{...}}."""
        return self.t.post("/verify", {"steps": steps}, "seal=1" if seal else "seal=0")

    def verify_text(self, claim: str, *, seal: bool = False) -> Dict[str, Any]:
        """Hand the core a plain-language claim; it finds + verifies the checkable parts."""
        return self.t.post("/verify", {"claim": claim}, "seal=1" if seal else "seal=0")

    def passthrough(self, method: str, path: str, query: str = "",
                    body: Optional[Dict[str, Any]] = None):
        """Forward a request to the core verbatim → (status, content_type, bytes). The .org front
        hands the core every path it does not own, so the full witness site stays reachable."""
        return self.t.passthrough(method, path, query, body)

    def mcp(self, method: str, path: str, query: str = "", headers: Optional[Dict[str, str]] = None,
            raw: bytes = b""):
        """The agents' door (/mcp and below), carried whole: see HttpTransport.mcp."""
        return self.t.mcp(method, path, query, headers, raw)

    def ask(self, text: str, *, thread_id: Optional[str] = None,
            gate_open: bool = False) -> Dict[str, Any]:
        """The WALK door: a situation or question in, one next step out. The engine finds + verifies
        + cites, never generates. Returns {kind, message, verify, house:{next_step}, gate_open, ...},
        and when the Gate is open also the Word (`path.anchor`), the shepherd step (`path`) and the
        public-domain witness `cloud`. `gate_open` follows the surface: the .org/witness face opens
        it, the .com/secular face leaves it closed (Ask/Seek/Knock — the person's seeking opens it).
        This is the primitive the Console composes."""
        body: Dict[str, Any] = {"text": text}
        if thread_id:
            body["thread_id"] = thread_id
        if gate_open:
            body["gate_open"] = True
        return self.t.post("/ask", body)

    def speak(self, text: str) -> Dict[str, Any]:
        """The voice ceiling: ask the core to speak `text` (audio/mpeg). Returns
        {spoken, floor, mime, audio}. When the ceiling is unavailable (no ElevenLabs credits) the
        core returns its 503 FLOOR and this reports spoken=False, floor=True with no audio — the
        caller then falls back to the browser floor (NHSpeak) or plain text. Never fabricates audio.
        A transport without raw support (e.g. a recorded JSON transport) also yields the floor."""
        raw = getattr(self.t, "post_raw", None)
        if raw is None:
            return {"spoken": False, "floor": True, "mime": None, "audio": None}
        status, audio, mime = raw("/speak", {"text": text})
        if status == 200 and audio:
            return {"spoken": True, "floor": False, "mime": mime or "audio/mpeg", "audio": audio}
        return {"spoken": False, "floor": True, "mime": None, "audio": None}

    def seal(self, content_hash: str) -> Optional[Dict[str, Any]]:
        """Fetch a sealed record (the receipt) by its content hash — re-check the testimony. The
        record lives on .org; this is how the witness app reads it. Returns None if not found."""
        import urllib.parse
        try:
            return self.t.get("/seal", "hash=" + urllib.parse.quote(content_hash))
        except CoreUnavailable as e:
            if "404" in str(e):
                return None
            raise

    def seals(self, *, limit: int = 20) -> Dict[str, Any]:
        """The ledger of sealed records — {note, seals:[...]}."""
        return self.t.get("/seals", f"limit={int(limit)}")

    def mesh(self) -> Dict[str, Any]:
        """The Fellowship Mesh overview — what it is, its duty, its roles (doctrine, public read)."""
        return self.t.get("/mesh")

    def mesh_map(self, fp: str = "", *, hops: int = 2) -> Dict[str, Any]:
        """The map around a node (by fingerprint). With no fp the mesh is hidden: the core returns
        the gated invitation (Ask/Seek/Knock), not the map — the app surfaces whichever came back."""
        import urllib.parse
        q = f"hops={int(hops)}"
        if fp:
            q += "&fp=" + urllib.parse.quote(fp)
        return self.t.get("/mesh/map", q)

    def groups(self) -> Dict[str, Any]:
        """The study groups — {groups, total} (public read)."""
        return self.t.get("/groups")

    def teachings(self) -> Dict[str, Any]:
        """The Words in Red — the teaching queue by group (Sermon, Discourses, I AM, Parables)."""
        return self.t.get("/teachings")

    def decks(self) -> Dict[str, Any]:
        """The library decks."""
        return self.t.get("/decks")

    def coach_overview(self, subject: str = "") -> Dict[str, Any]:
        """The shepherd's overview of a subject — its tracks and units."""
        import urllib.parse
        return self.t.get("/coach/overview", "subject=" + urllib.parse.quote(subject) if subject else "")

    def coach_next(self, subject: str = "") -> Dict[str, Any]:
        """The shepherd's one next unit on a subject."""
        import urllib.parse
        return self.t.get("/coach/next", "subject=" + urllib.parse.quote(subject) if subject else "")

    def playbook(self) -> Dict[str, Any]:
        """The playbook entries (read)."""
        return self.t.get("/playbook")

    def badge(self, seal_hashes: List[str], *, title: str = "",
              subject_id: Optional[str] = None) -> Dict[str, Any]:
        """Compose sealed checks into a badge — the EVIDENCE, issued UNSIGNED (the core's contract:
        'the evidence, not the signature, is the badge'). Binding it to an identity is a separate,
        signed step the holder does on their own device; this app does not sign on their behalf."""
        body: Dict[str, Any] = {"seal_hashes": list(seal_hashes), "title": title}
        if subject_id:
            body["subject_id"] = subject_id
        return self.t.post("/badges", body)

    @staticmethod
    def seal_of(result: Dict[str, Any]) -> Dict[str, Any]:
        """The receipt a verify returned, wherever the core placed it (top level or in `house`)."""
        return result.get("seal") or (result.get("house") or {}).get("seal") or {}
