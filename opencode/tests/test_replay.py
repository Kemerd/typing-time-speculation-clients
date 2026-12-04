"""Replay of real opencode 1.19.5 traffic (tests/captures) through the sidecar.

The captures hold four sessions in one project directory:

  session 1  four turns, each from a separate `opencode run` process, so the
             system prompt changes between turns (the skills block)
  session 2  nine requests from one long-lived opencode server: plain turns,
             tool round trips, a reply with no text, a file attachment
  session 3  one turn sent the way the TUI sends it (11 tools, not 10)
  session 4  (phase-f) two plan-agent turns, then two build turns, from one
             long-lived opencode server: each request's newest user message
             carries the plan or build-switch reminder, which the next turn
             leaves out

plus the title request opencode sends before each session's first turn.

Before each conversation request that a user's typing starts, the replay posts
that message's text as a draft, the way the TUI plugin would just before
enter, and checks the body the sidecar reads ahead against the bytes opencode
really sent next.
"""

from __future__ import annotations

import json
import unittest

import support
from support import sc

S1 = "ses_dcd2b8a4dffe1SBPWhXCjoCnDt"
S2 = "ses_dcd297c41ffeaXwymBJTAeAdFi"
S3 = "ses_dcd25bc6dffeLdoAiB76LCLFhW"
S4 = "ses_dccef9d60ffeOZtMxT7yTPMbFP"


def classify(sent: bytes, rec: dict) -> str:
    """How a body read ahead relates to the request that followed.

    "same"     byte-identical
    "draft"    everything before the user's message matches; the message itself was sent in another form
    "context"  something before the user's message differs
    """
    if sent == rec["raw"]:
        return "same"
    mismatch = sc.compare_prediction(json.loads(sent), support.typed_text(rec["body"]["messages"][-1]), rec["body"])
    return "same" if mismatch is None else mismatch["kind"]


class ReplayTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.captures = support.load_captures()
        if len(cls.captures) != 22:
            raise unittest.SkipTest(f"expected 22 captured requests, found {len(cls.captures)}")

    def setUp(self):
        self.up = support.FakeUpstream()
        for rec in self.captures:
            self.up.replies[rec["raw"]] = rec["answer"]
        self.side = support.start_sidecar(self.up.port)
        self.port = self.side.address[1]

    def tearDown(self):
        self.side.close()
        self.up.close()

    def send(self, rec: dict, raw: bytes | None = None) -> None:
        """Forward one captured request; the upstream must get its exact bytes and the client the exact answer."""
        body = rec["raw"] if raw is None else raw
        seen = len(self.up.requests)
        status, _, data = support.request(self.port, "POST", "/v1/chat/completions", body,
                                          support.replay_headers(rec))
        self.assertEqual(status, 200, rec["name"])
        self.assertEqual(self.up.requests[seen]["body"], body, rec["name"])
        if raw is None:
            self.assertEqual(data, rec["answer"], rec["name"])

    def draft_for(self, rec: dict, new_session: bool) -> None:
        """Post the typed text of a request's last message as a draft for its session."""
        payload = {"session": rec["session"], "text": support.typed_text(rec["body"]["messages"][-1]),
                   "cwd": sc.workdir_of(rec["body"]), "paste": False}
        if new_session:
            payload["messages"] = 0
        status, _ = support.post_json(self.port, "/ahead/draft", payload)
        self.assertEqual(status, 202)
        support.wait_settled(self.side)

    def test_replay(self):
        last = {}                       # session -> its last conversation request
        outcome = {}                    # capture name -> "same" | "draft" | "context" | "none"
        for rec in self.captures:
            body = rec["body"]
            main = "tools" in body
            ends_with_user = body["messages"][-1].get("role") == "user"
            prev = last.get(rec["session"])
            if main and ends_with_user and (prev is None or support.finish_of(prev["answer"]) == "stop"):
                before = len(self.up.prefills())
                self.draft_for(rec, new_session=prev is None)
                got = self.up.prefills()[before:]
                outcome[rec["name"]] = "none" if not got else classify(got[-1]["body"], rec)
            self.send(rec)
            if main:
                last[rec["session"]] = rec

        self.assertEqual(outcome, {
            "phase-a/0002": "none",      # the very first request: no earlier request to build on
            "phase-a/0003": "context",   # a new opencode process: the system prompt changed
            "phase-a/0004": "context",
            "phase-a/0005": "context",
            "phase-a/0007": "same",      # a new session, from the same process's latest request
            "phase-b/0001": "same",
            "phase-c/0003": "same",
            "phase-d/0001": "same",
            "phase-d/0003": "same",
            "phase-d/0004": "draft",     # the message was sent as a parts array (an attached file)
            "phase-d/0006": "context",   # the TUI path's 11 tools against the run path's 10
            "phase-f/0002": "context",   # a new session in another opencode process
            "phase-f/0003": "draft",     # plan: the history matches; the message carries the plan reminder
            "phase-f/0004": "context",   # plan to build: the agent's tools changed
            "phase-f/0005": "draft",     # build: the history matches; the message carries the switch reminder
        })

        st = support.get_stats(self.port)
        total = st["total"]
        self.assertEqual(st["internal_errors"], 0, st["last_internal_error"])
        self.assertEqual((total["requests_main"], total["requests_side"]), (18, 4))
        self.assertEqual((total["predictions_checked"], total["predictions_prefix"]), (14, 5))
        self.assertEqual((total["mismatches_context"], total["mismatches_draft"]), (6, 3))
        self.assertEqual(total["history_resets"], 0)

        s1, s2, s3 = (st["sessions"][s] for s in (S1, S2, S3))
        # Session 1: every check fails in the system message, at the skills block.
        self.assertEqual((s1["predictions_checked"], s1["mismatches_context"], s1["drafts_no_base"]), (3, 3, 1))
        mm = s1["last_mismatch"]
        self.assertEqual((mm["index"], mm["field"], mm["kind"]), (0, "content", "context"))
        self.assertIn("location", mm["excerpt"]["predicted"] + mm["excerpt"]["real"])
        # Session 2: five true prefixes, and the attachment turn flagged as the draft's own form.
        self.assertEqual((s2["predictions_checked"], s2["predictions_prefix"], s2["mismatches_draft"]), (6, 5, 1))
        self.assertEqual(s2["last_mismatch"]["field"], "content")
        self.assertTrue(s2["last_mismatch"]["real"].startswith("parts array"))
        # Session 3: the new-session base differs in the tools.
        mm = s3["last_mismatch"]
        self.assertEqual((mm["index"], mm["field"], mm["kind"]), (-1, "tools", "context"))
        # Session 4: two context mismatches (its first turn in a new process, the switch to build's tools); the
        # plan and build turns differ only in their own message, a parts array holding the reminder.
        s4 = st["sessions"][S4]
        self.assertEqual((s4["predictions_checked"], s4["mismatches_context"], s4["mismatches_draft"]), (4, 2, 2))
        self.assertEqual((s4["last_mismatch"]["index"], s4["last_mismatch"]["real"]), (7, "parts array of 2"))

    def test_plan_then_build_session(self):
        """The plan session alone: every read-ahead body is the real body up to the user's message."""
        recs = [r for r in self.captures if r["name"].startswith("phase-f/")]
        by_name = {r["name"]: r for r in recs}
        for rec in recs:
            name = rec["name"]
            if name in ("phase-f/0003", "phase-f/0004", "phase-f/0005"):
                self.draft_for(rec, new_session=False)
                sent = json.loads(self.up.prefills()[-1]["body"])
                real = rec["body"]
                # The previous turn's message goes out again as the plain string the real request carries.
                self.assertEqual(sent["messages"][-3], real["messages"][-3], name)
                if name != "phase-f/0004":
                    # Same agent: the body read ahead is the real one but for the form of the user's message.
                    want = dict(real, messages=real["messages"][:-1] + [
                        {"role": "user", "content": support.typed_text(real["messages"][-1])}])
                    self.assertEqual(sc.stringify(sent), sc.stringify(want), name)
            self.send(rec)
        self.assertEqual(len(self.up.prefills()), 3)
        # The plan reminder was recognised on sight; the dropped parts are now learned as well.
        self.assertIn(sc.short_hash(by_name["phase-f/0002"]["body"]["messages"][1]["content"][1]["text"]),
                      self.side.engine.reminders_dropped)

    def test_partial_drafts_extend_to_the_real_request(self):
        """Typing growth: each partial draft's body, with the rest of the text appended, is the real body."""
        by_name = {r["name"]: r for r in self.captures}
        base, nxt = by_name["phase-c/0002"], by_name["phase-c/0003"]
        self.send(base)
        text = nxt["body"]["messages"][-1]["content"]
        for cut in range(1, len(text) + 1):
            status, _ = support.post_json(self.port, "/ahead/draft",
                                          {"session": S2, "text": text[:cut], "cwd": None, "paste": False})
            self.assertEqual(status, 202)
            support.wait_settled(self.side)
            got = json.loads(self.up.prefills()[-1]["body"])
            got["messages"][-1]["content"] += text[cut:]
            self.assertEqual(sc.stringify(got), nxt["raw"])
        self.send(nxt)
        total = support.get_stats(self.port)["total"]
        self.assertEqual((total["predictions_checked"], total["predictions_prefix"]), (1, 1))

    def test_doctored_request_trips_the_detector(self):
        by_name = {r["name"]: r for r in self.captures}
        base, nxt = by_name["phase-a/0007"], by_name["phase-b/0001"]
        self.send(base)
        self.draft_for(nxt, new_session=False)
        self.assertEqual(self.up.prefills()[-1]["body"], nxt["raw"])
        # One character of the tools' descriptions changed, as a plugin or config edit would.
        doctored = json.loads(nxt["raw"])
        desc = doctored["tools"][3]["function"]["description"]
        doctored["tools"][3]["function"]["description"] = desc[:40] + "#" + desc[41:]
        self.send(nxt, raw=sc.stringify(doctored))
        mm = support.get_stats(self.port)["total"]["last_mismatch"]
        self.assertEqual((mm["index"], mm["field"], mm["kind"]), (-1, "tools", "context"))
        self.assertIn("#", mm["excerpt"]["real"])


class ReplayPassThroughTest(unittest.TestCase):
    """--no-ahead with the same traffic: byte-identical answers and no read ahead at all."""

    def test_replay_without_ahead(self):
        captures = support.load_captures()
        up = support.FakeUpstream()
        for rec in captures:
            up.replies[rec["raw"]] = rec["answer"]
        side = support.start_sidecar(up.port, ahead=False)
        port = side.address[1]
        try:
            for rec in captures:
                support.post_json(port, "/ahead/draft", {"session": rec["session"], "cwd": "",
                                                         "text": support.typed_text(rec["body"]["messages"][-1])})
                status, _, data = support.request(port, "POST", "/v1/chat/completions", rec["raw"],
                                                  support.replay_headers(rec))
                self.assertEqual((status, data), (200, rec["answer"]), rec["name"])
            self.assertEqual(up.prefills(), [])
            self.assertEqual(len(up.requests), len(captures))
            self.assertEqual([r["body"] for r in up.requests], [r["raw"] for r in captures])
        finally:
            side.close()
            up.close()


if __name__ == "__main__":
    unittest.main()
