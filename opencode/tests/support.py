"""Shared test fixtures: a scripted upstream server, the sidecar on a free port, capture loading.

Every server binds a port in 18210..18229 (the mock Basalt server uses 18205
and 18206), so nothing in the tests touches any other port.
"""

from __future__ import annotations

import glob
import http.client
import http.server
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "sidecar"))

import ahead_sidecar as sc  # noqa: E402

PORT_RANGE = range(18210, 18230)
CAPTURES = os.path.join(HERE, "captures")


# ---------------------------------------------------------------------------
# SSE answers in Basalt's format
# ---------------------------------------------------------------------------

def sse_event(delta: dict, finish=None) -> bytes:
    """One Basalt-style chat.completion.chunk line plus the blank separator."""
    ev = {"id": "chatcmpl-test", "object": "chat.completion.chunk", "created": 1, "model": "basalt",
          "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return b"data: " + json.dumps(ev, ensure_ascii=False).encode("utf-8") + b"\n\n"


def sse_reply(content: str = "Hello.", reasoning: str = "", finish: str = "stop") -> bytes:
    """A complete streamed answer: role, reasoning and content in a few deltas, the finish, usage, [DONE]."""
    out = sse_event({"role": "assistant", "content": ""})
    for piece in (reasoning[: len(reasoning) // 2], reasoning[len(reasoning) // 2:]):
        if piece:
            out += sse_event({"reasoning_content": piece})
    for piece in (content[: len(content) // 2], content[len(content) // 2:]):
        if piece:
            out += sse_event({"content": piece})
    out += sse_event({}, finish)
    out += b'data: {"id": "chatcmpl-test", "choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3}}\n\n'
    out += b"data: [DONE]\n\n"
    return out


# ---------------------------------------------------------------------------
# A scripted upstream (HTTP/1.0 like Basalt: a stream ends when the connection closes)
# ---------------------------------------------------------------------------

class FakeUpstream:
    """Records every request; answers chat requests from a table of replies, ahead reads with JSON."""

    def __init__(self):
        self.cond = threading.Condition()
        self.requests: list[dict] = []
        self.replies: dict[bytes, bytes] = {}          # request body -> streamed answer
        self.default_reply = sse_reply()
        self.prefill_gate: threading.Event | None = None   # ahead reads wait for it when set
        self.stream_gate: threading.Event | None = None    # chat streams pause after the first piece
        self.stream_split = 0                              # where that first piece ends
        self.first_piece_sent = threading.Event()
        self.client_gone = threading.Event()               # /slow noticed the reader left
        self.httpd = bind_in_range(lambda port: http.server.ThreadingHTTPServer(("127.0.0.1", port),
                                                                                  _make_handler(self)))
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def record(self, rec: dict) -> None:
        with self.cond:
            self.requests.append(rec)
            self.cond.notify_all()

    def prefills(self) -> list[dict]:
        with self.cond:
            return [r for r in self.requests if r["path"] == "/v1/ahead/prefill"]

    def chats(self) -> list[dict]:
        """Every chat completions request received, in order (the forwarded ones and the sidecar's own)."""
        with self.cond:
            return [r for r in self.requests if r["path"].split("?")[0].endswith("/chat/completions")]

    def forks(self) -> list[dict]:
        """The chat requests sent as a fork (rehearsals): each record, its body parsed under "json" and the
        record itself under "request"."""
        out = []
        for r in self.chats():
            parsed = json.loads(r["body"])
            if parsed.get("fork") is True:
                out.append({**r, "json": parsed, "request": r})
        return out

    def opens(self) -> list[dict]:
        """The session-open announces received (POST /v1/project/open)."""
        with self.cond:
            return [r for r in self.requests if r["path"] == "/v1/project/open"]

    def wait_for(self, predicate, timeout: float = 5.0) -> bool:
        """Wait until predicate() holds (re-checked on each request and every 50 ms)."""
        end = time.monotonic() + timeout
        with self.cond:
            while not predicate():
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self.cond.wait(min(left, 0.05))
        return True

    def close(self) -> None:
        if self.prefill_gate is not None:
            self.prefill_gate.set()
        if self.stream_gate is not None:
            self.stream_gate.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def _make_handler(fake: FakeUpstream):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *args):
            pass

        def _any(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            fake.record({"method": self.command, "path": self.path, "headers": list(self.headers.items()),
                         "body": body, "time": time.monotonic()})
            if self.path == "/v1/ahead/prefill":
                self._prefill(body)
            elif self.path == "/v1/project/open":
                # The expert index's answer to a session-open announce: a placement that moved a few experts.
                self._json(200, {"object": "project", "root": json.loads(body).get("path"), "indexed_files": 0,
                                 "status": "placed", "moved": 3, "kept": 0, "wanted": 3, "ms": 2.0})
            elif self.path == "/v1/models":
                self._json(200, {"object": "list", "data": [{"id": "basalt", "object": "model"}]})
            elif self.path == "/slow":
                self._slow()
            elif self.path.split("?")[0].endswith("/chat/completions"):
                self._chat(body)
            else:
                self._json(404, {"error": "not here"})

        do_GET = do_POST = _any

        def _json(self, code, obj):
            data = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _prefill(self, body):
            gate = fake.prefill_gate
            if gate is not None:
                gate.wait(10)
            self._json(200, {"object": "ahead.prefill", "status": "done", "prompt_tokens": len(body) // 4,
                             "reused_tokens": 0, "read_tokens": len(body) // 4 - 1, "ms": 1.5})

        def _chat(self, body):
            data = fake.replies.get(body, fake.default_reply)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            gate = fake.stream_gate
            if gate is not None:
                self.wfile.write(data[:fake.stream_split])
                self.wfile.flush()
                fake.first_piece_sent.set()
                gate.wait(10)
                self.wfile.write(data[fake.stream_split:])
                return
            # Several writes, so the sidecar sees the answer in pieces as a real stream arrives.
            step = max(1, len(data) // 5)
            for i in range(0, len(data), step):
                self.wfile.write(data[i:i + step])
                self.wfile.flush()

        def _slow(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                for i in range(200):
                    self.wfile.write(b"data: {\"n\": %d}\n\n" % i)
                    self.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                fake.client_gone.set()

    return Handler


# ---------------------------------------------------------------------------
# Ports, the sidecar, HTTP helpers
# ---------------------------------------------------------------------------

def bind_in_range(make):
    """Call make(port) on the first port of the allowed range that binds."""
    last = None
    for port in PORT_RANGE:
        try:
            return make(port)
        except OSError as exc:
            last = exc
    raise RuntimeError(f"no free port in {PORT_RANGE.start}..{PORT_RANGE.stop - 1}: {last}")


def start_sidecar(upstream_port: int, ahead: bool = True, timeout: float = 10.0, **options) -> sc.Sidecar:
    """A sidecar in this process on a free port of the range, logging nowhere.

    `options` go to the Sidecar as given (expert_index, rehearse, rehearse_max_tokens).
    """
    side = bind_in_range(lambda port: sc.Sidecar(("127.0.0.1", port), f"http://127.0.0.1:{upstream_port}",
                                                 ahead=ahead, log=sc.Log(quiet=True), ahead_timeout=timeout,
                                                 **options))
    return side.start()


def request(port: int, method: str, path: str, body: bytes = b"", headers=None, timeout: float = 15.0):
    """One request with the given headers in the given order; returns (status, headers, body bytes)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", f"127.0.0.1:{port}")
        for name, value in headers or []:
            conn.putheader(name, value)
        if body or method == "POST":
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body or None)
        resp = conn.getresponse()
        return resp.status, resp.getheaders(), resp.read()
    finally:
        conn.close()


def post_json(port: int, path: str, obj) -> tuple[int, dict]:
    status, _, data = request(port, "POST", path, json.dumps(obj).encode("utf-8"),
                              [("Content-Type", "application/json")])
    return status, json.loads(data.decode("utf-8"))


def get_stats(port: int) -> dict:
    status, _, data = request(port, "GET", "/ahead/stats")
    assert status == 200, status
    return json.loads(data.decode("utf-8"))


def wait_settled(side: sc.Sidecar, timeout: float = 5.0) -> dict:
    """Wait until no draft waits and every draft sent has its answer; returns the stats."""
    end = time.monotonic() + timeout
    while True:
        st = side.stats()
        answered = sum(r["count"] for r in st["total"]["replies"].values())
        if st["waiting_drafts"] == 0 and answered == st["total"]["drafts_sent"]:
            return st
        if time.monotonic() > end:
            raise AssertionError(f"drafts did not settle: {json.dumps(st['total'])}")
        time.sleep(0.02)


def wait_until(predicate, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            return False
        time.sleep(0.02)
    return True


# ---------------------------------------------------------------------------
# opencode-shaped bodies
# ---------------------------------------------------------------------------

SESSION = "ses_test0000000000000000000001"
WORKDIR = "L:\\lab\\proj-x"
TOOLS = [{"type": "function", "function": {"name": "read", "description": "Read a file.",
                                            "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                                                           "required": ["path"]}}}]


def system_prompt(workdir: str = WORKDIR) -> str:
    return ("You are a coding agent.\n<env>\n  Working directory: " + workdir +
            "\n  Platform: win32\n</env>\nAnswer briefly.")


def chat_body(messages: list, tools=True, model: str = "basalt") -> dict:
    """A body in opencode's key order (model, max_tokens, messages, tools, tool_choice, stream, stream_options)."""
    body = {"model": model, "max_tokens": 256, "messages": messages}
    if tools:
        body["tools"] = TOOLS
        body["tool_choice"] = "auto"
    body["stream"] = True
    body["stream_options"] = {"include_usage": True}
    return body


def session_headers(session: str = SESSION) -> list:
    """The headers opencode 1.19.5 sends on a chat request (captured), with this session."""
    return [("Authorization", "Bearer local-basalt"), ("Content-Type", "application/json"),
            ("User-Agent", "opencode/1.19.5 ai-sdk/provider-utils/4.0.23 runtime/bun/1.4.4"),
            ("x-opencode-session-id", session), ("x-session-affinity", session), ("x-session-id", session),
            ("Connection", "keep-alive"), ("Accept", "*/*"), ("Accept-Encoding", "gzip, deflate, br, zstd")]


# ---------------------------------------------------------------------------
# Captured opencode traffic
# ---------------------------------------------------------------------------

def load_captures() -> list[dict]:
    """Every captured request in time order: raw body, parsed body, headers, session, captured answer."""
    out = []
    for path in glob.glob(os.path.join(CAPTURES, "phase-*", "*-request.json")):
        with open(path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        stem = path[:-len("-request.json")]
        with open(stem + "-request-body.bin", "rb") as f:
            raw = f.read()
        with open(stem + "-response.bin", "rb") as f:
            answer = f.read()
        headers = [(k, v) for k, v in meta["headers"]]
        lower = {k.lower(): v for k, v in headers}
        out.append({"name": os.path.relpath(stem, CAPTURES).replace("\\", "/"), "time": meta["time"],
                    "headers": headers, "session": lower.get("x-session-id"), "raw": raw,
                    "body": json.loads(raw.decode("utf-8")), "answer": answer})
    return sorted(out, key=lambda r: r["time"])


def replay_headers(rec: dict) -> list:
    """A capture's headers minus the ones the HTTP client sets itself (Host, Content-Length)."""
    return [(k, v) for k, v in rec["headers"] if k.lower() not in ("host", "content-length")]


def finish_of(answer: bytes) -> str | None:
    """The finish reason of a captured answer."""
    asm = sc.ReplyAssembler()
    asm.feed(answer)
    return asm.finish


def typed_text(message: dict) -> str:
    """What the user typed in a user message: the string, or the last text part of a parts array."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    texts = [p.get("text", "") for p in content or [] if isinstance(p, dict) and p.get("type") == "text"]
    return texts[-1] if texts else ""
