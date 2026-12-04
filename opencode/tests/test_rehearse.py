"""The expert index options against a scripted upstream: naming the project, announcing it, rehearsing a reply."""

from __future__ import annotations

import json
import threading
import unittest

import support
from support import sc

# A draft long enough to be rehearsed, and one too short for it.
LONG_DRAFT = "And how do I count the lines of a file"
SHORT_DRAFT = "And how"


def user(text: str) -> dict:
    return {"role": "user", "content": text}


def first_piece_end(answer: bytes) -> int:
    """Where a streamed answer's first event with generated text ends (the blank line after it included)."""
    return answer.index(b"\n\n", answer.index(b'"content": "H')) + 2


def header_values(rec: dict, name: str) -> list:
    """Every value a recorded request carries under a header name (case-insensitive)."""
    return [v for k, v in rec["headers"] if k.lower() == name]


class _Base(unittest.TestCase):
    """A scripted upstream and a sidecar started with OPTIONS; the helpers every test here uses."""

    OPTIONS: dict = {}

    def setUp(self):
        self.up = support.FakeUpstream()
        self.side = support.start_sidecar(self.up.port, **self.OPTIONS)
        self.port = self.side.address[1]
        self.system = {"role": "system", "content": support.system_prompt()}

    def tearDown(self):
        self.side.close()
        self.up.close()

    # -- helpers -------------------------------------------------------------

    def turn(self, messages: list, session: str = support.SESSION, headers=None, tools=True) -> dict:
        """Send one request through the sidecar and wait for its whole answer; returns its body."""
        body = support.chat_body(messages, tools=tools)
        status, _, _ = support.request(self.port, "POST", "/v1/chat/completions", sc.stringify(body),
                                       headers or support.session_headers(session))
        self.assertEqual(status, 200)
        return body

    def draft(self, text: str, session: str = support.SESSION) -> None:
        status, _ = support.post_json(self.port, "/ahead/draft",
                                      {"session": session, "cwd": support.WORKDIR, "text": text, "paste": False})
        self.assertEqual(status, 202)

    def rehearsals(self) -> dict:
        """The sidecar's count of rehearsals by outcome."""
        return self.side.stats()["total"]["rehearsals"]

    def wait_rehearsals(self, status: str, count: int) -> None:
        ok = support.wait_until(lambda: self.rehearsals().get(status, 0) >= count)
        self.assertTrue(ok, f"wanted {count} rehearsal(s) {status!r}, have {self.rehearsals()}")


class RehearseTest(_Base):
    """--rehearse: the request for the draft goes ahead as a fork once the draft is read."""

    OPTIONS = {"rehearse": True, "rehearse_max_tokens": 64}

    def test_read_draft_is_rehearsed_as_the_real_request_would_be_sent(self):
        self.turn([self.system, user("What is this?")])
        self.draft(LONG_DRAFT)
        self.wait_rehearsals("done", 1)
        (read,) = self.up.prefills()
        (fork,) = self.up.forks()
        # The rehearsal follows the read, and is the read's body but for the fork mark and the lower cap.
        self.assertGreater(self.up.requests.index(fork["request"]), self.up.requests.index(read))
        want = json.loads(read["body"])
        self.assertEqual(want["max_tokens"], 256)
        want["max_tokens"] = 64
        want["fork"] = True
        self.assertEqual(fork["json"], want)
        self.assertEqual(fork["json"]["messages"][-1], user(LONG_DRAFT))
        # Both carry the session, the key the turn used and the working directory as the project.
        for rec in (read, fork):
            self.assertEqual(header_values(rec, "x-session-id"), [support.SESSION])
            self.assertEqual(header_values(rec, "authorization"), ["Bearer local-basalt"])
            self.assertEqual(header_values(rec, "x-basalt-project"), [support.WORKDIR])
        self.assertEqual(self.rehearsals(), {"done": 1})

    def test_short_draft_is_read_but_not_rehearsed(self):
        self.turn([self.system, user("What is this?")])
        self.draft(SHORT_DRAFT)
        st = support.wait_settled(self.side)
        self.assertEqual(st["total"]["drafts_sent"], 1)
        self.assertEqual(self.up.forks(), [])
        self.assertEqual(st["total"]["rehearsals"], {})

    def test_draft_is_rehearsed_again_only_after_it_changed_enough(self):
        self.turn([self.system, user("What is this?")])
        self.draft(LONG_DRAFT)
        self.wait_rehearsals("done", 1)
        # A few more letters: read again, not rehearsed again.
        self.draft(LONG_DRAFT + " in")
        self.assertTrue(support.wait_until(lambda: len(self.up.prefills()) == 2))
        support.wait_settled(self.side)
        self.assertEqual(len(self.up.forks()), 1)
        # Enough new text: rehearsed again, with the newer draft.
        longer = LONG_DRAFT + " in a folder that has many of them"
        self.draft(longer)
        self.wait_rehearsals("done", 2)
        self.assertEqual(self.up.forks()[-1]["json"]["messages"][-1], user(longer))

    def test_next_message_is_rehearsed_from_its_first_draft(self):
        first = self.turn([self.system, user("What is this?")])
        self.draft(LONG_DRAFT)
        self.wait_rehearsals("done", 1)
        # The message is sent; the next one typed starts over, however little it differs from the last draft.
        self.turn(first["messages"] + [{"role": "assistant", "content": "Hello."}, user(LONG_DRAFT)])
        self.draft(LONG_DRAFT + " now")
        self.wait_rehearsals("done", 2)

    def test_real_request_stops_a_running_rehearsal(self):
        first = self.turn([self.system, user("What is this?")])
        # From here on every chat answer stops after its first piece, as a reply that is still being generated.
        self.up.stream_gate = threading.Event()
        self.up.stream_split = first_piece_end(self.up.default_reply)
        self.draft(LONG_DRAFT)
        self.assertTrue(support.wait_until(lambda: len(self.up.forks()) == 1))
        self.assertTrue(support.wait_until(
            lambda: self.side.engine.rehearsal is not None and self.side.engine.rehearsal["decoding"]))
        # Enter: the real request goes through the proxy while the rehearsal still generates.
        done = threading.Event()
        messages = first["messages"] + [{"role": "assistant", "content": "Hello."}, user(LONG_DRAFT)]
        sender = threading.Thread(target=lambda: (self.turn(messages), done.set()), daemon=True)
        sender.start()
        self.wait_rehearsals("cut", 1)
        self.assertFalse(done.is_set())            # the real answer is still streaming; the rehearsal is gone
        self.up.stream_gate.set()
        sender.join(10)
        self.assertTrue(done.is_set())
        self.assertEqual(self.rehearsals(), {"cut": 1})
        self.assertIsNone(self.side.engine.rehearsal)

    def test_newer_draft_stops_a_rehearsal_that_has_not_generated(self):
        self.turn([self.system, user("What is this?")])
        # The rehearsal's answer sends nothing until released: the server is still reading its prompt.
        self.up.stream_gate = threading.Event()
        self.up.stream_split = 0
        self.draft(LONG_DRAFT)
        self.assertTrue(support.wait_until(lambda: len(self.up.forks()) == 1))
        self.assertTrue(support.wait_until(lambda: self.side.engine.rehearsal is not None))
        longer = LONG_DRAFT + " in a folder that has many of them"
        self.draft(longer)
        self.wait_rehearsals("cut", 1)
        # The newer draft is read and rehearsed in its place.
        self.up.stream_gate.set()
        self.wait_rehearsals("done", 1)
        self.assertEqual([f["json"]["messages"][-1] for f in self.up.forks()], [user(LONG_DRAFT), user(longer)])
        self.assertEqual(self.rehearsals(), {"cut": 1, "done": 1})

    def test_newer_draft_lets_a_generating_rehearsal_finish(self):
        self.turn([self.system, user("What is this?")])
        self.up.stream_gate = threading.Event()
        self.up.stream_split = first_piece_end(self.up.default_reply)
        self.draft(LONG_DRAFT)
        self.assertTrue(support.wait_until(
            lambda: self.side.engine.rehearsal is not None and self.side.engine.rehearsal["decoding"]))
        longer = LONG_DRAFT + " in a folder that has many of them"
        self.draft(longer)
        # The newer draft waits behind it: nothing is stopped and nothing new is read yet.
        self.assertFalse(support.wait_until(lambda: self.rehearsals() != {}, timeout=0.3))
        self.assertEqual(len(self.up.prefills()), 1)
        self.up.stream_gate.set()
        self.wait_rehearsals("done", 2)
        self.assertEqual(self.rehearsals(), {"done": 2})

    def test_draft_held_by_a_running_turn_is_not_rehearsed_early(self):
        # A reply ending in tool calls leaves the turn open: the draft waits, and so does its rehearsal.
        calls = (support.sse_event({"role": "assistant", "content": ""})
                 + support.sse_event({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                      "function": {"name": "read", "arguments": "{}"}}]})
                 + support.sse_event({}, "tool_calls") + b"data: [DONE]\n\n")
        self.up.default_reply = calls
        self.turn([self.system, user("Read it.")])
        self.draft(LONG_DRAFT)
        self.assertFalse(support.wait_until(lambda: len(self.up.prefills()) > 0, timeout=0.3))
        self.assertEqual(self.up.forks(), [])


class ExpertIndexTest(_Base):
    """--expert-index without --rehearse: projects are named and announced, nothing is rehearsed."""

    OPTIONS = {"expert_index": True}

    def test_conversation_request_gains_the_project_header_and_nothing_else(self):
        sent = support.session_headers()
        self.turn([self.system, user("What is this?")], headers=sent)
        (got,) = self.up.chats()
        self.assertEqual(header_values(got, "x-basalt-project"), [support.WORKDIR])
        # Every header the client sent is still there, in its order; the project header is the only one added.
        kept = [(k, v) for k, v in got["headers"] if k.lower() not in ("host", "content-length", "x-basalt-project")]
        want = [(k, v) for k, v in sent if k.lower() != "connection"]
        self.assertEqual(kept, want)

    def test_title_request_is_not_named(self):
        title = {"role": "system", "content": sc.TITLE_PREFIX + " Name the chat."}
        self.turn([title, user("What is this?")], tools=False)
        (got,) = self.up.chats()
        self.assertEqual(header_values(got, "x-basalt-project"), [])

    def test_request_that_names_its_own_project_keeps_it(self):
        sent = support.session_headers() + [("x-basalt-project", "L:\\lab\\other")]
        self.turn([self.system, user("What is this?")], headers=sent)
        (got,) = self.up.chats()
        self.assertEqual(header_values(got, "x-basalt-project"), ["L:\\lab\\other"])

    def test_open_announces_the_project_before_its_read(self):
        self.turn([self.system, user("What is this?")])
        status, _ = support.post_json(self.port, "/ahead/open",
                                      {"session": "ses_new00000000000000000000001", "cwd": support.WORKDIR,
                                       "messages": 0})
        self.assertEqual(status, 202)
        self.assertTrue(support.wait_until(lambda: len(self.up.prefills()) == 1))
        (announce,) = self.up.opens()
        (read,) = self.up.prefills()
        self.assertEqual(json.loads(announce["body"]), {"path": support.WORKDIR, "model": "basalt"})
        self.assertEqual(header_values(announce, "authorization"), ["Bearer local-basalt"])
        self.assertLess(self.up.requests.index(announce), self.up.requests.index(read))
        self.assertEqual(header_values(read, "x-basalt-project"), [support.WORKDIR])
        support.wait_settled(self.side)
        self.assertEqual(self.side.stats()["total"]["announces"], {"placed": 1})

    def test_open_in_an_unseen_directory_still_announces(self):
        # No request of this directory was ever seen: there is nothing to read, but the project is known.
        status, _ = support.post_json(self.port, "/ahead/open",
                                      {"session": support.SESSION, "cwd": support.WORKDIR, "messages": 0})
        self.assertEqual(status, 202)
        self.assertTrue(support.wait_until(lambda: len(self.up.opens()) == 1))
        self.assertEqual(json.loads(self.up.opens()[0]["body"]), {"path": support.WORKDIR})
        self.assertEqual(self.up.prefills(), [])

    def test_long_draft_is_read_with_the_project_and_not_rehearsed(self):
        self.turn([self.system, user("What is this?")])
        self.draft(LONG_DRAFT)
        support.wait_settled(self.side)
        (read,) = self.up.prefills()
        self.assertEqual(header_values(read, "x-basalt-project"), [support.WORKDIR])
        self.assertEqual(self.up.forks(), [])
        self.assertEqual(self.up.opens(), [])        # a draft announces nothing: only a session's open does


class DefaultsTest(_Base):
    """Without either option the sidecar names no project, announces nothing and rehearses nothing."""

    def test_nothing_is_added_by_default(self):
        self.turn([self.system, user("What is this?")])
        support.post_json(self.port, "/ahead/open", {"session": support.SESSION, "cwd": support.WORKDIR})
        self.draft(LONG_DRAFT)
        support.wait_settled(self.side)
        self.assertEqual(self.up.forks(), [])
        self.assertEqual(self.up.opens(), [])
        for rec in self.up.chats() + self.up.prefills():
            self.assertEqual(header_values(rec, "x-basalt-project"), [])
        st = self.side.stats()
        self.assertFalse(st["expert_index"])
        self.assertFalse(st["rehearse"])


class HelpersTest(unittest.TestCase):
    """The pure functions behind the options."""

    def test_project_value_refuses_what_a_header_cannot_carry(self):
        self.assertEqual(sc.project_value("L:\\lab\\proj-x"), "L:\\lab\\proj-x")
        self.assertEqual(sc.project_value("  /home/u/caf\u00e9  "), "/home/u/caf\u00e9")      # Latin-1 is fine
        for bad in (None, 7, "", "   ", "L:\\lab\\\u043f\u0440\u043e\u0435\u043a\u0442", "/a\r\nx-evil: 1", "/a\x00b"):
            self.assertIsNone(sc.project_value(bad), repr(bad))

    def test_rehearsal_body_lowers_every_cap_and_marks_the_fork(self):
        body = {"model": "basalt", "max_tokens": 4096, "messages": [], "stream": True}
        got = sc.rehearsal_body(body, 256)
        self.assertEqual(got, {"model": "basalt", "max_tokens": 256, "messages": [], "stream": True, "fork": True})
        self.assertEqual(body["max_tokens"], 4096)                   # the request's own body is left alone
        # A lower cap of the request's own wins; "the rest of the context" and a missing cap become the limit.
        self.assertEqual(sc.rehearsal_body({"max_tokens": 100}, 256)["max_tokens"], 100)
        for rest in (0, -1, None, True, "many"):
            self.assertEqual(sc.rehearsal_body({"max_completion_tokens": rest}, 256)["max_completion_tokens"], 256)
        self.assertEqual(sc.rehearsal_body({"messages": []}, 256)["max_tokens"], 256)
        both = sc.rehearsal_body({"max_completion_tokens": 9000, "max_tokens": 50}, 256)
        self.assertEqual((both["max_completion_tokens"], both["max_tokens"]), (256, 50))


if __name__ == "__main__":
    unittest.main()
