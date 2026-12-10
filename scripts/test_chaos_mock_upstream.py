#!/usr/bin/env python3
"""Local stdlib unit tests for scripts/chaos-mock-upstream.py."""

from __future__ import annotations

import importlib.util
import json
import os
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

_MODULE_PATH = Path(__file__).resolve().parent / "chaos-mock-upstream.py"
_SPEC = importlib.util.spec_from_file_location("chaos_mock_upstream", _MODULE_PATH)
assert _SPEC and _SPEC.loader
chaos = importlib.util.module_from_spec(_SPEC)
import sys

sys.modules["chaos_mock_upstream"] = chaos
_SPEC.loader.exec_module(chaos)


class ChaosMockUpstreamTest(unittest.TestCase):
    def setUp(self) -> None:
        self._servers: list[tuple[object, threading.Thread]] = []

    def tearDown(self) -> None:
        for server, thread in self._servers:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def _start(self, config: chaos.ChaosConfig) -> str:
        server, _ = chaos.create_server(config)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}"

    def _post_chat(self, base_url: str, path: str = "/v1/chat/completions") -> tuple[int, dict, dict[str, str]]:
        body = json.dumps(
            {"model": "gpt-test", "messages": [{"role": "user", "content": "hello chaos"}]}
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}{path}",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8")), dict(err.headers)

    def test_200_openai_compat_both_paths_and_healthz(self) -> None:
        base_url = self._start(chaos.ChaosConfig(host="127.0.0.1", port=0))
        for path in ("/v1/chat/completions", "/chat/completions"):
            status, data, headers = self._post_chat(base_url, path)
            self.assertEqual(status, 200)
            self.assertEqual(data["object"], "chat.completion")
            self.assertEqual(data["model"], "gpt-test")
            self.assertIn("hello chaos", data["choices"][0]["message"]["content"])
            self.assertGreater(data["usage"]["total_tokens"], 0)
            self.assertEqual(headers.get("x-chaos-injected-status"), "200")

        with urllib.request.urlopen(f"{base_url}/healthz", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            health = json.loads(resp.read().decode("utf-8"))
        # /healthz does not increment chat request counter.
        self.assertEqual(health["requests_served"], 2)

    def test_forced_error_status_code(self) -> None:
        base_url = self._start(chaos.ChaosConfig(host="127.0.0.1", port=0, status_code=503))
        status, data, headers = self._post_chat(base_url)
        self.assertEqual(status, 503)
        self.assertEqual(data["error"]["code"], 503)
        self.assertEqual(data["error"]["type"], "chaos_injected_error")
        self.assertEqual(headers.get("x-chaos-request-index"), "1")

    def test_delay_injection(self) -> None:
        base_url = self._start(chaos.ChaosConfig(host="127.0.0.1", port=0, delay_seconds=0.15))
        started = time.monotonic()
        status, _, _ = self._post_chat(base_url)
        elapsed = time.monotonic() - started
        self.assertEqual(status, 200)
        self.assertGreaterEqual(elapsed, 0.12)

    def test_status_sequence_clamps_and_loops(self) -> None:
        seq = chaos.parse_status_sequence("500,429,200")
        base_url = self._start(
            chaos.ChaosConfig(host="127.0.0.1", port=0, status_sequence=seq, sequence_loop=False)
        )
        statuses = [self._post_chat(base_url)[0] for _ in range(5)]
        self.assertEqual(statuses, [500, 429, 200, 200, 200])

        loop_url = self._start(
            chaos.ChaosConfig(host="127.0.0.1", port=0, status_sequence=seq, sequence_loop=True)
        )
        loop_statuses = [self._post_chat(loop_url)[0] for _ in range(5)]
        self.assertEqual(loop_statuses, [500, 429, 200, 500, 429])

    def test_sequence_per_entry_delay(self) -> None:
        seq = chaos.parse_status_sequence("502:0.12,200:0")
        base_url = self._start(chaos.ChaosConfig(host="127.0.0.1", port=0, status_sequence=seq))
        t0 = time.monotonic()
        s1, _, _ = self._post_chat(base_url)
        d1 = time.monotonic() - t0
        t1 = time.monotonic()
        s2, _, _ = self._post_chat(base_url)
        d2 = time.monotonic() - t1
        self.assertEqual((s1, s2), (502, 200))
        self.assertGreaterEqual(d1, 0.10)
        self.assertLess(d2, 0.10)

    def test_env_and_cli_arg_parsing(self) -> None:
        env = {
            "CHAOS_MOCK_HOST": "127.0.0.1",
            "CHAOS_MOCK_PORT": "19090",
            "CHAOS_DELAY_SECONDS": "1.5",
            "CHAOS_STATUS_CODE": "429",
            "CHAOS_STATUS_SEQUENCE": "500,500,200",
            "CHAOS_SEQUENCE_LOOP": "true",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            cfg = chaos.parse_args([])
        self.assertEqual(cfg.host, "127.0.0.1")
        self.assertEqual(cfg.port, 19090)
        self.assertEqual(cfg.delay_seconds, 1.5)
        self.assertEqual(cfg.status_code, 429)
        self.assertEqual(cfg.status_sequence, [(500, None), (500, None), (200, None)])
        self.assertTrue(cfg.sequence_loop)


if __name__ == "__main__":
    unittest.main()
