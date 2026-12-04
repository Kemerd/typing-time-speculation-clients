"""messages_sidecar.py: a local proxy between Claude Code and Basalt that reads the
user's unfinished message into the conversation while it is still being typed.

    python messages_sidecar.py --listen 127.0.0.1:8082 --upstream http://127.0.0.1:8080
                               [--log FILE] [--no-ahead] [--ahead-timeout S]
                               [--expert-index] [--rehearse] [--rehearse-max-tokens N]

Claude Code's ANTHROPIC_BASE_URL points here (http://127.0.0.1:8082). Every
request is forwarded to the Basalt server unchanged and the answer is streamed
back as it arrives. The transport, the draft queue, the one-slot gating, the
self-check, the project naming and the rehearsals are the opencode sidecar's
(../../opencode/sidecar/ahead_sidecar.py), run here unchanged. This file only
replaces what is tied to the client and the API:

  * The wire. Claude Code speaks the Anthropic Messages API: POST /v1/messages,
    answered by a content-block event stream. A draft is read ahead with
    POST /v1/ahead/messages, the Messages-body twin of /v1/ahead/prefill.

  * The session. Claude Code names it on every request with the
    x-claude-code-session-id header. A subagent's request carries
    x-claude-code-agent-id as well and is left alone: it runs inside a turn of
    the main conversation and has a history of its own.

  * The prediction. Checked against Claude Code 2.1.336 traffic: the next
    request is the last one's messages, then the assistant reply exactly as
    the stream delivered it (thinking blocks with their signature, text,
    tool_use with the parsed input), then the user's message. Reminders and
    environment notes that Claude Code adds ride in "system" messages placed
    AFTER the user's text, so the typed text stays a clean prefix. Cache marks
    (cache_control) move from request to request and change nothing the model
    reads, so the self-check ignores them.

  * The draft's source. Claude Code has no hook of its own on typing; the mod
    in ../mod posts the prompt box to POST /ahead/draft on every edit.

What this does NOT do yet:

  * The first message of a session is not read ahead. Claude Code puts a
    <system-reminder> block in front of the first user text, so a draft there
    would stop being a prefix where the message starts.
  * A rewind (Esc Esc) is not seen. A draft typed right after one is built on
    the old history; the self-check counts it as a context mismatch.

Python 3.10, standard library only. Console and log output are ASCII only.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.parse
from pathlib import Path

# The shared sidecar lives beside the opencode client. It is imported by path so that a clone of this
# repository runs as it is, with nothing to install.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "opencode" / "sidecar"))
import ahead_sidecar as base  # noqa: E402

# ---------------------------------------------------------------------------
# Wire constants
# ---------------------------------------------------------------------------

# Where Basalt reads a Messages-body draft ahead, and where the conversation itself goes.
AHEAD_MESSAGES_PATH = "/v1/ahead/messages"
MESSAGES_PATH = "/v1/messages"

# The headers Claude Code names its session and a subagent's loop under (llm-gateway-protocol docs).
SESSION_HEADER = "x-claude-code-session-id"
AGENT_HEADER = "x-claude-code-agent-id"

# The working directory line of the environment note Claude Code sends in a system message.
WORKDIR_RE = re.compile(r"^[ \t]*-?[ \t]*Primary working directory:[ \t]*(.+?)[ \t]*$", re.MULTILINE)

# The Messages API's stop reasons, in the names the shared logic gates on.
FINISH = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "length"}

# The top-level fields a prompt is rendered from. The rest (metadata, safeguards, the token cap, cache
# settings) differ between requests without changing a token the model reads.
RENDER_KEYS = ("model", "system", "tools", "tool_choice", "thinking", "output_config")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def without_cache_marks(value):
    """A JSON value with every "cache_control" key removed, at any depth. The input is left as it is."""
    if isinstance(value, dict):
        return {k: without_cache_marks(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [without_cache_marks(v) for v in value]
    return value


def as_blocks(content) -> list:
    """Message content as a list of blocks without cache marks: a string is one text block."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return without_cache_marks(content)
    return []


def same_text(blocks: list) -> str | None:
    """The joined text of a block list made of text blocks alone; None when it holds anything else."""
    parts = []
    for block in blocks:
        if not (isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)):
            return None
        parts.append(block["text"])
    return "".join(parts)


def normal_message(message) -> dict:
    """A message in the one form two requests are compared in: its role and its blocks, cache marks dropped."""
    if not isinstance(message, dict):
        return {"role": None, "content": []}
    return {"role": message.get("role"), "content": as_blocks(message.get("content"))}


def system_texts(body: dict) -> list[str]:
    """Every system text of a request: the top-level "system" and each message with the role "system"."""
    texts = []
    for content in [body.get("system")] + [m.get("content") for m in body.get("messages") or []
                                           if isinstance(m, dict) and m.get("role") == "system"]:
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.extend(p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    return texts


# ---------------------------------------------------------------------------
# The answer's event stream
# ---------------------------------------------------------------------------

class MessagesAssembler:
    """Rebuilds the assistant message Claude Code will send back from a Messages API event stream.

    Checked against Claude Code 2.1.336: the reply comes back with its content
    blocks in stream order, a thinking block with its "signature" (Basalt sends
    an empty one), a text block, a tool_use block with "input" as the object the
    input_json_delta pieces spell.

    The attributes the shared logic reads are kept under ReplyAssembler's names:
    `content` and `reasoning` (the pieces streamed so far), `calls` (the tool
    calls by block index), `finish` (in OpenAI's words) and `error`.
    """

    def __init__(self):
        self.buf = bytearray()
        self.blocks: dict[int, dict] = {}       # index -> the block as it will be sent back
        self.json_parts: dict[int, list[str]] = {}   # index -> a tool call's input, in pieces
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.calls: dict[int, dict] = {}
        self.finish: str | None = None
        self.error = False

    def feed(self, data: bytes) -> None:
        """Take the next bytes of the stream; complete lines are parsed, a partial one waits for the rest."""
        self.buf += data
        while True:
            end = self.buf.find(b"\n")
            if end < 0:
                return
            line = bytes(self.buf[:end]).rstrip(b"\r")
            del self.buf[:end + 1]
            self._line(line)

    def _line(self, line: bytes) -> None:
        # Only "data:" lines carry events; the "event:" names repeat each payload's own "type".
        if not line.startswith(b"data:"):
            return
        payload = line[5:].strip()
        if not payload:
            return
        event = json.loads(payload)
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "error" or event.get("error") is not None:
            self.error = True                         # a stream that reports an error is no base to predict from
        elif kind == "content_block_start":
            self._start(event.get("index"), event.get("content_block"))
        elif kind == "content_block_delta":
            self._delta(event.get("index"), event.get("delta"))
        elif kind == "message_delta":
            reason = (event.get("delta") or {}).get("stop_reason")
            if isinstance(reason, str) and reason:
                self.finish = FINISH.get(reason, reason)

    def _start(self, index, block) -> None:
        """A block opens: it is kept as sent, and its text fields grow with the deltas."""
        if not isinstance(index, int) or not isinstance(block, dict):
            return
        self.blocks[index] = dict(block)
        if block.get("type") == "tool_use":
            self.json_parts[index] = []
            self.calls[index] = self.blocks[index]

    def _delta(self, index, delta) -> None:
        block = self.blocks.get(index) if isinstance(index, int) else None
        if block is None or not isinstance(delta, dict):
            return
        kind = delta.get("type")
        if kind == "text_delta" and isinstance(delta.get("text"), str):
            block["text"] = (block.get("text") or "") + delta["text"]
            self.content.append(delta["text"])
        elif kind == "thinking_delta" and isinstance(delta.get("thinking"), str):
            block["thinking"] = (block.get("thinking") or "") + delta["thinking"]
            self.reasoning.append(delta["thinking"])
        elif kind == "signature_delta" and isinstance(delta.get("signature"), str):
            block["signature"] = (block.get("signature") or "") + delta["signature"]
        elif kind == "input_json_delta" and isinstance(delta.get("partial_json"), str):
            self.json_parts.setdefault(index, []).append(delta["partial_json"])

    def message(self) -> dict:
        """The assistant message as Claude Code sends it back on the next request."""
        blocks = []
        for index in sorted(self.blocks):
            block = dict(self.blocks[index])
            if block.get("type") == "tool_use":
                # The input arrived as JSON text in pieces; a call with no pieces has the empty object.
                text = "".join(self.json_parts.get(index) or [])
                try:
                    block["input"] = json.loads(text) if text.strip() else {}
                except ValueError:
                    block["input"] = {}
            blocks.append(block)
        return {"role": "assistant", "content": blocks}


# ---------------------------------------------------------------------------
# Prediction check
# ---------------------------------------------------------------------------

def compare_messages_prediction(pred: dict, draft: str, real: dict) -> dict | None:
    """Check that a real /v1/messages request extends the body a draft predicted; None when it does.

    The comparison is of what the server renders, not of bytes: cache marks are
    ignored, a string and a list of text blocks with the same text are equal,
    and only the fields a prompt is rendered from are looked at. The record of
    a mismatch has the opencode sidecar's shape (compare_prediction there):
    "context" for anything before the draft, "draft" for the user's message.
    """
    for key in RENDER_KEYS:
        p, r = without_cache_marks(pred.get(key)), without_cache_marks(real.get(key))
        if base.stringify(p) != base.stringify(r):
            return {"index": -1, "field": key, "kind": "context", **base._value_diff(p, r, excerpt=True)}

    pm, rm = pred.get("messages") or [], real.get("messages")
    if not pm:
        return {"index": -1, "field": "messages", "kind": "context", "predicted": "no messages", "real": "-"}
    if not isinstance(rm, list):
        return {"index": -1, "field": "messages", "kind": "context", "predicted": "list", "real": type(rm).__name__}
    n = len(pm)
    # Everything before the draft must render the same.
    for i in range(n - 1):
        if i >= len(rm):
            return {"index": i, "field": "messages", "kind": "context",
                    "predicted": f"{n} messages", "real": f"{len(rm)} messages"}
        p, r = normal_message(pm[i]), normal_message(rm[i])
        if base.stringify(p) != base.stringify(r):
            field = "role" if p["role"] != r["role"] else "content"
            return {"index": i, "field": field, "kind": "context", "role": p["role"],
                    **base._value_diff(p[field], r[field], excerpt=p["role"] != "user")}

    # The draft's own message: a user's text that the draft is a start of.
    i = n - 1
    if i >= len(rm):
        return {"index": i, "field": "messages", "kind": "context",
                "predicted": f"{n} messages", "real": f"{len(rm)} messages"}
    last = normal_message(rm[i])
    if last["role"] != "user":
        return {"index": i, "field": "role", "kind": "context", "predicted": "user", "real": last["role"]}
    text = same_text(last["content"])
    if text is None:
        return {"index": i, "field": "content", "kind": "draft", "predicted": "text",
                "real": f"blocks of {[b.get('type') if isinstance(b, dict) else '?' for b in last['content']]}"}
    if not text.startswith(draft):
        return {"index": i, "field": "content", "kind": "draft", "at": base.first_diff(draft, text),
                "draft_chars": len(draft), "sent_chars": len(text)}
    return None


# ---------------------------------------------------------------------------
# The ahead logic, in Claude Code's dialect
# ---------------------------------------------------------------------------

class MessagesEngine(base.AheadEngine):
    """The opencode sidecar's engine with the wire, the session and the prediction of Claude Code."""

    ahead_path = AHEAD_MESSAGES_PATH
    chat_path = MESSAGES_PATH

    def new_assembler(self):
        return MessagesAssembler()

    def parse(self, method: str, path: str, body: bytes) -> dict | None:
        """The body of a POST to /v1/messages (Claude Code adds ?beta=true) with a "messages" list; else None.

        /v1/messages/count_tokens ends otherwise and is passed through untracked.
        """
        if method != "POST" or not urllib.parse.urlsplit(path).path.endswith(MESSAGES_PATH):
            return None
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(parsed, dict) or not isinstance(parsed.get("messages"), list):
            return None
        return parsed

    def session_id(self, headers) -> str | None:
        """Claude Code's own session header first; the shared ones for any other Messages client."""
        if headers is None:
            return None
        value = headers.get(SESSION_HEADER)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return base.session_of(headers)

    def is_child(self, headers) -> bool:
        value = headers.get(AGENT_HEADER) if headers is not None else None
        return isinstance(value, str) and bool(value.strip())

    def kind_of(self, parsed: dict, headers) -> str | None:
        """What a request is when it is not the main conversation.

        "agent": a subagent's loop, which shares the session's header. "aux": a
        request without tools (a title, a summary of a tool's output), which
        leaves the history alone. "other": a request without tools that carries
        at least as many messages as the session's last conversation request,
        which is how a compaction looks: the history after it is another one.
        """
        if self.is_child(headers):
            return "agent"
        if parsed.get("tools"):
            return None
        sid = self.session_id(headers)
        with self.cond:
            state = self.sessions.get(sid) if sid is not None else None
            known = len(state.body["messages"]) if state is not None and state.body is not None else None
        if known is not None and len(parsed["messages"]) >= known:
            return "other"
        return "aux"

    def workdir(self, parsed: dict) -> str | None:
        """The working directory of the environment note, wherever Claude Code put it."""
        for text in system_texts(parsed):
            m = WORKDIR_RE.search(text)
            if m:
                return m.group(1)
        return None

    def starts_turn(self, msgs: list) -> bool:
        """True when the newest message that is not a system note is the user's own text.

        The Messages API has no "tool" role: a tool's result comes back in a user message of
        tool_result blocks, which continues the turn. And Claude Code may put a system note after
        the user's text, so the last message says nothing by itself.
        """
        for message in reversed(msgs):
            if not isinstance(message, dict) or message.get("role") == "system":
                continue
            if message.get("role") != "user":
                return False
            content = message.get("content")
            return not (isinstance(content, list) and any(
                isinstance(block, dict) and block.get("type") == "tool_result" for block in content))
        return False

    def rehearsal_of(self, body: dict) -> dict:
        """The request as a fork with its token cap lowered. A Messages body always carries "max_tokens"."""
        out = dict(body)
        own = out.get("max_tokens")
        own_ok = isinstance(own, int) and not isinstance(own, bool) and own >= 1
        out["max_tokens"] = min(own, self.rehearse_cap) if own_ok else self.rehearse_cap
        out["fork"] = True
        return out

    def compare(self, pred: dict, draft: str, real: dict) -> dict | None:
        return compare_messages_prediction(pred, draft, real)

    def _learn_reminders(self, old: list, new: list) -> None:
        """Nothing to learn: Claude Code's reminders are system messages after the user's text, kept in the history."""

    def _build(self, state: base.SessionState, draft: dict):
        """The body Claude Code is predicted to send next, and the Authorization to send it with (lock held).

        Only a conversation the sidecar has seen a finished turn of: a new
        session's first message has a reminder block in front of the text, so
        no draft of it is a prefix of its request.
        """
        if state.body is None or state.finish != "stop" or state.reply is None:
            return None
        msgs = list(state.body["messages"]) + [state.reply, {"role": "user", "content": draft["text"]}]
        return {k: (msgs if k == "messages" else v) for k, v in state.body.items()}, state.auth


def main(argv: list[str] | None = None) -> int:
    return base.main(argv, engine_cls=MessagesEngine, client="Claude Code", port=8082)


if __name__ == "__main__":
    sys.exit(main())
