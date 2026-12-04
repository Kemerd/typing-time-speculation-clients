"""The ahead logic against a scripted upstream: the draft worker, holding, bases, and pass-through mode."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from unittest import mock

import support
from support import sc


def user(text: str) -> dict:
    return {"role": "user", "content": text}


class AheadTest(unittest.TestCase):

    def setUp(self):
        self.up = support.FakeUpstream()
        self.side = support.start_sidecar(self.up.port)
        self.port = self.side.address[1]
        self.system = {"role": "system", "content": support.system_prompt()}

    def tearDown(self):
        self.side.close()
        self.up.close()

    # -- helpers -------------------------------------------------------------

    def turn(self, messages: list, session: str = support.SESSION, answer: bytes | None = None) -> dict:
        """Send one conversation request through the sidecar; returns its body."""
        body = support.chat_body(messages)
        raw = sc.stringify(body)
        if answer is not None:
            self.up.replies[raw] = answer
        status, _, data = support.request(self.port, "POST", "/v1/chat/completions", raw,
                                          support.session_headers(session))
        self.assertEqual(status, 200)
        self.assertEqual(data, answer if answer is not None else self.up.default_reply)
        return body

    def draft(self, text: str, session: str = support.SESSION, **extra) -> dict:
        status, answer = support.post_json(self.port, "/ahead/draft",
                                           {"session": session, "cwd": support.WORKDIR, "text": text,
                                            "paste": False, **extra})
        self.assertEqual(status, 202)
        return answer

    def prefill_bodies(self) -> list[dict]:
        return [json.loads(r["body"]) for r in self.up.prefills()]

    # -- the prediction rule ---------------------------------------------------

    def test_draft_extends_the_last_turn(self):
        answer = support.sse_reply("It reads files.", reasoning="Short answer.")
        first = self.turn([self.system, user("What is this?")], answer=answer)
        self.draft("And how do I")
        st = support.wait_settled(self.side)
        self.assertEqual(st["total"]["drafts_sent"], 1)
        (got,) = self.prefill_bodies()
        want = dict(first)
        want["messages"] = first["messages"] + [
            {"role": "assistant", "content": "It reads files.", "reasoning_content": "Short answer."},
            user("And how do I")]
        self.assertEqual(sc.stringify(got), sc.stringify(want))
        # Sent with the session header Basalt reads and the API key the turn used.
        headers = {k.lower(): v for k, v in self.up.prefills()[0]["headers"]}
        self.assertEqual(headers["x-session-id"], support.SESSION)
        self.assertEqual(headers["authorization"], "Bearer local-basalt")
        self.assertEqual(st["sessions"][support.SESSION]["replies"]["done"]["count"], 1)

        # The real request that follows is checked against the prediction.
        self.turn(want["messages"][:-1] + [user("And how do I run it?")])
        st = support.get_stats(self.port)
        self.assertEqual(st["total"]["predictions_checked"], 1)
        self.assertEqual(st["total"]["predictions_prefix"], 1)
        self.assertIsNone(st["total"]["last_mismatch"])

    def test_latest_draft_wins(self):
        self.turn([self.system, user("one")])
        self.up.prefill_gate = threading.Event()
        self.draft("a")                                        # taken at once, held inside the upstream
        self.assertTrue(self.up.wait_for(lambda: len(self.up.prefills()) == 1))
        self.draft("ab")                                       # waits ...
        self.draft("abc")                                      # ... and is replaced by this one
        self.up.prefill_gate.set()
        st = support.wait_settled(self.side)
        texts = [b["messages"][-1]["content"] for b in self.prefill_bodies()]
        self.assertEqual(texts, ["a", "abc"])
        self.assertEqual(st["total"]["drafts_replaced"], 1)
        self.assertEqual(st["total"]["drafts_sent"], 2)

    def test_unchanged_draft_is_not_sent_again(self):
        self.turn([self.system, user("one")])
        self.draft("same")
        support.wait_settled(self.side)
        self.draft("same")
        st = support.wait_settled(self.side)
        self.assertEqual(len(self.up.prefills()), 1)
        self.assertEqual(st["total"]["drafts_unchanged"], 1)

    def test_draft_during_a_reply_waits_for_it(self):
        self.turn([self.system, user("one")])
        answer = support.sse_reply("Second answer.")
        msgs = [self.system, user("one"), {"role": "assistant", "content": "Hello."}, user("two")]
        self.up.replies[sc.stringify(support.chat_body(msgs))] = answer
        self.up.stream_gate = threading.Event()
        self.up.stream_split = 10
        result = {}
        t = threading.Thread(target=lambda: result.update(r=support.request(
            self.port, "POST", "/v1/chat/completions", sc.stringify(support.chat_body(msgs)),
            support.session_headers())))
        t.start()
        self.assertTrue(self.up.first_piece_sent.wait(5))
        self.assertTrue(support.wait_until(lambda: self.side.stats()["sessions"][support.SESSION]["running"]))
        self.assertEqual(self.draft("thr")["held"], True)
        self.assertEqual(self.draft("three")["held"], True)     # replaces the held one
        self.assertEqual(self.up.prefills(), [])
        self.up.stream_gate.set()
        t.join(10)
        self.assertEqual(result["r"][2], answer)
        # The reply ended with "stop": the held draft goes out, built on that reply.
        self.assertTrue(self.up.wait_for(lambda: len(self.up.prefills()) == 1))
        (got,) = self.prefill_bodies()
        self.assertEqual(got["messages"][-2:], [{"role": "assistant", "content": "Second answer."}, user("three")])
        self.assertEqual(support.wait_settled(self.side)["total"]["drafts_replaced"], 1)

    def test_turn_ending_in_tool_calls_holds_drafts(self):
        calls = (support.sse_event({"role": "assistant", "content": ""}) +
                 support.sse_event({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                    "function": {"name": "read", "arguments": "{\"pa"}}]}) +
                 support.sse_event({"tool_calls": [{"index": 0, "function": {"arguments": "th\": \"a\"}"}}]}) +
                 support.sse_event({}, "tool_calls") + b"data: [DONE]\n\n")
        self.turn([self.system, user("read a")], answer=calls)
        self.assertTrue(self.draft("next")["held"])
        st = support.wait_settled(self.side)
        self.assertEqual(st["total"]["drafts_sent"], 0)
        # The tool result goes back, the turn ends with "stop", and the held draft follows it.
        reply = {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{\"path\": \"a\"}"}}]}
        self.turn([self.system, user("read a"), reply, {"role": "tool", "tool_call_id": "call_1", "content": "x"}])
        self.assertTrue(self.up.wait_for(lambda: len(self.up.prefills()) == 1))
        got = self.prefill_bodies()[0]["messages"]
        self.assertEqual(got[2], reply)
        self.assertEqual(got[-1], user("next"))

    # -- new sessions --------------------------------------------------------

    def test_new_session_uses_the_directory_base(self):
        first = self.turn([self.system, user("one")], session="ses_a")
        self.draft("brand new", session="ses_b", messages=0)
        support.wait_settled(self.side)
        (got,) = self.prefill_bodies()
        want = dict(first)
        want["messages"] = [self.system, user("brand new")]
        self.assertEqual(sc.stringify(got), sc.stringify(want))
        self.assertEqual({k.lower(): v for k, v in self.up.prefills()[0]["headers"]}["x-session-id"], "ses_b")

    def test_open_reads_the_system_prompt_ahead(self):
        self.turn([self.system, user("one")], session="ses_a")
        status, _ = support.post_json(self.port, "/ahead/open",
                                      {"session": "ses_c", "cwd": support.WORKDIR.lower() + "\\", "messages": 0})
        self.assertEqual(status, 202)
        support.wait_settled(self.side)
        (got,) = self.prefill_bodies()
        self.assertEqual(got["messages"], [self.system, user("")])

    def test_session_with_unseen_history_is_left_alone(self):
        self.turn([self.system, user("one")], session="ses_a")
        self.draft("text", session="ses_old", messages=6)       # reopened from the session list
        self.draft("text", session="ses_unknown")                # the caller cannot tell
        self.draft("text", session="ses_far", messages=0, cwd="D:\\elsewhere")
        st = support.wait_settled(self.side)
        self.assertEqual(self.up.prefills(), [])
        self.assertEqual(st["total"]["drafts_no_base"], 3)

    # -- side requests and the self-check --------------------------------------

    def test_title_request_is_not_the_conversation(self):
        first = self.turn([self.system, user("one")])
        title = support.chat_body([{"role": "system", "content": "You are a title generator. You output ONLY..."},
                                   user("Generate a title for this conversation:\n"), user("one")], tools=False)
        status, _, _ = support.request(self.port, "POST", "/v1/chat/completions", sc.stringify(title),
                                       support.session_headers())
        self.assertEqual(status, 200)
        self.draft("two")
        support.wait_settled(self.side)
        (got,) = self.prefill_bodies()
        self.assertEqual(got["messages"][:2], first["messages"])
        self.assertIn("tools", got)
        st = support.get_stats(self.port)["sessions"][support.SESSION]
        self.assertEqual((st["requests_main"], st["requests_side"]), (1, 1))

    def test_mismatch_detector_names_the_change(self):
        first = self.turn([self.system, user("one")])
        self.draft("two")
        support.wait_settled(self.side)
        doctored = dict(self.system, content=self.system["content"].replace("briefly", "at length"))
        self.turn([doctored, user("one"), {"role": "assistant", "content": "Hello."}, user("two please")])
        st = support.get_stats(self.port)
        self.assertEqual(st["total"]["mismatches_context"], 1)
        mm = st["total"]["last_mismatch"]
        self.assertEqual((mm["index"], mm["field"], mm["kind"]), (0, "content", "context"))
        self.assertEqual(mm["at"], self.system["content"].index("briefly"))
        self.assertEqual((mm["predicted_chars"], mm["real_chars"]),
                         (len(self.system["content"]), len(doctored["content"])))
        self.assertEqual(mm["predicted_hash"], sc.short_hash(self.system["content"]))
        # A system message is not the user's text: its excerpt is kept for /ahead/stats.
        self.assertIn("briefly", mm["excerpt"]["predicted"])
        self.assertIn("at length", mm["excerpt"]["real"])
        self.assertEqual(first["messages"][0], self.system)

    def test_edited_draft_is_a_draft_mismatch_without_its_text(self):
        self.turn([self.system, user("one")])
        self.draft("secret words")
        support.wait_settled(self.side)
        self.turn([self.system, user("one"), {"role": "assistant", "content": "Hello."}, user("other words")])
        mm = support.get_stats(self.port)["total"]["last_mismatch"]
        self.assertEqual((mm["kind"], mm["field"], mm["at"]), ("draft", "content", 0))
        self.assertNotIn("secret", json.dumps(mm))

    # -- other sessions mid-turn ---------------------------------------------

    def stream_held(self, messages: list, session: str, answer: bytes) -> threading.Thread:
        """Start a conversation request whose answer stops after its first bytes until the gate opens."""
        raw = sc.stringify(support.chat_body(messages))
        self.up.replies[raw] = answer
        self.up.stream_gate = threading.Event()
        self.up.stream_split = 10
        t = threading.Thread(target=lambda: support.request(self.port, "POST", "/v1/chat/completions", raw,
                                                            support.session_headers(session)))
        t.start()
        self.assertTrue(self.up.first_piece_sent.wait(5))
        self.assertTrue(support.wait_until(lambda: self.side.stats()["sessions"][session]["running"]))
        return t

    def test_draft_waits_while_another_session_streams(self):
        self.turn([self.system, user("b one")], session="ses_b")
        self.turn([self.system, user("a one")], session="ses_a")
        t = self.stream_held([self.system, user("a one"), {"role": "assistant", "content": "Hello."}, user("a two")],
                             "ses_a", support.sse_reply("A again."))
        # Another session's draft and a new session's open read both wait for ses_a's answer.
        self.assertTrue(self.draft("b two", session="ses_b")["held"])
        status, answer = support.post_json(self.port, "/ahead/open",
                                           {"session": "ses_c", "cwd": support.WORKDIR, "messages": 0})
        self.assertEqual((status, answer.get("held")), (202, True))
        self.assertFalse(self.up.wait_for(lambda: self.up.prefills(), timeout=0.5))
        self.up.stream_gate.set()
        t.join(10)
        self.assertTrue(self.up.wait_for(lambda: len(self.up.prefills()) == 2))
        sent = {{k.lower(): v for k, v in r["headers"]}["x-session-id"] for r in self.up.prefills()}
        self.assertEqual(sent, {"ses_b", "ses_c"})

    def tool_calls_reply(self) -> bytes:
        return (support.sse_event({"role": "assistant", "content": ""}) +
                support.sse_event({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                   "function": {"name": "read", "arguments": "{\"path\": \"a\"}"}}]}) +
                support.sse_event({}, "tool_calls") + b"data: [DONE]\n\n")

    def test_draft_waits_while_another_session_runs_tools(self):
        self.turn([self.system, user("b one")], session="ses_b")
        self.turn([self.system, user("read a")], session="ses_a", answer=self.tool_calls_reply())
        # ses_a's tools are running: its next request will come, so nothing may take the slot now.
        self.assertTrue(self.draft("b two", session="ses_b")["held"])
        self.assertFalse(self.up.wait_for(lambda: self.up.prefills(), timeout=0.5))
        reply = {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{\"path\": \"a\"}"}}]}
        self.turn([self.system, user("read a"), reply, {"role": "tool", "tool_call_id": "call_1", "content": "x"}],
                  session="ses_a")
        self.assertTrue(self.up.wait_for(lambda: len(self.up.prefills()) == 1))
        got = self.prefill_bodies()[0]["messages"]
        self.assertEqual(got[-1], user("b two"))

    def test_tool_call_window_runs_out(self):
        with mock.patch.object(sc, "TOOL_TURN_WINDOW_S", 0.4):
            self.turn([self.system, user("b one")], session="ses_b")
            self.turn([self.system, user("read a")], session="ses_a", answer=self.tool_calls_reply())
            self.assertTrue(self.draft("b two", session="ses_b")["held"])
            self.assertTrue(self.draft("a two", session="ses_a")["held"])
            # No tool result came back (a rejected call): past the window ses_b's draft goes; ses_a's
            # own draft still waits, since its turn has no final reply to build on.
            self.assertTrue(self.up.wait_for(lambda: len(self.up.prefills()) == 1, timeout=3))
            self.assertEqual(self.prefill_bodies()[0]["messages"][-1], user("b two"))
            st = self.side.stats()["sessions"]
            self.assertTrue(st["ses_a"]["holding_draft"])
            self.assertFalse(st["ses_b"]["holding_draft"])

    # -- history that changed outside the conversation requests ---------------

    def test_compaction_drops_the_base(self):
        first = self.turn([self.system, user("one")])
        # A compaction: no tools, one user message holding the summary prompt and the whole history.
        compaction = {"model": "basalt", "max_tokens": 256,
                      "messages": [{"role": "user", "content": [{"type": "text", "text": "Summarize the conversation."}]}],
                      "stream": True, "stream_options": {"include_usage": True}}
        status, _, _ = support.request(self.port, "POST", "/v1/chat/completions", sc.stringify(compaction),
                                       support.session_headers())
        self.assertEqual(status, 200)
        status, _ = support.post_json(self.port, "/ahead/open",
                                      {"session": support.SESSION, "cwd": support.WORKDIR, "messages": 3})
        self.assertEqual(status, 202)
        self.draft("two", messages=3)
        st = support.wait_settled(self.side)
        self.assertEqual(self.up.prefills(), [])
        self.assertEqual((st["total"]["history_resets"], st["total"]["drafts_no_base"]), (1, 2))
        # The next conversation request is the new base.
        summary = {"role": "assistant", "content": "Summary of one."}
        after = self.turn([self.system, summary, user("continue")])
        self.draft("three", messages=4)
        support.wait_settled(self.side)
        (got,) = self.prefill_bodies()
        self.assertEqual(got["messages"][:3], after["messages"])
        self.assertNotEqual(got["messages"][:2], first["messages"])

    def test_undone_turn_is_not_read_ahead(self):
        self.turn([self.system, user("one")])
        self.turn([self.system, user("one"), {"role": "assistant", "content": "Hello."}, user("two")])
        status, _ = support.post_json(self.port, "/ahead/open",
                                      {"session": support.SESSION, "cwd": support.WORKDIR, "messages": 4})
        self.assertEqual(status, 202)
        self.draft("three", messages=4)
        st = support.wait_settled(self.side)
        self.assertEqual(st["total"]["drafts_sent"], 2)
        # An undo back to the second user message: the TUI now counts 2 messages before the revert point.
        self.draft("two, again", messages=2)
        support.wait_settled(self.side)
        self.draft("everything again", messages=0)
        st = support.wait_settled(self.side)
        self.assertEqual(st["total"]["drafts_sent"], 2)
        self.assertEqual(st["total"]["drafts_no_base"], 2)
        # The request after the undo is the new base; its smaller count is the one that counts now.
        self.turn([self.system, user("one"), {"role": "assistant", "content": "Hello."}, user("two, again")])
        self.draft("next", messages=4)
        st = support.wait_settled(self.side)
        self.assertEqual(st["total"]["drafts_sent"], 3)

    # -- subagents and the directory base --------------------------------------

    def test_subagent_is_not_the_directory_base(self):
        extra = {"role": "system", "content": "A second system entry from a plugin."}
        parent = self.turn([self.system, extra, user("one")], session="ses_parent")
        # A task-tool child session: same directory, its own agent prompt.
        child_sys = {"role": "system", "content": "You are a subagent.\n<env>\n  Working directory: " +
                     support.WORKDIR + "\n</env>"}
        raw = sc.stringify(support.chat_body([child_sys, user("explore")]))
        headers = support.session_headers("ses_child") + [("x-parent-session-id", "ses_parent"),
                                                          ("x-opencode-parent-session-id", "ses_parent")]
        status, _, _ = support.request(self.port, "POST", "/v1/chat/completions", raw, headers)
        self.assertEqual(status, 200)
        self.draft("brand new", session="ses_new", messages=0)
        support.wait_settled(self.side)
        (got,) = self.prefill_bodies()
        self.assertEqual(got["messages"], [self.system, extra, user("brand new")])
        self.assertEqual({k: v for k, v in got.items() if k != "messages"},
                         {k: v for k, v in parent.items() if k != "messages"})

    # -- reminders opencode adds to the newest user message only ---------------

    def test_plan_reminder_is_left_out_of_the_resent_history(self):
        reminder = "<system-reminder>\n# Plan Mode - System Reminder\nRead only.\n</system-reminder>"
        parts = lambda text: {"role": "user", "content": [{"type": "text", "text": text},
                                                          {"type": "text", "text": reminder}]}
        self.turn([self.system, parts("Plan the flag.")])
        self.draft("Also the tests")
        support.wait_settled(self.side)
        (got,) = self.prefill_bodies()
        # The message goes out again as the plain string the next request carries.
        self.assertEqual(got["messages"][1], user("Plan the flag."))
        # The real next turn: its own message carries the reminder, everything before it matches.
        self.turn([self.system, user("Plan the flag."), {"role": "assistant", "content": "Hello."},
                   parts("Also the tests, please.")])
        total = support.get_stats(self.port)["total"]
        self.assertEqual((total["mismatches_context"], total["mismatches_draft"]), (0, 1))
        self.assertEqual(total["last_mismatch"]["real"], "parts array of 2")

    def test_dropped_parts_are_learned_from_traffic(self):
        note = "Per-request note in no known form."
        with_note = lambda text: {"role": "user", "content": [{"type": "text", "text": text},
                                                              {"type": "text", "text": note}]}
        self.turn([self.system, with_note("one")])
        self.draft("two")
        support.wait_settled(self.side)
        # Not reminder-shaped, so the first prediction keeps it, and the real request shows it dropped.
        msgs2 = [self.system, user("one"), {"role": "assistant", "content": "Hello."}, with_note("two")]
        self.turn(msgs2)
        mm = support.get_stats(self.port)["total"]["last_mismatch"]
        self.assertEqual((mm["index"], mm["kind"], mm["role"]), (1, "context", "user"))
        self.draft("three")
        support.wait_settled(self.side)
        got = self.prefill_bodies()[-1]["messages"]
        self.assertEqual(got[3], user("two"))

    def test_saved_reminder_shaped_part_is_kept_once_seen(self):
        saved = "<system-reminder>A plan file exists; this part is saved with the message.</system-reminder>"
        msg = {"role": "user", "content": [{"type": "text", "text": "one"}, {"type": "text", "text": saved}]}
        self.turn([self.system, msg])
        # The next turn shows the part still there: it is learned as saved.
        self.turn([self.system, msg, {"role": "assistant", "content": "Hello."}, user("two")])
        self.draft("three")
        support.wait_settled(self.side)
        self.turn([self.system, msg, {"role": "assistant", "content": "Hello."},
                   {"role": "user", "content": [{"type": "text", "text": "two"}, {"type": "text", "text": saved}]}])
        self.draft("four")
        support.wait_settled(self.side)
        got = self.prefill_bodies()[-1]["messages"]
        self.assertEqual(got[1], msg)
        self.assertEqual(got[3]["content"][1]["text"], saved)

    # -- what reaches the log ---------------------------------------------------

    def test_user_text_never_reaches_the_log(self):
        """An undo-shaped context mismatch inside user messages logs positions and hashes only."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sidecar.log")
            log = sc.Log(path, quiet=True)
            side = support.bind_in_range(lambda port: sc.Sidecar(("127.0.0.1", port), f"http://127.0.0.1:{self.up.port}",
                                                                 log=log, ahead_timeout=10))
            side.start()
            self.side, old = side, self.side
            self.port = side.address[1]
            old.close()
            try:
                self.turn([self.system, user("one")])
                self.turn([self.system, user("one"), {"role": "assistant", "content": "Hello."},
                           user("private earlier words")])
                self.draft("private draft words")
                support.wait_settled(self.side)
                # After an undo the user sends something else in place of the earlier message.
                self.turn([self.system, user("one"), {"role": "assistant", "content": "Hello."},
                           user("private replacement words")])
                mm = support.get_stats(self.port)["total"]["last_mismatch"]
                self.assertEqual((mm["index"], mm["kind"], mm["role"]), (3, "context", "user"))
                self.assertNotIn("excerpt", mm)
                self.assertNotIn("private", json.dumps(mm))
            finally:
                self.side.close()
                log.close()
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        self.assertIn("prefix=no", text)
        self.assertIn("predicted_hash=", text)
        self.assertNotIn("private", text)
        self.side = support.start_sidecar(self.up.port)      # for tearDown

    def test_blocked_console_never_stalls_a_request(self):
        """A console that stops taking output (a QuickEdit selection) leaves the proxy path untouched."""
        gate = threading.Event()

        class BlockedStderr:
            def write(self, text):
                gate.wait(30)
                return len(text)

            def flush(self):
                pass

        with mock.patch.object(sc, "LOG_QUEUE_MAX", 2), mock.patch.object(sc.sys, "stderr", BlockedStderr()):
            log = sc.Log(quiet=False)
            side = support.bind_in_range(lambda port: sc.Sidecar(("127.0.0.1", port), f"http://127.0.0.1:{self.up.port}",
                                                                 log=log, ahead_timeout=10))
            side.start()
            self.side.close()
            self.side, self.port = side, side.address[1]
            try:
                done = threading.Event()

                def conversation():
                    self.turn([self.system, user("one")])
                    self.draft("two")
                    support.wait_settled(self.side)
                    self.turn([self.system, user("one"), {"role": "assistant", "content": "Hello."}, user("two!")])
                    done.set()

                worker = threading.Thread(target=conversation, daemon=True)
                worker.start()
                # Reply, draft and prediction lines are all logged while the console is blocked.
                self.assertTrue(done.wait(10), "a request stalled behind the blocked console")
                st = support.get_stats(self.port)
                self.assertEqual(st["total"]["predictions_prefix"], 1)
                self.assertGreater(st["log_lines_dropped"], 0)
            finally:
                gate.set()
                self.side.close()
                log.close()


class PassThroughModeTest(unittest.TestCase):
    """--no-ahead: everything is forwarded and nothing is read ahead."""

    def test_no_ahead_sends_nothing_to_prefill(self):
        up = support.FakeUpstream()
        side = support.start_sidecar(up.port, ahead=False)
        port = side.address[1]
        try:
            system = {"role": "system", "content": support.system_prompt()}
            raw = sc.stringify(support.chat_body([system, user("one")]))
            status, _, data = support.request(port, "POST", "/v1/chat/completions", raw, support.session_headers())
            self.assertEqual((status, data), (200, up.default_reply))
            for path, payload in (("/ahead/draft", {"session": support.SESSION, "text": "two", "cwd": "x"}),
                                  ("/ahead/open", {"session": "ses_new", "cwd": support.WORKDIR})):
                status, answer = support.post_json(port, path, payload)
                self.assertEqual((status, answer["accepted"]), (202, False))
            st = support.get_stats(port)
            self.assertEqual(st["mode"], "pass-through")
            self.assertEqual(st["drafts_ignored"], 2)
            self.assertEqual(up.prefills(), [])
            self.assertEqual([r["path"] for r in up.requests], ["/v1/chat/completions"])
        finally:
            side.close()
            up.close()


if __name__ == "__main__":
    unittest.main()
