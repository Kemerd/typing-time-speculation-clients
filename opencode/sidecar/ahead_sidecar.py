"""ahead_sidecar.py: a local proxy between opencode and Basalt that reads the
user's unfinished message into the conversation while it is still being typed.

    python ahead_sidecar.py --listen 127.0.0.1:8081 --upstream http://127.0.0.1:8080
                            [--log FILE] [--no-ahead] [--ahead-timeout S]
                            [--expert-index] [--rehearse] [--rehearse-max-tokens N]

opencode's provider baseURL points here (http://127.0.0.1:8081/v1). Every
request is forwarded to the upstream Basalt server unchanged (method, path,
headers, body; with --expert-index a conversation request gains one header,
below) and the answer is streamed back chunk by chunk as it arrives.
A client that hangs up is propagated upstream by closing the upstream socket.

On top of that, unless --no-ahead is given:

  * Session tracking. Each conversation request (a /chat/completions body with
    "tools", identified by its x-session-id header) is remembered per session,
    with the assistant reply rebuilt from the streamed answer (content,
    reasoning, tool calls). opencode's title request (no "tools", system
    prompt "You are a title generator.") is not tracked. Any other request of
    a session without "tools" (a compaction) rewrites that session's history,
    so the session has nothing to build on until its next conversation request.

  * POST /ahead/draft {"session", "cwd", "text", "paste", "messages"?} and
    POST /ahead/open {"session", "cwd", "messages"?} answer 202 at once. One
    worker thread builds the request opencode will send next (the session's
    last request, its last user message without the reminders opencode adds
    to the newest one only, + the reply as opencode sends it back + a user
    message holding the draft) and posts it to the upstream's
    /v1/ahead/prefill. The newest draft of a session replaces one still
    waiting. Every draft waits while any session is mid-turn (a reply
    streaming, or tool calls whose results have not come back, for up to
    TOOL_TURN_WINDOW_S): with one slot, a draft read then would push that
    conversation out. A session's own unfinished turn holds its drafts until
    its next reply. A draft whose "messages" count is below the one reported
    since the last reply comes from a reverted (undone) history and is not
    sent. A session the sidecar has not seen a request of is built from the
    newest top-level (not subagent) request of the same working directory
    (system prompt and tools), but only when the caller says it is empty
    ("messages": 0); otherwise nothing is sent for it.

  * Self-check. When a session's next real request arrives, it is compared
    with the body its last draft predicted. Whether the prediction was a
    prefix, and where it first differed if not, is logged and counted.

  * GET /ahead/stats returns the counters per session and in total.

  * --expert-index, for a Basalt server run with its expert index. Every
    conversation request forwarded, every draft read and every rehearsal names
    the session's working directory as its project (the x-basalt-project
    header; a request that already names one is left alone, and so are title
    and compaction requests), so the server learns what the project's replies
    route to and places those experts while the user types. /ahead/open also
    announces the project (POST /v1/project/open) before its read. A working
    directory a header cannot carry (a character outside Latin-1) is not
    named.

  * --rehearse (Prediction++; implies --expert-index). After a draft is read,
    the request opencode would send for it now is sent ahead to
    /v1/chat/completions with "fork": true and its token cap lowered to
    --rehearse-max-tokens. The server generates the reply that would open the
    turn, puts the conversation back where the draft read left it, and keeps
    where that reply routed as the session's prediction. The reply itself is
    read and thrown away: opencode runs its own tools, so nothing of it can be
    handed over. A draft is rehearsed once it is REHEARSE_MIN_CHARS long, and
    again only after it changed by REHEARSE_MIN_NEW_CHARS (counted from the
    first character that differs). Any request opencode sends stops a running
    rehearsal by closing its socket; a newer draft of the same session stops
    one that has not started to generate.

Everything the ahead logic does is fail-open: an exception inside it is logged
and counted, and never changes what a proxied request sees. Log lines go
through a bounded queue to one writer thread, so a console that blocks (a
QuickEdit selection) never stalls a request; lines that do not fit are dropped
and counted. Nothing the user wrote reaches the console or the log: draft
text is kept in memory only, and a mismatch is logged as positions, lengths,
roles and short hashes. A mismatch excerpt is kept in /ahead/stats memory only,
and never for a user message.

Python 3.10, standard library only. Console and log output are ASCII only.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import http.server
import json
import os
import queue
import re
import select
import socket
import sys
import threading
import time
import traceback
import urllib.parse
from collections import OrderedDict

# ---------------------------------------------------------------------------
# Wire constants
# ---------------------------------------------------------------------------

# Hop-by-hop headers (RFC 9110 section 7.6.1) describe one connection, not the
# message, so a proxy never forwards them. Host is rewritten for the upstream.
HOP_BY_HOP = frozenset((
    "connection", "keep-alive", "proxy-connection", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
))

# The headers opencode names its session under, in the order they are trusted.
# The first one is the header Basalt reads (it also reads x-session-affinity).
SESSION_HEADERS = ("x-session-id", "x-session-affinity", "x-opencode-session-id")

# The header the draft reads are sent with.
SESSION_HEADER_OUT = "x-session-id"

# Basalt's read-ahead endpoint (docs/configuration/ahead-prefill.md).
AHEAD_PATH = "/v1/ahead/prefill"

# Where a rehearsal goes: the chat endpoint itself, as the request it rehearses will.
CHAT_PATH = "/v1/chat/completions"

# The expert index (docs/configuration/expert-index.md): the header a request names its project
# folder under, and the call that announces a session opened in one.
PROJECT_HEADER = "x-basalt-project"
PROJECT_OPEN_PATH = "/v1/project/open"

# The token-cap fields of a chat body, in the order Basalt reads them.
MAX_TOKENS_KEYS = ("max_completion_tokens", "max_tokens")

# opencode's title request starts its system prompt with this line.
TITLE_PREFIX = "You are a title generator."

# A subagent (task tool) session names its parent under these headers (opencode 1.19.5 request.ts).
PARENT_HEADERS = ("x-parent-session-id", "x-opencode-parent-session-id")

# The working directory line of opencode's <env> block in the system prompt.
WORKDIR_RE = re.compile(r"^[ \t]*Working directory:[ \t]*(.+?)[ \t]*$", re.MULTILINE)

# opencode wraps the per-request reminders (plan mode, the plan-to-build switch) in these tags. They are
# appended as text parts to the newest user message of each request and never saved, so the next turn
# sends that message without them.
REMINDER_OPEN = "<system-reminder>"
REMINDER_CLOSE = "</system-reminder>"

# A session whose reply ended in tool calls is taken to be mid-turn (its tools running, the results on
# their way) for this long. Past it, the calls are taken to be rejected or abandoned, and other sessions'
# drafts go ahead.
TOOL_TURN_WINDOW_S = 120.0

# A rehearsal (--rehearse) is worth its energy only for a draft that says something, and a second
# one only for a draft that changed: the values the benchmark's rehearsals were measured with.
REHEARSE_MAX_TOKENS = 256             # tokens a rehearsed reply may run to (--rehearse-max-tokens)
REHEARSE_MIN_CHARS = 12               # no rehearsal of a shorter draft
REHEARSE_MIN_NEW_CHARS = 24           # nor of one that changed less than this since the last rehearsal

# Bounds that keep a long-running sidecar's memory flat.
MAX_SESSIONS = 64                     # sessions remembered, least recently used dropped
MAX_DIRS = 32                         # working directories remembered for new sessions
MAX_REMINDERS = 32                    # reminder texts remembered (by hash) as dropped or kept
MAX_LOCAL_BODY = 16 * 1024 * 1024     # largest /ahead/* request body accepted
READ_CHUNK = 64 * 1024                # most bytes forwarded per read of the upstream answer
EXCERPT = 60                          # characters kept on each side of a mismatch (stats memory only)
HASH_CHARS = 12                       # hex digits of the short hashes in mismatch records
LOG_QUEUE_MAX = 4096                  # log lines waiting for the writer thread before new ones are dropped


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def stringify(value) -> bytes:
    """Serialise like JavaScript's JSON.stringify: compact, key order kept, non-ASCII raw UTF-8.

    opencode's request bodies are JSON.stringify output, so a body rebuilt this
    way is byte-identical to the one opencode will send.
    """
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def ascii_text(text: str, limit: int = 400) -> str:
    """A string made safe for an ASCII console: non-ASCII and control characters escaped, length capped."""
    out = ascii(text)[1:-1]
    return out if len(out) <= limit else out[:limit] + "..."


def norm_dir(path) -> str:
    """A working directory in one canonical form, so the TUI's path and the system prompt's path compare equal.

    Separators become "/", trailing separators go, and on Windows the comparison
    ignores case (drive letters and folder names are case-insensitive there).
    """
    if not isinstance(path, str):
        return ""
    p = path.strip().replace("\\", "/")
    while len(p) > 1 and p.endswith("/") and not p.endswith(":/"):
        p = p[:-1]
    return p.casefold() if os.name == "nt" else p


def first_diff(a: str, b: str) -> int:
    """Index of the first character where two strings differ (the shorter length when one is a prefix)."""
    n = min(len(a), len(b))
    for i in range(n):
        if a[i] != b[i]:
            return i
    return n


def session_of(headers) -> str | None:
    """The opencode session a request belongs to, from its headers (case-insensitive), or None."""
    if headers is None:
        return None
    for name in SESSION_HEADERS:
        value = headers.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def workdir_of(body: dict) -> str | None:
    """The working directory named in a request's system prompt (opencode's <env> block), or None."""
    msgs = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(msgs, list) or not msgs or not isinstance(msgs[0], dict):
        return None
    content = msgs[0].get("content")
    if msgs[0].get("role") != "system" or not isinstance(content, str):
        return None
    m = WORKDIR_RE.search(content)
    return m.group(1) if m else None


def parsed_chat(method: str, path: str, body: bytes) -> dict | None:
    """The body of a POST to a chat completions route as a dict with a "messages" list; None for anything else."""
    if method != "POST" or not urllib.parse.urlsplit(path).path.endswith("/chat/completions"):
        return None
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None                                   # not JSON: nothing to track, the upstream answers it
    if not isinstance(parsed, dict) or not isinstance(parsed.get("messages"), list):
        return None
    return parsed


def project_value(cwd) -> str | None:
    """A working directory as the value of the project header, or None when a header cannot carry it.

    A header line is Latin-1 and one line long, so a path with any other
    character, or with a control character, is left unnamed: a wrong project
    would teach the server's index the wrong thing.
    """
    if not isinstance(cwd, str):
        return None
    value = cwd.strip()
    if not value or any(ord(c) < 32 or ord(c) == 127 or ord(c) > 255 for c in value):
        return None
    return value


def rehearsal_body(body: dict, cap: int) -> dict:
    """The request `body` as a rehearsal: a fork, with every token cap it carries lowered to `cap`.

    Nothing else differs, so the prompt renders as the real request's will. A
    body without a cap, or with one that means "the rest of the context" (0,
    -1, null), gets `cap`.
    """
    out = dict(body)
    capped = False
    for key in MAX_TOKENS_KEYS:
        if key not in out:
            continue
        own = out[key]
        own_ok = isinstance(own, int) and not isinstance(own, bool) and own >= 1
        out[key] = min(own, cap) if own_ok else cap
        capped = True
    if not capped:
        out["max_tokens"] = cap
    # The server mounts the state the request started from when it ends or is stopped.
    out["fork"] = True
    return out


def side_kind(body: dict) -> str | None:
    """What a request is when it is not the conversation itself.

    None for a conversation request (it carries "tools"); "title" for
    opencode's title generator; "other" for any other request without tools,
    such as a compaction, which replaces the session's history with a summary.
    """
    msgs = body.get("messages")
    if isinstance(msgs, list) and msgs and isinstance(msgs[0], dict):
        content = msgs[0].get("content")
        if msgs[0].get("role") == "system" and isinstance(content, str) and content.startswith(TITLE_PREFIX):
            return "title"
    return None if "tools" in body else "other"


def is_child_request(headers) -> bool:
    """True for a subagent (task tool) session's request: it names a parent session."""
    if headers is None:
        return False
    for name in PARENT_HEADERS:
        value = headers.get(name)
        if isinstance(value, str) and value.strip():
            return True
    return False


def short_hash(text: str) -> str:
    """A short, stable fingerprint of a text that does not reveal it."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:HASH_CHARS]


def text_parts(content) -> list | None:
    """A user message's content as a parts list (a string is one text part); None for anything else."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content if isinstance(content, list) else None


def is_text_part(part) -> bool:
    """A {"type": "text", "text": ...} part."""
    return isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)


def looks_like_reminder(part) -> bool:
    """A text part that is wholly one <system-reminder> block, the form of opencode's per-request reminders."""
    if not is_text_part(part):
        return False
    text = part["text"].strip()
    return text.startswith(REMINDER_OPEN) and text.endswith(REMINDER_CLOSE)


def last_user_index(msgs: list) -> int | None:
    """Index of the last message with role "user", or None."""
    for i in range(len(msgs) - 1, -1, -1):
        if isinstance(msgs[i], dict) and msgs[i].get("role") == "user":
            return i
    return None


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

class Log:
    """Timestamped ASCII lines to stderr and, when asked for, appended to a file.

    Callers only format the line and queue it (never blocking); one daemon
    thread does the writing. A console that stops accepting output, such as a
    Windows console with a QuickEdit selection or a pipe nobody reads, then
    stalls only that thread. When the queue is full a line is dropped and
    counted instead of waiting.
    """

    def __init__(self, path: str | None = None, quiet: bool = False):
        self.quiet = quiet
        self.file = None
        self.dropped = 0
        self.lock = threading.Lock()                  # guards `dropped`
        self.queue: "queue.Queue[str | None]" = queue.Queue(maxsize=LOG_QUEUE_MAX)
        self.thread: threading.Thread | None = None
        if path:
            # Line-buffered UTF-8 append, so a crash loses at most the line being written.
            self.file = open(path, "a", encoding="utf-8", newline="\n", buffering=1)
        # A writer thread only when there is somewhere to write.
        if not quiet or self.file is not None:
            self.thread = threading.Thread(target=self._drain, name="sidecar-log", daemon=True)
            self.thread.start()

    def event(self, name: str, **fields) -> None:
        """Queue one line: time, event name, then key=value pairs (values made ASCII-safe). Never blocks."""
        if self.thread is None:
            return
        parts = [time.strftime("%Y-%m-%d %H:%M:%S"), name]
        for key, value in fields.items():
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=True)
            parts.append(f"{key}={ascii_text(text)}")
        try:
            self.queue.put_nowait(" ".join(parts) + "\n")
        except queue.Full:
            with self.lock:
                self.dropped += 1

    def _drain(self) -> None:
        """The writer thread: one line at a time to stderr and the file, until the closing marker."""
        while True:
            line = self.queue.get()
            if line is None:
                return
            if not self.quiet:
                try:
                    sys.stderr.write(line)
                    sys.stderr.flush()
                except (OSError, ValueError, AttributeError):
                    pass
            if self.file is not None:
                try:
                    self.file.write(line)
                except (OSError, ValueError):
                    pass

    def close(self, timeout: float = 2.0) -> None:
        """Write what is queued (waiting at most `timeout` for a blocked console), then close the file."""
        if self.thread is not None:
            try:
                self.queue.put(None, timeout=timeout)
            except queue.Full:
                pass
            self.thread.join(timeout)
            if self.thread.is_alive():
                return                               # still blocked in a write: the daemon thread keeps the file
            self.thread = None
        if self.file is not None:
            try:
                self.file.close()
            except OSError:
                pass
            self.file = None


# ---------------------------------------------------------------------------
# The streamed reply, rebuilt the way opencode sends it back
# ---------------------------------------------------------------------------

class ReplyAssembler:
    """Rebuilds the assistant message opencode will send back from an OpenAI chat SSE stream.

    Verified against captured opencode 1.19.5 traffic: "content" is always
    present (the joined deltas, "" when no text streamed); "reasoning_content"
    only when reasoning streamed; "tool_calls" only when calls streamed, each
    {id, type: "function", function: {name, arguments}} with the argument
    fragments joined unchanged.
    """

    def __init__(self):
        self.buf = bytearray()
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
        # Only "data:" lines carry events; comments, event names and blank separators are skipped.
        if not line.startswith(b"data:"):
            return
        payload = line[5:].strip()
        if not payload or payload == b"[DONE]":
            return
        event = json.loads(payload)
        if not isinstance(event, dict):
            return
        # A stream that reports an error has no reply worth predicting from.
        if event.get("error") is not None:
            self.error = True
        for choice in event.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str):
                self.content.append(delta["content"])
            # opencode's provider reads either reasoning field and sends it back as reasoning_content.
            reasoning = delta.get("reasoning_content")
            if reasoning is None:
                reasoning = delta.get("reasoning")
            if isinstance(reasoning, str):
                self.reasoning.append(reasoning)
            for call in delta.get("tool_calls") or []:
                self._tool_delta(call)
            if choice.get("finish_reason"):
                self.finish = choice["finish_reason"]

    def _tool_delta(self, call) -> None:
        """Merge one streamed tool-call fragment into the call at its index."""
        if not isinstance(call, dict):
            return
        index = call.get("index", 0)
        slot = self.calls.setdefault(index, {"id": None, "name": None, "arguments": []})
        slot["id"] = call.get("id") or slot["id"]
        fn = call.get("function") or {}
        slot["name"] = fn.get("name") or slot["name"]
        if isinstance(fn.get("arguments"), str):
            slot["arguments"].append(fn["arguments"])

    def message(self) -> dict:
        """The assistant message as opencode sends it back on the next request."""
        msg = {"role": "assistant", "content": "".join(self.content)}
        reasoning = "".join(self.reasoning)
        if reasoning:
            msg["reasoning_content"] = reasoning
        if self.calls:
            msg["tool_calls"] = [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": "".join(c["arguments"])}}
                for _, c in sorted(self.calls.items())
            ]
        return msg


# ---------------------------------------------------------------------------
# Prediction check
# ---------------------------------------------------------------------------

def _value_diff(pred, real, excerpt: bool) -> dict:
    """Where two JSON values first differ: the character index, each side's length and short hash.

    With `excerpt`, a few characters around the difference are added under
    "excerpt". That key is kept in /ahead/stats memory only and never logged.
    """
    a = pred if isinstance(pred, str) else stringify(pred).decode("utf-8")
    b = real if isinstance(real, str) else stringify(real).decode("utf-8")
    at = first_diff(a, b)
    out = {"at": at, "predicted_chars": len(a), "real_chars": len(b),
           "predicted_hash": short_hash(a), "real_hash": short_hash(b)}
    if excerpt:
        lo = max(0, at - EXCERPT)
        # Kept as they are; the stats JSON escapes them on the way out.
        out["excerpt"] = {"predicted": a[lo:at + EXCERPT], "real": b[lo:at + EXCERPT]}
    return out


def _message_diff(pred: dict, real) -> tuple[str, dict]:
    """The first field in which two messages differ, located without the text of a user message."""
    if not isinstance(real, dict):
        return "message", {"predicted": "object", "real": type(real).__name__}
    if list(pred) != list(real):
        return "keys", {"predicted": list(pred), "real": list(real)}
    # What the user wrote is never copied into a record, even into memory.
    private = pred.get("role") == "user" or real.get("role") == "user"
    for key in pred:
        if stringify(pred[key]) != stringify(real[key]):
            return key, _value_diff(pred[key], real[key], excerpt=not private)
    return "bytes", {}


def compare_prediction(pred: dict, draft: str, real: dict) -> dict | None:
    """Check that a real request extends the body a draft predicted; None when it does.

    Every top-level field but "messages" must be identical, every predicted
    message before the draft must equal the real one at that index, and the
    real message at the draft's index must be a user message whose text starts
    with the draft. A mismatch names the message index (-1 for a top-level
    field), the field, and its kind:

      "context"  something before the draft changed: the prompt prefix was not
                 stable (system prompt, tools, history, the rebuilt reply)
      "draft"    the user's message itself: edited after the draft, or sent as
                 a parts array (attachments, editor context, a reminder)

    A record holds positions, lengths, field names, roles and short hashes. A
    difference outside every user message also carries an "excerpt" of each
    side, for /ahead/stats only; a "draft" mismatch never holds text.
    """
    pkeys = [k for k in pred if k != "messages"]
    rkeys = [k for k in real if k != "messages"]
    if pkeys != rkeys:
        return {"index": -1, "field": "keys", "kind": "context", "predicted": pkeys, "real": rkeys}
    for key in pkeys:
        if stringify(pred[key]) != stringify(real[key]):
            return {"index": -1, "field": key, "kind": "context", **_value_diff(pred[key], real[key], excerpt=True)}

    pm, rm = pred.get("messages") or [], real.get("messages")
    if not pm:
        return {"index": -1, "field": "messages", "kind": "context", "predicted": "no messages", "real": "-"}
    if not isinstance(rm, list):
        return {"index": -1, "field": "messages", "kind": "context", "predicted": "list", "real": type(rm).__name__}
    n = len(pm)
    # Everything before the draft must be byte-identical.
    for i in range(n - 1):
        if i >= len(rm):
            return {"index": i, "field": "messages", "kind": "context",
                    "predicted": f"{n} messages", "real": f"{len(rm)} messages"}
        if stringify(pm[i]) != stringify(rm[i]):
            field, detail = _message_diff(pm[i], rm[i])
            return {"index": i, "field": field, "kind": "context", "role": pm[i].get("role"), **detail}

    # The draft's own message: a user's text that the draft is a start of.
    i = n - 1
    if i >= len(rm):
        return {"index": i, "field": "messages", "kind": "context",
                "predicted": f"{n} messages", "real": f"{len(rm)} messages"}
    last = rm[i]
    if not isinstance(last, dict) or last.get("role") != "user":
        role = last.get("role") if isinstance(last, dict) else type(last).__name__
        return {"index": i, "field": "role", "kind": "context", "predicted": "user", "real": role}
    if list(last) != ["role", "content"]:
        return {"index": i, "field": "keys", "kind": "draft", "predicted": ["role", "content"], "real": list(last)}
    content = last.get("content")
    if not isinstance(content, str):
        return {"index": i, "field": "content", "kind": "draft", "predicted": "text",
                "real": f"parts array of {len(content) if isinstance(content, list) else 0}"}
    if not content.startswith(draft):
        return {"index": i, "field": "content", "kind": "draft", "at": first_diff(draft, content),
                "draft_chars": len(draft), "sent_chars": len(content)}
    return None


# ---------------------------------------------------------------------------
# Counters
# ---------------------------------------------------------------------------

def new_counters() -> dict:
    """The counters kept per session and in total."""
    return {
        "requests_main": 0,          # conversation requests seen
        "requests_side": 0,          # title and other side requests (not tracked)
        "history_resets": 0,         # side requests other than the title (compactions) that dropped the base
        "drafts_received": 0,        # /ahead/draft and /ahead/open calls
        "drafts_sent": 0,            # bodies posted to /v1/ahead/prefill
        "drafts_replaced": 0,        # waiting drafts a newer one replaced
        "drafts_held": 0,            # drafts held while a session was mid-turn
        "drafts_unchanged": 0,       # drafts whose body equalled the last one already read
        "drafts_no_base": 0,         # drafts with nothing to build on (no request seen, a reset, or a revert)
        "drafts_dropped": 0,         # waiting drafts a real request made pointless
        "replies": {},               # status -> {count, read_tokens, ms}
        "announces": {},             # /v1/project/open answers (--expert-index): status -> count
        "rehearsals": {},            # rehearsals (--rehearse): status -> count
        "predictions_checked": 0,
        "predictions_prefix": 0,
        "mismatches_context": 0,
        "mismatches_draft": 0,
        "last_mismatch": None,
    }


def count_reply(counters: dict, status: str, read_tokens: int, ms: float) -> None:
    """Add one /v1/ahead/prefill answer to a counter set."""
    row = counters["replies"].setdefault(status, {"count": 0, "read_tokens": 0, "ms": 0.0})
    row["count"] += 1
    row["read_tokens"] += read_tokens
    row["ms"] = round(row["ms"] + ms, 3)


# ---------------------------------------------------------------------------
# Per-session state
# ---------------------------------------------------------------------------

class SessionState:
    """What the sidecar knows about one opencode session."""

    def __init__(self, sid: str):
        self.id = sid
        self.cwd: str | None = None            # working directory (system prompt, or the TUI's report)
        self.body: dict | None = None          # the last conversation request's body
        self.reply: dict | None = None         # the assistant message rebuilt from its answer
        self.finish: str | None = None         # its finish reason; None while running or when it failed
        self.auth: str | None = None           # the Authorization header it carried
        self.inflight = 0                      # conversation requests whose answer is still streaming
        self.ended_at = 0.0                    # time.monotonic() when the last answer ended
        self.base_count: int | None = None     # the highest TUI message count reported since the last answer
        self.predicted: tuple[dict, str] | None = None   # (body, draft) of the last draft sent
        self.last_sent: bytes | None = None    # the last body sent, to skip an identical one
        self.last_status: str | None = None    # its answer's status
        self.held: dict | None = None          # a draft waiting for the running turn to end
        self.rehearsed: str | None = None      # the draft text last rehearsed in the turn being typed
        self.counters = new_counters()


# ---------------------------------------------------------------------------
# The ahead logic: tracking, prediction and the draft worker
# ---------------------------------------------------------------------------

class AheadEngine:
    """Tracks conversations from the proxied traffic and reads drafts ahead on one worker thread."""

    def __init__(self, upstream: "Upstream", log: Log, timeout: float = 60.0, expert_index: bool = False,
                 rehearse: bool = False, rehearse_max_tokens: int = REHEARSE_MAX_TOKENS):
        self.upstream = upstream
        self.log = log
        self.timeout = timeout
        # A rehearsal teaches the server nothing without a project to file it under, so it turns the naming on.
        self.rehearse = bool(rehearse)
        self.names_projects = bool(expert_index) or self.rehearse
        self.rehearse_cap = max(1, int(rehearse_max_tokens))
        # The rehearsal on the wire, if any: {"state", "wake", "decoding", "cut"} (under the lock).
        self.rehearsal: dict | None = None
        self.cond = threading.Condition()
        self.sessions: "OrderedDict[str, SessionState]" = OrderedDict()
        self.by_dir: "OrderedDict[str, tuple[dict, str | None]]" = OrderedDict()   # dir -> (body, auth)
        self.pending: "OrderedDict[str, dict]" = OrderedDict()                    # session -> newest draft
        # Hashes of the trailing text parts seen dropped from a user message between two turns (reminders),
        # and of reminder-shaped parts seen kept (saved with the message, so never to be stripped).
        self.reminders_dropped: "OrderedDict[str, None]" = OrderedDict()
        self.reminders_kept: "OrderedDict[str, None]" = OrderedDict()
        self.totals = new_counters()
        self.internal_errors = 0
        self.last_internal_error: str | None = None
        self.closing = False
        self.worker = threading.Thread(target=self._work, name="ahead-worker", daemon=True)
        self.worker.start()

    # -- the wire dialect ------------------------------------------------------
    #
    # Everything that ties the logic to one API and one client's habits. A
    # sidecar for another client subclasses the engine and replaces these,
    # together with _build (the request predicted next) and _learn_reminders.

    ahead_path = AHEAD_PATH                 # where a draft is read ahead
    chat_path = CHAT_PATH                   # where a rehearsal goes, as the request it rehearses will

    def new_assembler(self):
        """A reader for one answer's event stream: feed(bytes), message(), and .finish, .error, .content,
        .reasoning and .calls as ReplyAssembler has them."""
        return ReplyAssembler()

    def parse(self, method: str, path: str, body: bytes) -> dict | None:
        """A proxied request's body when it is one a conversation is made of; None for any other request."""
        return parsed_chat(method, path, body)

    def session_id(self, headers) -> str | None:
        """The session a request belongs to, or None."""
        return session_of(headers)

    def kind_of(self, parsed: dict, headers) -> str | None:
        """None for a conversation request, "other" for one that rewrites the session's history, any other name for a
        side request that leaves the history alone."""
        return side_kind(parsed)

    def workdir(self, parsed: dict) -> str | None:
        """The working directory a request names, or None."""
        return workdir_of(parsed)

    def is_child(self, headers) -> bool:
        """True for a subagent's request."""
        return is_child_request(headers)

    def starts_turn(self, msgs: list) -> bool:
        """True for a request the user's own message opens; False for a tool round trip inside a turn."""
        return bool(msgs) and isinstance(msgs[-1], dict) and msgs[-1].get("role") == "user"

    def rehearsal_of(self, body: dict) -> dict:
        """The request `body` as a rehearsal: a fork with its token cap lowered."""
        return rehearsal_body(body, self.rehearse_cap)

    def compare(self, pred: dict, draft: str, real: dict) -> dict | None:
        """Where a real request departs from the body a draft predicted; None when it extends it."""
        return compare_prediction(pred, draft, real)

    # -- bookkeeping ---------------------------------------------------------

    def _session(self, sid: str) -> SessionState:
        """The state of a session, created on first sight; the least recently used beyond the cap is dropped."""
        state = self.sessions.get(sid)
        if state is None:
            state = self.sessions[sid] = SessionState(sid)
            while len(self.sessions) > MAX_SESSIONS:
                old, _ = self.sessions.popitem(last=False)
                self.pending.pop(old, None)
        else:
            self.sessions.move_to_end(sid)
        return state

    def _bump(self, state: SessionState | None, key: str, n: int = 1) -> None:
        """Add to a counter of the session (when there is one) and of the total."""
        if state is not None:
            state.counters[key] += n
        self.totals[key] += n

    def internal_error(self, where: str, exc: BaseException) -> None:
        """Record an exception inside the ahead logic; the proxied traffic never sees it."""
        with self.cond:
            self.internal_errors += 1
            self.last_internal_error = f"{where}: {type(exc).__name__}: {exc}"
        self.log.event("internal-error", where=where, error=f"{type(exc).__name__}: {exc}",
                       trace=traceback.format_exc(limit=4).replace("\n", " | "))

    # -- who may read now ------------------------------------------------------
    #
    # Basalt keeps one conversation per slot, and the user's config runs one
    # slot. A draft read while some conversation is between the requests of a
    # turn (a reply streaming, or tools running before the next request)
    # would take that slot and make the turn's next request read everything
    # again. So every draft waits until no tracked session is mid-turn.

    @staticmethod
    def _turn_open(state: SessionState, now: float) -> bool:
        """A session mid-turn: an answer streaming, or recent tool calls whose results are still to come."""
        if state.inflight > 0:
            return True
        return state.finish == "tool_calls" and now - state.ended_at < TOOL_TURN_WINDOW_S

    @staticmethod
    def _own_turn_unfinished(state: SessionState) -> bool:
        """A session whose own turn has not ended: its draft could only be built on a stale reply."""
        return state.inflight > 0 or state.finish == "tool_calls"

    def _gated(self, state: SessionState, now: float) -> bool:
        """True when a draft of `state` must wait (lock held)."""
        if self._own_turn_unfinished(state):
            return True
        return any(self._turn_open(s, now) for s in self.sessions.values())

    def _release_held(self, now: float) -> None:
        """Move held drafts to the queue once no session is mid-turn, oldest draft first (lock held)."""
        if any(self._turn_open(s, now) for s in self.sessions.values()):
            return
        ready = [s for s in self.sessions.values() if s.held is not None and not self._own_turn_unfinished(s)]
        for state in sorted(ready, key=lambda s: s.held["at"]):
            if state.id in self.pending:
                self._bump(state, "drafts_replaced")     # a newer draft already waits: the held one is older
            else:
                self.pending[state.id] = state.held
            state.held = None

    def _wake_in(self, now: float) -> float | None:
        """Seconds until a tool-call window ends while a draft is held; None when only an answer ending can help."""
        if not any(s.held is not None for s in self.sessions.values()):
            return None
        ends = [s.ended_at + TOOL_TURN_WINDOW_S - now for s in self.sessions.values()
                if s.inflight == 0 and s.finish == "tool_calls" and now - s.ended_at < TOOL_TURN_WINDOW_S]
        return max(0.01, min(ends)) if ends else None

    # -- the reminders opencode adds to the newest user message only -----------

    @staticmethod
    def _remember(store: "OrderedDict[str, None]", key: str) -> None:
        """Add a hash to a bounded set, least recently seen dropped first."""
        store[key] = None
        store.move_to_end(key)
        while len(store) > MAX_REMINDERS:
            store.popitem(last=False)

    def _is_reminder(self, part) -> bool:
        """A trailing text part the next request will not send: seen dropped before, or reminder-shaped and never seen kept."""
        if not is_text_part(part):
            return False
        key = short_hash(part["text"])
        if key in self.reminders_dropped:
            return True
        return looks_like_reminder(part) and key not in self.reminders_kept

    def _learn_reminders(self, old: list, new: list) -> None:
        """Compare the last user message of a session's previous request with the same message in its next turn.

        Trailing text parts that are gone were per-request reminders; reminder-shaped parts still there were
        saved with the message. Both are remembered (by hash) for later predictions (lock held).
        """
        j = last_user_index(old)
        if j is None or j >= len(new) - 1:
            return
        o, n = old[j], new[j]
        if not isinstance(n, dict) or n.get("role") != "user":
            return
        before, after = text_parts(o.get("content")), text_parts(n.get("content"))
        if before is None or after is None:
            return
        k = len(after)
        if k < len(before) and before[:k] == after:
            for part in before[k:]:
                if is_text_part(part):
                    key = short_hash(part["text"])
                    self.reminders_kept.pop(key, None)
                    self._remember(self.reminders_dropped, key)
        elif before == after:
            for part in reversed(before[1:]):
                if not looks_like_reminder(part):
                    break
                key = short_hash(part["text"])
                self.reminders_dropped.pop(key, None)
                self._remember(self.reminders_kept, key)

    def _history_as_resent(self, msgs: list) -> list:
        """A finished request's messages as the next request will send them again (lock held).

        opencode appends its plan and build-switch reminders to the newest user
        message of each request and never saves them, so on the next turn that
        message goes out without them. With one text part left, the provider
        sends it as a plain string, as it does any one-part user message.
        """
        j = last_user_index(msgs)
        if j is None:
            return msgs
        parts = msgs[j].get("content")
        if not isinstance(parts, list):
            return msgs
        keep = len(parts)
        while keep > 1 and self._is_reminder(parts[keep - 1]):
            keep -= 1
        if keep == len(parts):
            return msgs
        rest = parts[:keep]
        only = rest[0] if len(rest) == 1 else None
        content = only["text"] if is_text_part(only) and set(only) == {"type", "text"} else rest
        message = {k: (content if k == "content" else v) for k, v in msgs[j].items()}
        return msgs[:j] + [message] + msgs[j + 1:]

    # -- the proxied traffic -------------------------------------------------

    def project_of(self, headers, parsed: dict | None) -> str | None:
        """The project header's value for a conversation request about to be forwarded; None to add nothing.

        Only the conversation itself is named: a title or a compaction is
        another kind of work, and filing its routing under the project would
        blur what the project's replies route to.
        """
        if not self.names_projects or parsed is None or self.kind_of(parsed, headers) is not None:
            return None
        if headers is None or headers.get(PROJECT_HEADER):
            return None                               # the client names its own project
        # The request's own system prompt first; a session the TUI reported a directory for otherwise.
        cwd = self.workdir(parsed)
        if not cwd:
            sid = self.session_id(headers)
            with self.cond:
                state = self.sessions.get(sid) if sid is not None else None
                cwd = state.cwd if state is not None else None
        return project_value(cwd)

    def on_request(self, method: str, path: str, headers, body: bytes,
                   parsed: dict | None = None) -> "ReplyTap | None":
        """Look at a request already forwarded upstream; returns a tap for its answer when it is a conversation turn.

        `parsed` is the body when the caller has parsed it already (parsed_chat).
        """
        if parsed is None:
            parsed = self.parse(method, path, body)
        if parsed is None:
            return None
        # The engine has one slot: a rehearsal still running would make this request wait for it.
        with self.cond:
            self._cut_rehearsal("request")
        sid = self.session_id(headers)
        if sid is None:
            return None
        # Log lines are built under the lock and queued after it is released.
        events: list[tuple[str, dict]] = []
        tap = None
        with self.cond:
            state = self._session(sid)
            kind = self.kind_of(parsed, headers)
            if kind is not None:
                self._bump(state, "requests_side")
                if kind == "other":
                    self._reset_history(state, events)
            else:
                tap = self._track(state, sid, parsed, headers, events)
        for name, fields in events:
            self.log.event(name, **fields)
        return tap

    def _track(self, state: SessionState, sid: str, parsed: dict, headers, events: list) -> "ReplyTap":
        """Book a conversation request: the self-check, the drafts it makes stale, its tap (lock held)."""
        self._bump(state, "requests_main")
        # The self-check: did the last draft's body lead up to this request?
        if state.predicted is not None:
            events.append(self._check(state, parsed))
            state.predicted = None
        # A request that ends with a user message starts a new turn: the user has sent what
        # they were typing, so a draft still waiting or held is out of date.
        msgs = parsed["messages"]
        if self.starts_turn(msgs):
            if state.body is not None:
                self._learn_reminders(state.body["messages"], msgs)
            dropped = (self.pending.pop(sid, None) is not None) + (state.held is not None)
            state.held = None
            if dropped:
                self._bump(state, "drafts_dropped", dropped)
        else:
            # A tool round trip inside the turn: a waiting draft would be built on a stale reply.
            waiting = self.pending.pop(sid, None)
            if waiting is not None:
                if state.held is not None:
                    self._bump(state, "drafts_replaced")
                state.held = waiting
                self._bump(state, "drafts_held")
        state.inflight += 1
        state.finish = None
        state.last_sent = None
        state.rehearsed = None                    # the next message typed is rehearsed from its first draft
        cwd = self.workdir(parsed)
        if cwd:
            state.cwd = cwd
        return ReplyTap(self, state, parsed, headers.get("Authorization"), cwd, self.is_child(headers))

    def _reset_history(self, state: SessionState, events: list) -> None:
        """A side request that rewrites the session's history (a compaction): drop everything built on it (lock held).

        Until the session's next conversation request supplies a new base, its
        drafts count as having nothing to build on, so the old, pre-compaction
        conversation is never read back into the slot.
        """
        dropped = (self.pending.pop(state.id, None) is not None) + (state.held is not None)
        had_base = state.body is not None
        state.body = state.reply = state.finish = None
        state.held = None
        state.predicted = None
        state.last_sent = None
        state.rehearsed = None
        state.base_count = None
        if dropped:
            self._bump(state, "drafts_dropped", dropped)
        self._bump(state, "history_resets")
        events.append(("history-reset", {"session": state.id, "had_base": had_base, "drafts_dropped": dropped}))

    def on_reply(self, tap: "ReplyTap", ok: bool) -> None:
        """A tracked request's answer ended: remember it as the session's base for the next prediction."""
        with self.cond:
            state = tap.state
            state.inflight = max(0, state.inflight - 1)
            state.ended_at = time.monotonic()
            asm = tap.asm
            finish = asm.finish if ok and asm is not None and not asm.error else None
            state.body = tap.body
            state.reply = asm.message() if finish else None
            state.finish = finish
            state.auth = tap.auth
            state.base_count = None
            # The newest top-level request of a directory is the base for the next new session there.
            # A subagent's request has its own agent prompt and tools, so it is never that base.
            if tap.cwd and not tap.child:
                key = norm_dir(tap.cwd)
                self.by_dir[key] = (tap.body, tap.auth)
                self.by_dir.move_to_end(key)
                while len(self.by_dir) > MAX_DIRS:
                    self.by_dir.popitem(last=False)
            # The worker re-checks which held drafts may go now.
            self.cond.notify_all()
        self.log.event("reply", session=state.id, finish=str(finish), ok=ok)

    def _check(self, state: SessionState, real: dict) -> tuple[str, dict]:
        """Compare a real request with the last prediction and count the outcome (lock held).

        Returns the log line's event name and fields, for the caller to queue
        once the lock is released. The fields never include the excerpt.
        """
        pred, draft = state.predicted
        mismatch = self.compare(pred, draft, real)
        self._bump(state, "predictions_checked")
        if mismatch is None:
            self._bump(state, "predictions_prefix")
            return "prediction", {"session": state.id, "prefix": "yes"}
        mismatch["session"] = state.id
        mismatch["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self._bump(state, "mismatches_" + mismatch["kind"])
        state.counters["last_mismatch"] = mismatch
        self.totals["last_mismatch"] = mismatch
        fields = {"session": state.id, "prefix": "no"}
        fields.update({k: v for k, v in mismatch.items() if k not in ("session", "time", "excerpt")})
        return "prediction", fields

    # -- drafts --------------------------------------------------------------

    def submit(self, payload: dict, empty: bool = False) -> tuple[int, dict]:
        """Queue a draft (or a session-open read when `empty`); returns the HTTP status and answer at once."""
        sid = payload.get("session")
        if not isinstance(sid, str) or not sid.strip():
            return 400, {"error": "session must be a non-empty string"}
        text = "" if empty else payload.get("text")
        if not isinstance(text, str):
            return 400, {"error": "text must be a string"}
        cwd = payload.get("cwd")
        known = payload.get("messages")
        draft = {
            "text": text,
            "cwd": cwd if isinstance(cwd, str) else None,
            "paste": bool(payload.get("paste")),
            "messages": known if isinstance(known, int) and not isinstance(known, bool) else None,
            "open": bool(empty),                  # a session-open call: its project is announced before the read
            "at": time.monotonic(),
        }
        with self.cond:
            state = self._session(sid.strip())
            self._bump(state, "drafts_received")
            if draft["cwd"] and not state.cwd:
                state.cwd = draft["cwd"]
            # A rehearsal of this session's older draft that has not started to generate is of no use now.
            self._cut_rehearsal("draft", state)
            # The TUI's message count for the finished turn: a later draft reporting fewer messages
            # comes after an undo, and the history it would be built on is gone.
            count = draft["messages"]
            if count is not None and state.body is not None and not self._own_turn_unfinished(state):
                state.base_count = count if state.base_count is None else max(state.base_count, count)
            # Only the newest draft of a session matters: an older one waiting or held is replaced.
            replaced = (self.pending.pop(state.id, None) is not None) + (state.held is not None)
            state.held = None
            if replaced:
                self._bump(state, "drafts_replaced", replaced)
            # Some session is mid-turn: keep the draft until no turn is open.
            if self._gated(state, time.monotonic()):
                state.held = draft
                self._bump(state, "drafts_held")
                # The worker recomputes when a tool-call window ends, now that a draft waits on it.
                self.cond.notify_all()
                return 202, {"accepted": True, "held": True}
            self.pending[state.id] = draft
            self.cond.notify_all()
        return 202, {"accepted": True}

    def _build(self, state: SessionState, draft: dict) -> tuple[dict, str | None] | None:
        """The body opencode is predicted to send next, and the Authorization to send it with (lock held)."""
        user = {"role": "user", "content": draft["text"]}
        if state.body is not None:
            # A known conversation: only a turn that finished can be extended by the user.
            if state.finish != "stop" or state.reply is None:
                return None
            # Fewer messages than the TUI reported after that turn: an undo removed part of it.
            if draft["messages"] is not None and state.base_count is not None and draft["messages"] < state.base_count:
                return None
            msgs = self._history_as_resent(state.body["messages"]) + [state.reply, user]
            return {k: (msgs if k == "messages" else v) for k, v in state.body.items()}, state.auth
        # No request of this session seen yet. Only a caller that knows the session is empty
        # ("messages": 0) gets the directory's base: a session with history the sidecar never saw
        # (reopened from the list, or older than the sidecar) would have its conversation pushed
        # out of the slot by a draft that leaves the history out.
        if draft["messages"] != 0:
            return None
        base = self.by_dir.get(norm_dir(draft["cwd"] or state.cwd))
        if base is None:
            return None
        body, auth = base
        # Every leading system message: a plugin's system transform can leave two.
        system = []
        for message in body["messages"]:
            if not isinstance(message, dict) or message.get("role") != "system":
                break
            system.append(message)
        if not system:
            return None
        msgs = system + [user]
        return {k: (msgs if k == "messages" else v) for k, v in body.items()}, auth

    def _next(self) -> dict | None:
        """Wait for the oldest waiting draft that may go now and turn it into a job; None when closing.

        A job is {"state", "draft", "body", "raw", "auth", "project", "announce",
        "model"}: the body to read ahead (None when there is nothing to read
        and only the project is announced), the project header's value and the
        folder to announce (each None when it does not apply).
        """
        with self.cond:
            while True:
                if self.closing:
                    return None
                now = time.monotonic()
                self._release_held(now)
                if not self.pending:
                    # Woken by a new draft or an answer ending, or when a tool-call window runs out.
                    self.cond.wait(self._wake_in(now))
                    continue
                sid, draft = self.pending.popitem(last=False)
                state = self.sessions.get(sid)
                if state is None:
                    continue
                if self._gated(state, now):
                    # Held drafts are always newer than queued ones (submit clears both), so keep the held one.
                    if state.held is not None:
                        self._bump(state, "drafts_replaced")
                    else:
                        state.held = draft
                        self._bump(state, "drafts_held")
                    continue
                # The session's project (--expert-index); a session-open call also announces it.
                where = draft["cwd"] or state.cwd
                project = project_value(where) if self.names_projects else None
                announce = project if draft["open"] else None
                built = self._build(state, draft)
                if built is None:
                    self._bump(state, "drafts_no_base")
                    if announce is None:
                        continue
                    # Nothing to read, but the project can be announced: with the key and the model of the
                    # session's own last request, else of the directory's.
                    known = (state.body, state.auth) if state.body is not None else self.by_dir.get(norm_dir(where))
                    body, auth = known if known is not None else (None, None)
                    return {"state": state, "draft": draft, "body": None, "raw": None, "auth": auth,
                            "project": project, "announce": announce,
                            "model": body.get("model") if isinstance(body, dict) else None}
                body, auth = built
                raw = stringify(body)
                if raw == state.last_sent and state.last_status == "done":
                    self._bump(state, "drafts_unchanged")
                    continue
                state.last_sent = raw
                state.last_status = None
                state.predicted = (body, draft["text"])
                self._bump(state, "drafts_sent")
                return {"state": state, "draft": draft, "body": body, "raw": raw, "auth": auth,
                        "project": project, "announce": announce, "model": body.get("model")}

    def _work(self) -> None:
        """The draft worker: one read ahead at a time, newest draft per session first in, oldest session first out."""
        while True:
            try:
                job = self._next()
                if job is None:
                    return
                state, draft, raw = job["state"], job["draft"], job["raw"]
                # -- a session-open call: the project's experts are placed before anything is read --
                if job["announce"] is not None:
                    self._announce(state, job)
                if raw is None:
                    continue
                # -- the read ahead of the draft --
                status, answer = self._post(state.id, raw, job["auth"], self.ahead_path, job["project"])
                read = answer.get("read_tokens") if isinstance(answer.get("read_tokens"), int) else 0
                ms = answer.get("ms") if isinstance(answer.get("ms"), (int, float)) else 0.0
                with self.cond:
                    state.last_status = status
                    count_reply(state.counters, status, read, ms)
                    count_reply(self.totals, status, read, ms)
                self.log.event("draft", session=state.id, status=status, chars=len(draft["text"]),
                               paste=draft["paste"], body_bytes=len(raw), read_tokens=read, ms=ms,
                               reused_tokens=answer.get("reused_tokens", 0), prompt_tokens=answer.get("prompt_tokens", 0),
                               detail=answer.get("error", ""))
                # -- the rehearsal of the reply, on a draft the server has just read in full --
                if status == "done" and self._rehearsal_due(state, draft, job["project"]):
                    self._rehearse(state, draft, job)
            except Exception as exc:              # the worker outlives any one draft
                self.internal_error("worker", exc)

    # -- the expert index: announcing a project, rehearsing a reply ------------

    @staticmethod
    def _count(counters: dict, key: str, status: str) -> None:
        """Add one outcome to a status -> count table of a counter set."""
        counters[key][status] = counters[key].get(status, 0) + 1

    def _announce(self, state: SessionState, job: dict) -> None:
        """Tell the server a session opened in the job's project (POST /v1/project/open). Never raises."""
        payload = {"path": job["announce"]}
        if isinstance(job["model"], str) and job["model"]:
            payload["model"] = job["model"]           # the model whose index it is, as the session's requests name it
        status, answer = self._post(state.id, stringify(payload), job["auth"], PROJECT_OPEN_PATH, job["project"])
        with self.cond:
            self._count(state.counters, "announces", status)
            self._count(self.totals, "announces", status)
        self.log.event("announce", session=state.id, status=status, moved=answer.get("moved", 0),
                       ms=answer.get("ms", 0), detail=answer.get("error", ""))

    def _rehearsal_due(self, state: SessionState, draft: dict, project: str | None) -> bool:
        """Whether the draft just read is worth a rehearsal: long enough, and changed enough since the last one.

        The first rehearsal of a message needs only the length. A later one
        needs REHEARSE_MIN_NEW_CHARS of change counted from the first character
        that differs, so an edit far back counts in full and a few more letters
        at the end do not.
        """
        if not self.rehearse or project is None:
            return False
        text = draft["text"]
        if len(text.strip()) < REHEARSE_MIN_CHARS:
            return False
        with self.cond:
            last = state.rehearsed
        if last is None:
            return True
        if text == last:
            return False
        return max(len(text), len(last)) - first_diff(text, last) >= REHEARSE_MIN_NEW_CHARS

    def _cut_rehearsal(self, reason: str, state: SessionState | None = None) -> None:
        """Stop the rehearsal on the wire: its reader closes the socket, which stops it in the server (lock held).

        With `state` (a newer draft of that session) only that session's
        rehearsal is stopped, and only while it has not started to generate:
        one that has is about to finish, and what it routes to is still the
        best guess there is for the message being typed.
        """
        run = self.rehearsal
        if run is None or run["cut"] is not None:
            return
        if state is not None and (run["state"] is not state or run["decoding"]):
            return
        run["cut"] = reason
        # One byte on the wake pair ends the reader's wait at once. Shutting the upstream socket down
        # from this thread would not: a read already waiting on it stays asleep on Windows.
        try:
            run["wake"].send(b"\0")
        except OSError:
            pass                                      # the reader is already done with it

    def _rehearse(self, state: SessionState, draft: dict, job: dict) -> None:
        """Send the request for the draft ahead as a fork and read its reply to the end. Never raises.

        The reply is thrown away: what the server keeps of it (where it
        routed) is the point. Only its finish reason and the number of tool
        calls reach the log.
        """
        raw = stringify(self.rehearsal_of(job["body"]))
        # The wake pair: `woken` becomes readable when another thread stops the run.
        woken, wake = socket.socketpair()
        run = {"state": state, "wake": wake, "decoding": False, "cut": None}
        asm = self.new_assembler()
        status, detail = "error", ""
        started = time.monotonic()
        try:
            with self.cond:
                # Enter, a newer draft or another session's turn may have come while the draft was read.
                if self.closing or state.id in self.pending or self._gated(state, time.monotonic()):
                    return
                self.rehearsal = run
            try:
                status, detail = self._stream_rehearsal(raw, self._headers(state.id, job["auth"], job["project"]),
                                                        run, woken, asm)
            except (OSError, ValueError, IndexError) as exc:
                detail = f"{type(exc).__name__}: {exc}"
            finally:
                with self.cond:
                    self.rehearsal = None             # from here on no other thread touches the wake pair
        finally:
            woken.close()
            wake.close()
        ms = round((time.monotonic() - started) * 1000.0, 3)
        with self.cond:
            cut = run["cut"]
            if cut is not None and status != "done":
                status, detail = "cut", ""
            # A rehearsal that was stopped leaves its draft due again; an answered one is the last run.
            if cut is None:
                state.rehearsed = draft["text"]
            self._count(state.counters, "rehearsals", status)
            self._count(self.totals, "rehearsals", status)
        self.log.event("rehearsal", session=state.id, status=status, cut=cut or "", chars=len(draft["text"]),
                       body_bytes=len(raw), ms=ms, finish=str(asm.finish), tool_calls=len(asm.calls), detail=detail)

    def _stream_rehearsal(self, raw: bytes, headers: dict, run: dict, woken: socket.socket,
                          asm: ReplyAssembler) -> tuple[str, str]:
        """One rehearsal on the wire: send it, feed its event stream to `asm` until it ends or the run is stopped.

        Returns (status, detail): "done" for a reply that finished, "cut" for a
        run that was stopped, "http_NNN" with the start of the answer for a
        refusal, "error" otherwise. HTTP/1.0 over a plain socket, so that the
        wait for the next piece can be ended from another thread (select on
        the socket and on `woken`) and the answer ends where the server closes
        it. May raise OSError, ValueError or IndexError (a broken answer).
        """
        up = self.upstream
        lines = [f"POST {up.base_path}{self.chat_path} HTTP/1.0", f"Host: {up.netloc}", "Accept: text/event-stream",
                 f"Content-Length: {len(raw)}"] + [f"{name}: {value}" for name, value in headers.items()]
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        sock = socket.create_connection((up.host, up.port), timeout=up.connect_timeout)
        try:
            sock.settimeout(self.timeout)
            # The last look before anything is sent: a body that is sent reaches the server whole.
            with self.cond:
                if run["cut"] is not None:
                    return "cut", ""
            sock.sendall(head + raw)
            pending, code, refusal = b"", None, b""
            while True:
                readable, _, _ = select.select([sock, woken], [], [], self.timeout)
                if woken in readable:
                    return "cut", ""
                if not readable:
                    return "error", f"no data for {self.timeout:.0f} s"
                chunk = sock.recv(READ_CHUNK)
                if not chunk:
                    break                             # the server closed the stream: the answer is whole
                # -- status line and headers, once --
                if code is None:
                    pending += chunk
                    end = pending.find(b"\r\n\r\n")
                    if end < 0:
                        if len(pending) > READ_CHUNK:
                            return "error", "answer headers too long"
                        continue
                    code = int(pending.split(b"\r\n", 1)[0].split(b" ", 2)[1])
                    chunk, pending = pending[end + 4:], b""
                # -- a refusal: its first bytes say why --
                if code != 200:
                    refusal += chunk
                    if len(refusal) >= 300:
                        break
                    continue
                # -- the reply's event stream --
                asm.feed(chunk)
                # The first generated piece of any kind: from here on a newer draft lets it finish.
                if not run["decoding"] and (asm.calls or any(asm.content) or any(asm.reasoning)):
                    with self.cond:
                        run["decoding"] = True
            if code is None:
                return "error", "the server closed the connection without an answer"
            if code != 200:
                return f"http_{code}", refusal[:300].decode("utf-8", "replace")
            return ("done" if asm.finish and not asm.error else "error"), ""
        finally:
            # Shut both ways first: a stopped rehearsal must look like the client leaving.
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    @staticmethod
    def _headers(sid: str, auth: str | None, project: str | None) -> dict:
        """The headers of a request the sidecar sends on its own: the session, the API key, the project."""
        headers = {"Content-Type": "application/json", SESSION_HEADER_OUT: sid}
        if auth:
            headers["Authorization"] = auth
        if project:
            headers[PROJECT_HEADER] = project
        return headers

    def _post(self, sid: str, raw: bytes, auth: str | None, path: str = AHEAD_PATH,
              project: str | None = None) -> tuple[str, dict]:
        """POST one body to the upstream (a draft to /v1/ahead/prefill unless `path` says otherwise).

        Returns (status, answer). Never raises.
        """
        headers = self._headers(sid, auth, project)
        conn = self.upstream.connection(self.timeout)
        try:
            conn.request("POST", self.upstream.base_path + path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            if resp.status != 200:
                return f"http_{resp.status}", {"error": data[:300].decode("utf-8", "replace")}
            answer = json.loads(data.decode("utf-8"))
            if not isinstance(answer, dict):
                return "error", {"error": "answer is not an object"}
            return str(answer.get("status") or "unknown"), answer
        except (OSError, http.client.HTTPException, ValueError) as exc:
            return "error", {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            conn.close()

    # -- stats and shutdown --------------------------------------------------

    def stats(self) -> dict:
        """The counters, in total and per session, as plain JSON (a deep copy taken under the lock)."""
        with self.cond:
            sessions = {}
            for sid, state in self.sessions.items():
                row = json.loads(json.dumps(state.counters))
                row.update(cwd=state.cwd, last_finish=state.finish, running=state.inflight > 0,
                           holding_draft=state.held is not None)
                sessions[sid] = row
            return {
                "total": json.loads(json.dumps(self.totals)),
                "internal_errors": self.internal_errors,
                "last_internal_error": self.last_internal_error,
                "waiting_drafts": len(self.pending),
                "sessions": sessions,
            }

    def close(self) -> None:
        with self.cond:
            self.closing = True
            self._cut_rehearsal("closing")
            self.cond.notify_all()
        self.worker.join(timeout=5)


class ReplyTap:
    """Watches one tracked request's answer as it is forwarded."""

    def __init__(self, engine: AheadEngine, state: SessionState, body: dict, auth: str | None, cwd: str | None,
                 child: bool = False):
        self.engine, self.state, self.body, self.auth, self.cwd = engine, state, body, auth, cwd
        self.child = child                      # a subagent session's request (it names a parent session)
        self.asm: ReplyAssembler | None = None
        self.status = 0
        self.closed = False

    def start(self, status: int, headers) -> None:
        """The answer's status and headers: only an uncompressed 200 event stream is read."""
        self.status = status
        ctype = (headers.get("Content-Type") or "").lower()
        encoded = (headers.get("Content-Encoding") or "identity").lower() != "identity"
        if status == 200 and "text/event-stream" in ctype and not encoded:
            self.asm = self.engine.new_assembler()

    def feed(self, data: bytes) -> None:
        if self.asm is not None:
            self.asm.feed(data)

    def close(self, ok: bool) -> None:
        """The answer ended (ok) or broke off; reported to the engine exactly once."""
        if self.closed:
            return
        self.closed = True
        self.engine.on_reply(self, ok and self.status == 200)


# ---------------------------------------------------------------------------
# Upstream address
# ---------------------------------------------------------------------------

class Upstream:
    """The Basalt server everything is forwarded to: http://host:port[/prefix]."""

    def __init__(self, url: str, connect_timeout: float = 10.0):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "http" or not parts.hostname:
            raise ValueError(f"--upstream must be an http://host:port URL, got {url!r}")
        self.host = parts.hostname
        self.port = parts.port or 80
        self.netloc = parts.netloc
        self.base_path = parts.path.rstrip("/")
        self.connect_timeout = connect_timeout

    def connection(self, timeout: float | None) -> http.client.HTTPConnection:
        """A new connection; `timeout` covers connecting and every read (None: reads wait indefinitely)."""
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def open(self) -> http.client.HTTPConnection:
        """A connected socket for a proxied request: bounded connect, then reads that wait as long as the answer takes."""
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.connect_timeout)
        conn.connect()
        conn.sock.settimeout(None)
        return conn


# ---------------------------------------------------------------------------
# The HTTP front: local endpoints and the transparent proxy
# ---------------------------------------------------------------------------

class BadRequest(Exception):
    """A client request the sidecar cannot read (bad framing)."""


class Handler(http.server.BaseHTTPRequestHandler):
    """One client connection: /ahead/* is answered here, everything else is proxied."""

    protocol_version = "HTTP/1.1"
    server_version = "basalt-ahead-sidecar"

    # -- plumbing -----------------------------------------------------------

    def log_message(self, fmt, *args):
        pass

    def _dispatch(self) -> None:
        sidecar: Sidecar = self.server.sidecar
        path = urllib.parse.urlsplit(self.path).path
        try:
            if path.startswith("/ahead/"):
                self._local(sidecar, path)
            else:
                self._proxy(sidecar)
        except BadRequest as exc:
            self.close_connection = True
            self._json(400, {"error": str(exc)})
        except OSError:
            # The client connection broke (reset, aborted, closed): nothing more can be said to it.
            self.close_connection = True

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = _dispatch

    def _read_body(self, limit: int | None = None) -> bytes:
        """The request body, by Content-Length or chunked framing."""
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if te.split(",")[-1].strip() == "chunked":
            return self._read_chunked(limit)
        raw = self.headers.get("Content-Length")
        if raw is None:
            return b""
        try:
            n = int(raw)
        except ValueError:
            raise BadRequest("bad Content-Length") from None
        if n < 0 or (limit is not None and n > limit):
            raise BadRequest("Content-Length out of range")
        data = self.rfile.read(n)
        if len(data) != n:
            raise BadRequest("the request body ended early")
        return data

    def _read_chunked(self, limit: int | None) -> bytes:
        """Decode a chunked request body (trailers are read and dropped)."""
        out = bytearray()
        while True:
            line = self.rfile.readline(1024)
            try:
                size = int(line.split(b";")[0].strip(), 16)
            except ValueError:
                raise BadRequest("malformed chunked body") from None
            if size == 0:
                while self.rfile.readline(8192).strip():
                    pass
                return bytes(out)
            if limit is not None and len(out) + size > limit:
                raise BadRequest("body too large")
            chunk = self.rfile.read(size)
            if len(chunk) != size:
                raise BadRequest("the chunked body ended early")
            out += chunk
            self.rfile.readline(8)

    def _json(self, code: int, obj) -> None:
        """A small JSON answer with a Content-Length (the connection stays open)."""
        data = json.dumps(obj, ensure_ascii=True, indent=1).encode("ascii")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    # -- local endpoints ----------------------------------------------------

    def _local(self, sidecar: "Sidecar", path: str) -> None:
        """GET /ahead/stats, POST /ahead/draft, POST /ahead/open."""
        if path == "/ahead/stats" and self.command in ("GET", "HEAD"):
            self._json(200, sidecar.stats())
            return
        if path not in ("/ahead/draft", "/ahead/open") or self.command != "POST":
            self._read_body(MAX_LOCAL_BODY)
            self._json(404, {"error": f"no {self.command} {path} here"})
            return
        body = self._read_body(MAX_LOCAL_BODY)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._json(400, {"error": "the body must be a JSON object"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "the body must be a JSON object"})
            return
        code, answer = sidecar.submit(payload, empty=path == "/ahead/open")
        self._json(code, answer)

    # -- the proxy -----------------------------------------------------------

    def _proxy(self, sidecar: "Sidecar") -> None:
        """Forward this request upstream unchanged and stream the answer back as it arrives."""
        body = self._read_body()
        up = sidecar.upstream
        try:
            conn = up.open()
        except OSError as exc:
            sidecar.log.event("upstream-unreachable", error=f"{type(exc).__name__}: {exc}")
            self.close_connection = True
            self._json(502, {"error": {"message": f"upstream {up.netloc} unreachable: {exc}", "type": "bad_gateway"}})
            return

        done = threading.Event()
        tap = None
        # -- with --expert-index, a conversation request names its project (parsed here, once) --
        parsed, project = sidecar.guard("project_of", sidecar.project_of, self.command, self.path,
                                        self.headers, body) or (None, None)
        try:
            # -- request line and headers, in the client's order and spelling --
            try:
                conn.putrequest(self.command, up.base_path + self.path, skip_host=True, skip_accept_encoding=True)
                listed = {t.strip().lower() for t in (self.headers.get("Connection") or "").split(",") if t.strip()}
                has_length = False
                for name, value in self.headers.items():
                    low = name.lower()
                    if low == "host":
                        conn.putheader(name, up.netloc)
                    elif low == "content-length":
                        conn.putheader(name, str(len(body)))
                        has_length = True
                    elif low not in HOP_BY_HOP and low not in listed:
                        conn.putheader(name, value)
                if not has_length and (body or self.command in ("POST", "PUT", "PATCH")):
                    conn.putheader("Content-Length", str(len(body)))
                if project:
                    conn.putheader(PROJECT_HEADER, project)
                conn.endheaders(body if body else None)
            except (OSError, http.client.HTTPException) as exc:
                # The upstream broke off while the request was being sent (a restart, a reset): the
                # client still gets an answer. Errors writing to the client are _dispatch's to handle.
                sidecar.log.event("upstream-failed", stage="send", error=f"{type(exc).__name__}: {exc}")
                self.close_connection = True
                self._json(502, {"error": {"message": f"upstream failed: {exc}", "type": "bad_gateway"}})
                return

            # -- the ahead logic looks at the request now that it is on its way --
            tap = sidecar.guard("on_request", sidecar.on_request, self.command, self.path, self.headers, body,
                                parsed) or None

            # -- a client that hangs up ends the upstream request too --
            threading.Thread(target=self._watch_client, args=(conn, done), daemon=True).start()

            try:
                resp = conn.getresponse()
            except (OSError, http.client.HTTPException) as exc:
                self.close_connection = True
                if tap is not None:
                    sidecar.guard("tap.close", tap.close, False)
                    tap = None
                if not done.is_set():
                    self._json(502, {"error": {"message": f"upstream failed: {exc}", "type": "bad_gateway"}})
                return
            self._relay(sidecar, resp, tap)
            tap = None
        finally:
            done.set()
            if tap is not None:
                sidecar.guard("tap.close", tap.close, False)
            conn.close()

    def _relay(self, sidecar: "Sidecar", resp: http.client.HTTPResponse, tap: ReplyTap | None) -> None:
        """Send the upstream status, headers and body to the client, chunk by chunk."""
        if tap is not None and sidecar.guard("tap.start", tap.start, resp.status, resp.headers) is False:
            sidecar.guard("tap.close", tap.close, False)
            tap = None
        # The status line as the upstream sent it, without the Server and Date headers send_response adds.
        self.send_response_only(resp.status, resp.reason)
        listed = {t.strip().lower() for t in (resp.getheader("Connection") or "").split(",") if t.strip()}
        chunked = (resp.getheader("Transfer-Encoding") or "").lower().split(",")[-1].strip() == "chunked"
        for name, value in resp.getheaders():
            low = name.lower()
            if low in HOP_BY_HOP or low in listed or (low == "content-length" and chunked):
                continue
            self.send_header(name, value)
        # Framing toward the client: a known length keeps the connection; anything else (a stream
        # that ends when the upstream closes, or a chunked one) is sent until the end and then closed.
        bodiless = self.command == "HEAD" or resp.status in (204, 304) or 100 <= resp.status < 200
        known = resp.getheader("Content-Length") is not None and not chunked
        if not bodiless and not known:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()

        ok = True
        if not bodiless:
            while True:
                try:
                    data = resp.read1(READ_CHUNK)
                except (OSError, http.client.HTTPException):
                    ok = False                       # the upstream broke off: the client sees the connection end
                    self.close_connection = True
                    break
                if not data:
                    break
                try:
                    self.wfile.write(data)
                except OSError:
                    ok = False                       # the client left: the caller closes the upstream connection
                    self.close_connection = True
                    break
                if tap is not None and sidecar.guard("tap.feed", tap.feed, data) is False:
                    # A tap that failed still ends its request's bookkeeping, as a reply with nothing to predict from.
                    sidecar.guard("tap.close", tap.close, False)
                    tap = None
            if known and ok and resp.length not in (None, 0):
                ok = False
                self.close_connection = True
        if tap is not None:
            sidecar.guard("tap.close", tap.close, ok)

    def _watch_client(self, conn: http.client.HTTPConnection, done: threading.Event) -> None:
        """Until the answer is done, notice a client that closed its connection and close the upstream one."""
        sock = self.connection
        while not done.is_set():
            try:
                readable, _, _ = select.select([sock], [], [], 0.25)
            except (OSError, ValueError):
                return
            if done.is_set() or not readable:
                continue
            try:
                peek = sock.recv(1, socket.MSG_PEEK)
            except BlockingIOError:
                continue
            except OSError:
                peek = b""
            if peek:
                return                               # the client sent more (a next request): nothing to do
            try:
                if conn.sock is not None:
                    conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second server bind a port already in use; there a busy port must fail.
    allow_reuse_address = os.name != "nt"
    request_queue_size = 64


# ---------------------------------------------------------------------------
# The sidecar as a whole
# ---------------------------------------------------------------------------

class Sidecar:
    """The listening server, the upstream address and (unless off) the ahead engine."""

    def __init__(self, listen: tuple[str, int], upstream: str, ahead: bool = True, log: Log | None = None,
                 ahead_timeout: float = 60.0, expert_index: bool = False, rehearse: bool = False,
                 rehearse_max_tokens: int = REHEARSE_MAX_TOKENS, engine_cls=None):
        self.log = log or Log()
        self.upstream = Upstream(upstream)
        # Bind first: a busy port fails here, before the worker thread exists.
        self.httpd = Server(listen, Handler)
        self.httpd.sidecar = self
        # The engine class decides the client and the API: opencode's unless another sidecar names its own.
        self.engine = ((engine_cls or AheadEngine)(self.upstream, self.log, ahead_timeout, expert_index, rehearse,
                                                   rehearse_max_tokens)
                       if ahead else None)
        self.drafts_ignored = 0                      # drafts received with the ahead logic off
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        return self.httpd.server_address[:2]

    def guard(self, where: str, fn, *args):
        """Run a piece of the ahead logic; an exception is recorded and turns into False, never reaching the proxy."""
        try:
            return fn(*args)
        except Exception as exc:
            if self.engine is not None:
                self.engine.internal_error(where, exc)
            else:
                self.log.event("internal-error", where=where, error=f"{type(exc).__name__}: {exc}")
            return False

    def project_of(self, method, path, headers, body) -> tuple[dict | None, str | None]:
        """A request about to be forwarded: (its parsed chat body, the project header to add), each None when not.

        The body is parsed here only when projects are named (--expert-index);
        otherwise the ahead logic parses it once the request is on its way.
        """
        if self.engine is None or not self.engine.names_projects:
            return None, None
        parsed = self.engine.parse(method, path, body)
        return parsed, self.engine.project_of(headers, parsed)

    def on_request(self, method, path, headers, body, parsed=None):
        """The ahead logic's view of a proxied request (nothing with --no-ahead)."""
        if self.engine is None:
            return None
        return self.engine.on_request(method, path, headers, body, parsed)

    def submit(self, payload: dict, empty: bool) -> tuple[int, dict]:
        """A draft or session-open call from the TUI plugin."""
        if self.engine is None:
            with self.lock:
                self.drafts_ignored += 1
            return 202, {"accepted": False, "reason": "the sidecar runs with --no-ahead"}
        try:
            return self.engine.submit(payload, empty)
        except Exception as exc:
            self.engine.internal_error("submit", exc)
            return 500, {"error": "internal error"}

    def stats(self) -> dict:
        base = {"mode": "ahead" if self.engine is not None else "pass-through",
                "upstream": f"http://{self.upstream.netloc}{self.upstream.base_path}",
                "expert_index": self.engine is not None and self.engine.names_projects,
                "rehearse": self.engine is not None and self.engine.rehearse}
        with self.log.lock:
            base["log_lines_dropped"] = self.log.dropped
        if self.engine is None:
            with self.lock:
                base["drafts_ignored"] = self.drafts_ignored
            return base
        base.update(self.engine.stats())
        return base

    def start(self) -> "Sidecar":
        """Serve on a background thread (for tests and embedding)."""
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.2},
                                       name="sidecar-http", daemon=True)
        self.thread.start()
        return self

    def serve_forever(self) -> None:
        self.httpd.serve_forever(poll_interval=0.5)

    def close(self) -> None:
        if self.thread is not None:
            self.httpd.shutdown()
            self.thread.join(timeout=5)
        self.httpd.server_close()
        if self.engine is not None:
            self.engine.close()


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def parse_listen(text: str) -> tuple[str, int]:
    """HOST:PORT for --listen."""
    host, sep, port = text.rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise argparse.ArgumentTypeError(f"expected HOST:PORT, got {text!r}")
    return host.strip("[]"), int(port)


def main(argv: list[str] | None = None, engine_cls=None, client: str = "opencode", port: int = 8081) -> int:
    """The command line. Another client's sidecar calls this with its engine class, its name and its default port."""
    ap = argparse.ArgumentParser(description=f"Transparent proxy for {client} that reads unfinished drafts ahead "
                                             "into Basalt.")
    ap.add_argument("--listen", type=parse_listen, default=("127.0.0.1", port), metavar="HOST:PORT",
                    help=f"where {client} connects (default 127.0.0.1:{port})")
    ap.add_argument("--upstream", default="http://127.0.0.1:8080", metavar="URL",
                    help="the Basalt server (default http://127.0.0.1:8080)")
    ap.add_argument("--log", metavar="FILE", help="also append the log lines to FILE (UTF-8)")
    ap.add_argument("--no-ahead", action="store_true",
                    help="a pure pass-through: no session tracking, drafts accepted and ignored")
    ap.add_argument("--ahead-timeout", type=float, default=60.0, metavar="S",
                    help="how long one /v1/ahead/prefill call may take (default 60 s)")
    ap.add_argument("--expert-index", action="store_true",
                    help="name each session's working directory as its project (the x-basalt-project header) and "
                         "announce a session's open, for a Basalt server run with its expert index")
    ap.add_argument("--rehearse", action="store_true",
                    help="Prediction++: after a draft is read, send the request for it ahead as a fork so the "
                         "server learns where the reply will route (implies --expert-index)")
    ap.add_argument("--rehearse-max-tokens", type=int, default=REHEARSE_MAX_TOKENS, metavar="N",
                    help=f"most tokens a rehearsed reply may run to (default {REHEARSE_MAX_TOKENS})")
    ap.add_argument("--quiet", action="store_true", help="no log lines on stderr (the --log file still gets them)")
    args = ap.parse_args(argv)
    # -- options that cannot hold together are refused before anything is bound --
    if args.no_ahead and (args.expert_index or args.rehearse):
        ap.error("--expert-index and --rehearse need the ahead logic: drop --no-ahead")
    if args.rehearse_max_tokens < 1:
        ap.error("--rehearse-max-tokens must be 1 or more")

    log = Log(args.log, quiet=args.quiet)
    try:
        sidecar = Sidecar(args.listen, args.upstream, ahead=not args.no_ahead, log=log,
                          ahead_timeout=args.ahead_timeout, expert_index=args.expert_index, rehearse=args.rehearse,
                          rehearse_max_tokens=args.rehearse_max_tokens, engine_cls=engine_cls)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"ahead_sidecar: {exc}\n")
        return 2
    host, port = sidecar.address
    log.event("start", listen=f"{host}:{port}", upstream=args.upstream,
              mode="pass-through" if args.no_ahead else "ahead",
              expert_index=args.expert_index or args.rehearse, rehearse=args.rehearse)
    try:
        sidecar.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sidecar.close()
        log.event("stop")
        log.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
