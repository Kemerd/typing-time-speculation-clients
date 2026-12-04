"""The sidecar as a proxy: byte-exact streaming, headers, keep-alive, hang-ups, and fail-open."""

from __future__ import annotations

import http.client
import json
import socket
import time
import unittest
from unittest import mock

import support
from support import sc


class ProxyTest(unittest.TestCase):
    """Pass-through behaviour, with the ahead logic on (as the user runs it)."""

    def setUp(self):
        self.up = support.FakeUpstream()
        self.side = support.start_sidecar(self.up.port)
        self.port = self.side.address[1]

    def tearDown(self):
        self.side.close()
        self.up.close()

    # -- streaming ----------------------------------------------------------

    def test_stream_is_forwarded_byte_for_byte_without_buffering(self):
        # An answer split in the middle of a UTF-8 character and of a line, with CRLF line ends.
        answer = (support.sse_reply("Café ünïcode — ok.", reasoning="thinking é")
                  .replace(b"\n\n", b"\r\n\r\n"))
        body = json.dumps(support.chat_body([{"role": "system", "content": support.system_prompt()},
                                             {"role": "user", "content": "hi"}])).encode("utf-8")
        self.up.replies[body] = answer
        self.up.stream_gate = support.threading.Event()
        cut = answer.index("é".encode("utf-8")) + 1          # inside the two bytes of the e-acute
        self.up.stream_split = cut

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", "/v1/chat/completions", body=body, headers=dict(support.session_headers()))
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        # The first piece arrives while the upstream still holds the rest back: nothing is buffered.
        first = b""
        while len(first) < cut:
            piece = resp.read1(65536)
            self.assertTrue(piece, "the stream ended early")
            first += piece
        self.assertEqual(first, answer[:cut])
        self.up.stream_gate.set()
        rest = resp.read()
        conn.close()
        self.assertEqual(first + rest, answer)
        self.assertEqual(resp.getheader("Content-Type"), "text/event-stream")

    def test_request_is_forwarded_unchanged(self):
        body = json.dumps(support.chat_body([{"role": "user", "content": "x"}])).encode("utf-8")
        headers = support.session_headers() + [("X-Custom", "keep me"), ("x-dup", "1"), ("x-dup", "2")]
        status, _, data = support.request(self.port, "POST", "/v1/chat/completions?a=1", body, headers)
        self.assertEqual(status, 200)
        self.assertEqual(data, self.up.default_reply)
        rec = self.up.requests[-1]
        self.assertEqual(rec["method"], "POST")
        self.assertEqual(rec["path"], "/v1/chat/completions?a=1")
        self.assertEqual(rec["body"], body)
        # Same headers in the same order and spelling, minus the hop-by-hop Connection; Host names the upstream.
        sent = [("Host", f"127.0.0.1:{self.port}")] + headers + [("Content-Length", str(len(body)))]
        want = [(k, (f"127.0.0.1:{self.up.port}" if k == "Host" else v)) for k, v in sent if k != "Connection"]
        self.assertEqual(rec["headers"], want)

    def test_json_answer_keeps_the_connection_alive(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            for _ in range(3):
                conn.request("GET", "/v1/models")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read())["data"][0]["id"], "basalt")
            self.assertEqual(len(self.up.requests), 3)
        finally:
            conn.close()

    def test_client_hang_up_reaches_the_upstream(self):
        # A raw socket, so the test controls exactly when the client side closes.
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        sock.sendall(b"GET /slow HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertTrue(sock.recv(4096))
        t0 = time.monotonic()
        sock.close()
        self.assertTrue(self.up.client_gone.wait(5), "the upstream never saw the client leave")
        self.assertLess(time.monotonic() - t0, 3.0)

    def test_upstream_down_is_a_502(self):
        # Point the running sidecar at a port of the range that nothing listens on.
        self.side.upstream = sc.Upstream(f"http://127.0.0.1:{self._closed_port()}", connect_timeout=2)
        status, _, data = support.request(self.port, "GET", "/v1/models")
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(data)["error"]["type"], "bad_gateway")

    def test_upstream_breaking_off_while_sent_to_is_a_502(self):
        # The upstream resets the connection while the request is being written (a restart mid-send).
        real_open = sc.Upstream.open

        def open_then_reset(upstream):
            conn = real_open(upstream)

            def reset(*args, **kwargs):
                raise ConnectionResetError(10054, "connection reset by the upstream")

            conn.endheaders = reset
            return conn

        body = json.dumps(support.chat_body([{"role": "user", "content": "x"}])).encode("utf-8")
        with mock.patch.object(sc.Upstream, "open", open_then_reset):
            status, _, data = support.request(self.port, "POST", "/v1/chat/completions", body,
                                              support.session_headers())
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(data)["error"]["type"], "bad_gateway")
        # Nothing was tracked for the request that never left, and the proxy keeps working.
        self.assertEqual(support.get_stats(self.port)["total"]["requests_main"], 0)
        status, _, data = support.request(self.port, "POST", "/v1/chat/completions", body, support.session_headers())
        self.assertEqual((status, data), (200, self.up.default_reply))

    def _closed_port(self) -> int:
        for port in support.PORT_RANGE:
            s = socket.socket()
            try:
                if s.connect_ex(("127.0.0.1", port)) != 0:
                    return port
            finally:
                s.close()
        self.skipTest("every port of the range is in use")


class FailOpenTest(unittest.TestCase):
    """An exception anywhere in the ahead logic never reaches a proxied request."""

    def setUp(self):
        self.up = support.FakeUpstream()
        self.side = support.start_sidecar(self.up.port)
        self.port = self.side.address[1]
        self.body = json.dumps(support.chat_body([{"role": "system", "content": support.system_prompt()},
                                                  {"role": "user", "content": "hello"}])).encode("utf-8")

    def tearDown(self):
        self.side.close()
        self.up.close()

    def _send(self):
        status, _, data = support.request(self.port, "POST", "/v1/chat/completions", self.body,
                                          support.session_headers())
        self.assertEqual(status, 200)
        self.assertEqual(data, self.up.default_reply)

    def test_request_hook_raises(self):
        with mock.patch.object(sc.AheadEngine, "on_request", side_effect=RuntimeError("boom")):
            self._send()
        st = support.get_stats(self.port)
        self.assertEqual(st["internal_errors"], 1)
        self.assertIn("boom", st["last_internal_error"])

    def test_stream_parser_raises(self):
        with mock.patch.object(sc.ReplyAssembler, "feed", side_effect=ValueError("bad sse")):
            self._send()
        st = support.get_stats(self.port)
        self.assertEqual(st["internal_errors"], 1)
        # The broken tap still ends the request's bookkeeping (no reply to predict from).
        self.assertFalse(st["sessions"][support.SESSION]["running"])
        self.assertIsNone(st["sessions"][support.SESSION]["last_finish"])

    def test_reply_hook_raises(self):
        with mock.patch.object(sc.AheadEngine, "on_reply", side_effect=KeyError("gone")):
            self._send()
        self.assertEqual(support.get_stats(self.port)["internal_errors"], 1)

    def test_malformed_stream_is_harmless(self):
        garbage = b"data: {not json\n\ndata: [DONE]\n\n"
        self.up.replies[self.body] = garbage
        status, _, data = support.request(self.port, "POST", "/v1/chat/completions", self.body,
                                          support.session_headers())
        self.assertEqual((status, data), (200, garbage))
        self.assertEqual(support.get_stats(self.port)["internal_errors"], 1)

    def test_bad_draft_calls_answer_400(self):
        status, _, _ = support.request(self.port, "POST", "/ahead/draft", b"not json",
                                       [("Content-Type", "application/json")])
        self.assertEqual(status, 400)
        status, answer = support.post_json(self.port, "/ahead/draft", {"session": 5, "text": "x"})
        self.assertEqual(status, 400)
        # The proxy keeps working afterwards.
        self._send()


if __name__ == "__main__":
    unittest.main()
