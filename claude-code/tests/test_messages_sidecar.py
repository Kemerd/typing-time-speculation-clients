"""The Claude Code sidecar against a scripted Messages API server: no model, no GPU.

    python -m unittest discover -s claude-code/tests -v

The request shapes are the ones Claude Code 2.1.336 was seen to send (a system
list with cache marks, a "system" message after the user's text, the reply sent
back block for block), rebuilt here with made-up text. Every server binds a
port in 18230..18249, beside the opencode tests' 18205..18229.
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "sidecar"))

import messages_sidecar as ms  # noqa: E402

sc = ms.base
PORT_RANGE = range(18230, 18250)
SESSION = "5f0c7a52-1111-4222-8333-444455556666"
WORKDIR = "L:\\lab\\proj-x"


# ---------------------------------------------------------------------------
# A Messages API event stream in Basalt's shapes
# ---------------------------------------------------------------------------

def sse(name: str, data: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n".encode("utf-8")


def stream_of(blocks: list[dict], stop: str = "end_turn") -> bytes:
    """The event stream that delivers `blocks` (as they will be sent back), each text in two pieces."""
    out = [sse("message_start", {"type": "message_start", "message": {"id": "msg_1", "role": "assistant", "content": []}})]
    for i, block in enumerate(blocks):
        kind = block["type"]
        if kind == "tool_use":
            start, field, text = {**block, "input": {}}, "partial_json", json.dumps(block["input"])
            delta = "input_json_delta"
        else:
            field = "thinking" if kind == "thinking" else "text"
            start, text, delta = {**block, field: ""}, block[field], f"{field}_delta"
        out.append(sse("content_block_start", {"type": "content_block_start", "index": i, "content_block": start}))
        half = len(text) // 2
        for piece in (text[:half], text[half:]):
            if piece:
                out.append(sse("content_block_delta", {"type": "content_block_delta", "index": i,
                                                       "delta": {"type": delta, field: piece}}))
        out.append(sse("content_block_stop", {"type": "content_block_stop", "index": i}))
    out.append(sse("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}}))
    out.append(sse("message_stop", {"type": "message_stop"}))
    return b"".join(out)


REPLY = [{"type": "thinking", "thinking": "A short answer will do.", "signature": ""},
         {"type": "text", "text": "The note says forty-two."}]
TOOL_REPLY = [{"type": "thinking", "thinking": "I should read it.", "signature": ""},
              {"type": "text", "text": "Let me read the note."},
              {"type": "tool_use", "id": "toolu_01", "name": "Read", "input": {"file_path": "note.txt"}}]


class FakeMessages:
    """Records every request; streams the next scripted reply for /v1/messages, answers a draft read with JSON."""

    def __init__(self):
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.script: list[bytes] = []                 # answers for the conversation requests, in order
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                path = self.path.split("?", 1)[0]
                with fake.lock:
                    fake.requests.append({"path": path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                          "json": json.loads(body) if body else None})
                    answer = fake.script.pop(0) if path.endswith("/v1/messages") and fake.script else None
                if path == ms.AHEAD_MESSAGES_PATH:
                    raw = json.dumps({"object": "ahead.prefill", "status": "done", "prompt_tokens": 40,
                                      "reused_tokens": 30, "read_tokens": 10, "ms": 3.0}).encode()
                    ctype = "application/json"
                elif path.endswith("/v1/messages"):
                    raw, ctype = answer if answer is not None else stream_of(REPLY), "text/event-stream"
                else:
                    raw, ctype = b"{}", "application/json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = bind_in_range(lambda port: http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler))
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

    def reads(self) -> list[dict]:
        with self.lock:
            return [r for r in self.requests if r["path"] == ms.AHEAD_MESSAGES_PATH]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def bind_in_range(make):
    last = None
    for port in PORT_RANGE:
        try:
            return make(port)
        except OSError as exc:
            last = exc
    raise RuntimeError(f"no free port in {PORT_RANGE.start}..{PORT_RANGE.stop - 1}: {last}")


# ---------------------------------------------------------------------------
# Claude Code shaped bodies
# ---------------------------------------------------------------------------

def body_of(messages: list, tools: bool = True) -> dict:
    """A /v1/messages body with the fields and the cache marks Claude Code sends."""
    body = {"model": "basalt", "messages": messages,
            "system": [{"type": "text", "text": "x-billing: test"},
                       {"type": "text", "text": "You are a coding agent.", "cache_control": {"type": "ephemeral"}}],
            "metadata": {"user_id": "u"}, "max_tokens": 32000, "output_config": {"effort": "medium"}, "stream": True}
    if tools:
        body["tools"] = [{"name": "Read", "description": "Read a file.",
                          "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}}}]
    return body


def first_messages(text: str = "What does the note say?") -> list:
    """A session's first request: a reminder block before the text, the environment note after it."""
    return [{"role": "user", "content": [{"type": "text", "text": "<system-reminder>\nRules.\n</system-reminder>"},
                                         {"type": "text", "text": text}]},
            {"role": "system", "content": [{"type": "text", "cache_control": {"type": "ephemeral"},
                                            "text": f"# Environment\n - Primary working directory: {WORKDIR}\n - Platform: win32"}]}]


def as_resent(messages: list) -> list:
    """The history as the next request carries it: the cache marks gone, the note a plain string."""
    out = ms.without_cache_marks(messages)
    return [{**m, "content": m["content"][0]["text"]} if m["role"] == "system" else m for m in out]


def post(port: int, path: str, obj, headers=None) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request("POST", path, json.dumps(obj).encode("utf-8"),
                     {"Content-Type": "application/json", "Authorization": "Bearer local-basalt", **(headers or {})})
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def wait_until(predicate, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            return False
        time.sleep(0.02)
    return True


# ---------------------------------------------------------------------------
# The pieces
# ---------------------------------------------------------------------------

class Assembler(unittest.TestCase):
    def feed(self, blocks, stop="end_turn", chunk=17):
        asm = ms.MessagesAssembler()
        raw = stream_of(blocks, stop)
        for i in range(0, len(raw), chunk):               # pieces that cut lines anywhere
            asm.feed(raw[i:i + chunk])
        return asm

    def test_the_reply_comes_back_block_for_block(self):
        asm = self.feed(TOOL_REPLY, "tool_use")
        self.assertEqual(asm.message(), {"role": "assistant", "content": TOOL_REPLY})
        self.assertEqual((asm.finish, asm.error, len(asm.calls)), ("tool_calls", False, 1))

    def test_the_stop_reasons_read_as_the_shared_logic_names_them(self):
        self.assertEqual(self.feed(REPLY).finish, "stop")
        self.assertEqual(self.feed(REPLY, "max_tokens").finish, "length")
        self.assertTrue(any(self.feed(REPLY).content) and any(self.feed(REPLY).reasoning))

    def test_an_error_event_marks_the_stream(self):
        asm = ms.MessagesAssembler()
        asm.feed(sse("error", {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}))
        self.assertTrue(asm.error)
        self.assertIsNone(asm.finish)


class Compare(unittest.TestCase):
    def setUp(self):
        self.history = first_messages()
        self.pred = body_of(self.history + [{"role": "assistant", "content": REPLY}, {"role": "user", "content": "and the"}])

    def real(self, last, extra=()):
        return body_of(as_resent(self.history) + [{"role": "assistant", "content": REPLY}, last, *extra])

    def test_cache_marks_and_the_two_spellings_of_a_text_are_no_difference(self):
        real = self.real({"role": "user", "content": [{"type": "text", "text": "and the date?",
                                                       "cache_control": {"type": "ephemeral"}}]},
                         [{"role": "system", "content": "Deferred tools are available."}])
        real["metadata"], real["max_tokens"] = {"user_id": "other"}, 8000     # nothing a prompt is rendered from
        self.assertIsNone(ms.compare_messages_prediction(self.pred, "and the", real))

    def test_an_edited_message_is_a_draft_mismatch(self):
        miss = ms.compare_messages_prediction(self.pred, "and the", self.real({"role": "user", "content": "or the date?"}))
        self.assertEqual((miss["kind"], miss["index"], miss["at"]), ("draft", 3, 0))

    def test_a_changed_history_or_system_prompt_is_a_context_mismatch(self):
        real = self.real({"role": "user", "content": "and the date?"})
        real["messages"][2] = {"role": "assistant", "content": [{"type": "text", "text": "Something else."}]}
        miss = ms.compare_messages_prediction(self.pred, "and the", real)
        self.assertEqual((miss["kind"], miss["index"], miss["role"]), ("context", 2, "assistant"))
        real = self.real({"role": "user", "content": "and the date?"})
        real["system"][1]["text"] = "You are another agent."
        miss = ms.compare_messages_prediction(self.pred, "and the", real)
        self.assertEqual((miss["kind"], miss["index"], miss["field"]), ("context", -1, "system"))


# ---------------------------------------------------------------------------
# The sidecar end to end
# ---------------------------------------------------------------------------

class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.up = FakeMessages()
        self.addCleanup(self.up.close)
        self.side = bind_in_range(lambda port: sc.Sidecar(("127.0.0.1", port), f"http://127.0.0.1:{self.up.port}",
                                                          log=sc.Log(quiet=True), ahead_timeout=10.0,
                                                          engine_cls=ms.MessagesEngine)).start()
        self.addCleanup(self.side.close)
        self.port = self.side.address[1]

    def turn(self, messages, headers=None, tools=True):
        status, raw = post(self.port, "/v1/messages?beta=true", body_of(messages, tools),
                           {ms.SESSION_HEADER: SESSION, **(headers or {})})
        self.assertEqual(status, 200)
        return raw

    def draft(self, text):
        status, _ = post(self.port, "/ahead/draft", {"session": SESSION, "cwd": WORKDIR, "text": text, "paste": False})
        self.assertEqual(status, 202)

    def total(self):
        return self.side.stats()["total"]

    def test_a_draft_is_read_as_the_request_claude_code_sends_next(self):
        history = first_messages()
        self.assertEqual(self.turn(history), stream_of(REPLY))       # the answer passes through byte for byte
        self.draft("and what is the da")
        self.assertTrue(wait_until(lambda: len(self.up.reads()) == 1))
        read = self.up.reads()[0]
        self.assertEqual(read["headers"]["x-session-id"], SESSION)
        self.assertEqual(read["headers"]["authorization"], "Bearer local-basalt")
        self.assertEqual(read["json"], body_of(history + [{"role": "assistant", "content": REPLY},
                                                         {"role": "user", "content": "and what is the da"}]))
        # the real request: the history without its cache marks, the finished text, a note after it
        self.turn(as_resent(history) + [{"role": "assistant", "content": REPLY},
                                        {"role": "user", "content": "and what is the date?"},
                                        {"role": "system", "content": "Deferred tools are available."}])
        self.assertTrue(wait_until(lambda: self.total()["predictions_checked"] == 1))
        self.assertEqual((self.total()["predictions_prefix"], self.total()["mismatches_context"]), (1, 0))
        self.assertEqual(self.side.stats()["sessions"][SESSION]["cwd"], WORKDIR)

    def test_no_draft_is_read_before_a_turn_has_finished_or_inside_one(self):
        self.draft("hello")                                           # no request of the session seen yet
        self.assertTrue(wait_until(lambda: self.total()["drafts_no_base"] == 1))
        self.up.script.append(stream_of(TOOL_REPLY, "tool_use"))
        history = first_messages()
        self.turn(history)                                            # the reply asks for a tool: the turn is open
        self.draft("meanwhile")
        self.assertTrue(wait_until(lambda: self.total()["drafts_held"] == 1))
        self.assertEqual(self.up.reads(), [])
        self.turn(as_resent(history) + [{"role": "assistant", "content": TOOL_REPLY},
                                        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_01",
                                                                      "content": "forty-two"}]}])
        self.assertTrue(wait_until(lambda: len(self.up.reads()) == 1))   # the turn ended: the held draft goes
        self.assertEqual(self.up.reads()[0]["json"]["messages"][-1], {"role": "user", "content": "meanwhile"})

    def test_a_subagent_and_a_request_without_tools_leave_the_conversation_alone(self):
        history = first_messages()
        self.turn(history)
        self.turn([{"role": "user", "content": "Explore the folder."}], {ms.AGENT_HEADER: "agent-7"})
        self.turn([{"role": "user", "content": "Write a title."}], tools=False)
        self.assertEqual((self.total()["requests_main"], self.total()["requests_side"], self.total()["history_resets"]),
                         (1, 2, 0))
        self.draft("next")
        self.assertTrue(wait_until(lambda: len(self.up.reads()) == 1))
        self.assertEqual(len(self.up.reads()[0]["json"]["messages"]), len(history) + 2)

    def test_a_request_without_tools_that_carries_the_history_resets_it(self):
        history = first_messages()
        self.turn(history)
        self.turn(as_resent(history) + [{"role": "assistant", "content": REPLY},
                                        {"role": "user", "content": "Summarize the conversation."}], tools=False)
        self.assertEqual(self.total()["history_resets"], 1)
        self.draft("after the summary")
        self.assertTrue(wait_until(lambda: self.total()["drafts_no_base"] == 1))
        self.assertEqual(self.up.reads(), [])


if __name__ == "__main__":
    unittest.main()
