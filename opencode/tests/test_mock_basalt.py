"""The sidecar in front of Basalt's own server with its scripted engine (--mock-engine, no GPU).

This checks what a scripted upstream cannot: that Basalt accepts the bodies the
sidecar builds on /v1/ahead/prefill (its own request checks and chat template),
answers "done" with tokens read, and that its real streams pass through intact.

The Basalt tree comes from BASALT_TREE and the model's tokenizer folder (the one
holding tokenizer.json) from BASALT_TOKENIZER; the tests that need one are
skipped when it is not set. The servers listen on 18206 and 18207.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
import urllib.request

import support
from support import sc

TREE = os.environ.get("BASALT_TREE", "")
LAB_TOKENIZER = os.environ.get("BASALT_TOKENIZER", "")
SCRIPT = "Hello there."


def start_mock(port: int, *extra: str) -> subprocess.Popen:
    """Start `python -m serve.server --mock-engine` on a port and wait until /health answers."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "serve.server", "--mock-engine", "--port", str(port),
                             "--script", SCRIPT, *extra],
                            cwd=TREE, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.monotonic() + 90
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise RuntimeError(f"the mock server exited with {proc.returncode}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                if json.loads(r.read()).get("loaded"):
                    return proc
        except OSError:
            pass
        time.sleep(0.25)
    stop_mock(proc)
    raise RuntimeError("the mock server did not come up in 90 s")


def stop_mock(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(10)


@unittest.skipUnless(TREE and os.path.isdir(os.path.join(TREE, "serve")), "no Basalt tree at BASALT_TREE")
class MockBasaltTest(unittest.TestCase):
    """Small opencode-shaped bodies against the mock with its byte tokenizer."""

    PORT = 18206

    @classmethod
    def setUpClass(cls):
        cls.proc = start_mock(cls.PORT)

    @classmethod
    def tearDownClass(cls):
        stop_mock(cls.proc)

    def setUp(self):
        self.side = support.start_sidecar(self.PORT, timeout=30)
        self.port = self.side.address[1]

    def tearDown(self):
        self.side.close()

    def chat(self, body: dict, port: int | None = None) -> bytes:
        status, headers, data = support.request(port or self.port, "POST", "/v1/chat/completions",
                                                sc.stringify(body), support.session_headers())
        self.assertEqual(status, 200, data[:300])
        self.assertIn("text/event-stream", dict(headers).get("Content-Type", ""))
        return data

    def test_turn_draft_and_next_turn(self):
        system = {"role": "system", "content": support.system_prompt()}
        first = support.chat_body([system, {"role": "user", "content": "What is this project?"}])
        answer = self.chat(first)
        asm = sc.ReplyAssembler()
        asm.feed(answer)
        self.assertEqual((asm.finish, asm.message()["content"]), ("stop", SCRIPT))

        # A draft is read by Basalt itself.
        status, _ = support.post_json(self.port, "/ahead/draft", {"session": support.SESSION, "cwd": support.WORKDIR,
                                                                 "text": "Now explain the debou", "paste": False})
        self.assertEqual(status, 202)
        st = support.wait_settled(self.side, timeout=30)
        done = st["total"]["replies"].get("done")
        self.assertIsNotNone(done, st["total"]["replies"])
        self.assertEqual(done["count"], 1)
        self.assertGreater(done["read_tokens"], 0)

        # The real request that sends the draft extends it.
        nxt = support.chat_body(first["messages"] + [asm.message(),
                                                     {"role": "user", "content": "Now explain the debouncer."}])
        self.chat(nxt)
        total = support.get_stats(self.port)["total"]
        self.assertEqual((total["predictions_checked"], total["predictions_prefix"]), (1, 1))
        self.assertEqual(support.get_stats(self.port)["internal_errors"], 0)

    def test_open_reads_the_system_prompt(self):
        system = {"role": "system", "content": support.system_prompt()}
        self.chat(support.chat_body([system, {"role": "user", "content": "hi"}]))
        status, _ = support.post_json(self.port, "/ahead/open",
                                      {"session": "ses_fresh", "cwd": support.WORKDIR, "messages": 0})
        self.assertEqual(status, 202)
        st = support.wait_settled(self.side, timeout=30)
        self.assertEqual(st["sessions"]["ses_fresh"]["replies"]["done"]["count"], 1)

    def test_stream_through_sidecar_matches_direct(self):
        body = support.chat_body([{"role": "system", "content": support.system_prompt()},
                                  {"role": "user", "content": "x"}])

        def events(data: bytes) -> list:
            out = []
            for line in data.split(b"\n"):
                if line.startswith(b"data: {"):
                    ev = json.loads(line[6:])
                    for key in ("id", "created", "usage", "timings"):
                        ev.pop(key, None)
                    out.append(ev)
            return out

        via = self.chat(body)
        direct = self.chat(body, port=self.PORT)
        self.assertEqual(events(via), events(direct))
        self.assertTrue(via.rstrip().endswith(b"data: [DONE]"))


@unittest.skipUnless(TREE and os.path.isdir(os.path.join(TREE, "serve")), "no Basalt tree at BASALT_TREE")
@unittest.skipUnless(LAB_TOKENIZER and os.path.isfile(os.path.join(LAB_TOKENIZER, "tokenizer.json")),
                     "no tokenizer folder at BASALT_TOKENIZER")
class MockBasaltCaptureTest(unittest.TestCase):
    """The captured opencode bodies against the mock with the model's real tokenizer and chat template."""

    PORT = 18207

    @classmethod
    def setUpClass(cls):
        cls.proc = start_mock(cls.PORT, "--tokenizer", LAB_TOKENIZER, "--fit-max-tokens")
        cls.captures = {r["name"]: r for r in support.load_captures()}

    @classmethod
    def tearDownClass(cls):
        stop_mock(cls.proc)

    def test_captured_bodies_are_read_ahead(self):
        side = support.start_sidecar(self.PORT, timeout=60)
        port = side.address[1]
        try:
            first, nxt = self.captures["phase-a/0007"], self.captures["phase-b/0001"]
            status, _, data = support.request(port, "POST", "/v1/chat/completions", first["raw"],
                                              support.replay_headers(first))
            self.assertEqual(status, 200, data[:300])
            # The next turn's draft, built on the mock's own reply, and a new session's open read.
            text = nxt["body"]["messages"][-1]["content"]
            support.post_json(port, "/ahead/draft", {"session": first["session"], "text": text[:20], "cwd": None})
            support.post_json(port, "/ahead/open", {"session": "ses_new_one", "cwd": sc.workdir_of(first["body"]),
                                                    "messages": 0})
            st = support.wait_settled(side, timeout=60)
            replies = st["total"]["replies"]
            self.assertEqual(replies.get("done", {}).get("count"), 2, replies)
            self.assertGreater(replies["done"]["read_tokens"], 10000)    # the system prompt and tools
            self.assertEqual(st["internal_errors"], 0)
        finally:
            side.close()


if __name__ == "__main__":
    unittest.main()
