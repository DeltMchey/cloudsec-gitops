"""Unit tests for the zero-dependency SOAR quarantine webhook."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app  # noqa: E402


class SoarWebhookHTTPTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.WebhookHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def _request(self, method: str, path: str, body: bytes | None = None) -> tuple[int, dict]:
        url = f"http://127.0.0.1:{self.port}{path}"
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_healthz_returns_200(self) -> None:
        status, payload = self._request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"status": "ok"})

    def test_unknown_route_returns_404(self) -> None:
        status, _ = self._request("GET", "/unknown")
        self.assertEqual(status, 404)
        status, _ = self._request("POST", "/unknown", b"{}")
        self.assertEqual(status, 404)

    def test_valid_alert_quarantines_pod_idempotently(self) -> None:
        alert = {
            "rule": "SecGuard Unexpected Interactive Shell in Container",
            "priority": "Critical",
            "output_fields": {
                "k8s.ns.name": "llm-secguard",
                "k8s.pod.name": "llm-secguard-6f8b9c-abcde",
                "container.id": "1234567890ab",
                "proc.cmdline": "sh -i",
            },
        }
        raw = json.dumps(alert).encode("utf-8")
        with mock.patch.object(app, "patch_pod_quarantine", return_value="http_200") as mocked:
            for _ in range(2):
                status, payload = self._request("POST", "/alert", raw)
                self.assertEqual(status, 200)
                self.assertEqual(payload["status"], "quarantined")
                self.assertEqual(payload["namespace"], "llm-secguard")
                self.assertEqual(payload["pod"], "llm-secguard-6f8b9c-abcde")
            self.assertEqual(mocked.call_count, 2)
            mocked.assert_called_with("llm-secguard", "llm-secguard-6f8b9c-abcde")

    def test_non_allowlisted_namespace_is_ignored(self) -> None:
        alert = {
            "priority": "Critical",
            "output_fields": {
                "k8s.ns.name": "kube-system",
                "k8s.pod.name": "coredns-1234",
            },
        }
        with mock.patch.object(app, "patch_pod_quarantine") as mocked:
            status, payload = self._request("POST", "/alert", json.dumps(alert).encode("utf-8"))
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"status": "ignored", "reason": "namespace_not_allowed"})
        mocked.assert_not_called()

    def test_low_priority_alert_is_ignored(self) -> None:
        alert = {
            "priority": "Notice",
            "output_fields": {
                "k8s.ns.name": "llm-secguard",
                "k8s.pod.name": "llm-secguard-6f8b9c-abcde",
            },
        }
        with mock.patch.object(app, "patch_pod_quarantine") as mocked:
            status, payload = self._request("POST", "/alert", json.dumps(alert).encode("utf-8"))
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"status": "ignored", "reason": "priority"})
        mocked.assert_not_called()

    def test_missing_pod_fields_is_ignored(self) -> None:
        alert = {"priority": "Critical", "output_fields": {"k8s.ns.name": "llm-secguard"}}
        with mock.patch.object(app, "patch_pod_quarantine") as mocked:
            status, payload = self._request("POST", "/alert", json.dumps(alert).encode("utf-8"))
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"status": "ignored", "reason": "missing_pod_fields"})
        mocked.assert_not_called()

    def test_malformed_json_returns_400(self) -> None:
        status, payload = self._request("POST", "/alert", b"{not-valid-json")
        self.assertEqual(status, 400)
        self.assertEqual(payload, {"error": "invalid_json"})

    def test_non_object_json_returns_400(self) -> None:
        status, payload = self._request("POST", "/alert", b'["list-not-dict"]')
        self.assertEqual(status, 400)
        self.assertEqual(payload, {"error": "invalid_json"})

    def test_k8s_patch_exception_returns_502(self) -> None:
        alert = {
            "priority": "Error",
            "output_fields": {
                "k8s.ns.name": "llm-secguard",
                "k8s.pod.name": "llm-secguard-6f8b9c-abcde",
            },
        }
        with mock.patch.object(app, "patch_pod_quarantine", side_effect=RuntimeError("api down")):
            status, payload = self._request("POST", "/alert", json.dumps(alert).encode("utf-8"))
        self.assertEqual(status, 502)
        self.assertEqual(payload, {"error": "k8s_patch_failed"})


class PatchPodQuarantineTest(unittest.TestCase):
    def test_patch_request_construction_and_404_idempotency(self) -> None:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
            tf.write("fake-sa-token\n")
            token_path = tf.name
        try:
            captured = {}

            class DummyResp:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            def fake_urlopen(req, context=None, timeout=None):
                captured["url"] = req.full_url
                captured["method"] = req.get_method()
                captured["auth"] = req.get_header("Authorization")
                captured["ctype"] = req.get_header("Content-type")
                captured["body"] = json.loads(req.data.decode("utf-8"))
                return DummyResp()

            with (
                mock.patch.object(app, "SA_TOKEN_PATH", token_path),
                mock.patch("ssl.create_default_context", return_value=object()),
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                res = app.patch_pod_quarantine("llm-secguard", "pod-1")

            self.assertEqual(res, "http_200")
            self.assertEqual(captured["method"], "PATCH")
            self.assertTrue(captured["url"].endswith("/api/v1/namespaces/llm-secguard/pods/pod-1"))
            self.assertEqual(captured["auth"], "Bearer fake-sa-token")
            self.assertEqual(captured["ctype"], "application/merge-patch+json")
            self.assertEqual(captured["body"], {"metadata": {"labels": {"quarantine": "true"}}})

            err_404 = urllib.error.HTTPError(
                captured["url"], 404, "Not Found", {}, io.BytesIO(b"{}")
            )
            with (
                mock.patch.object(app, "SA_TOKEN_PATH", token_path),
                mock.patch("ssl.create_default_context", return_value=object()),
                mock.patch("urllib.request.urlopen", side_effect=err_404),
            ):
                self.assertEqual(app.patch_pod_quarantine("llm-secguard", "gone-pod"), "pod_not_found")
        finally:
            os.remove(token_path)


if __name__ == "__main__":
    unittest.main()
