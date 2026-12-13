"""Minimal zero-dependency SOAR webhook: labels alerted Pods with quarantine=true."""
import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.getenv("PORT", "8080"))
ALLOWED_NS = {s.strip() for s in os.getenv("ALLOWED_NAMESPACES", "llm-secguard").split(",") if s.strip()}
PRIORITIES = {s.strip().lower() for s in os.getenv("TRIGGER_PRIORITIES", "critical,error,warning").split(",") if s.strip()}
LABEL_KEY = os.getenv("QUARANTINE_LABEL_KEY", "quarantine")
LABEL_VAL = os.getenv("QUARANTINE_LABEL_VALUE", "true")
SA_TOKEN_PATH = os.getenv("SA_TOKEN_PATH", "/var/run/secrets/kubernetes.io/serviceaccount/token")
SA_CA_PATH = os.getenv("SA_CA_PATH", "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
MAX_BODY_BYTES = 1024 * 1024


def patch_pod_quarantine(namespace: str, pod: str) -> str:
    """Idempotently apply the quarantine label to a Pod via the K8s in-cluster API."""
    host = os.getenv("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
    port = os.getenv("KUBERNETES_SERVICE_PORT", "443")
    with open(SA_TOKEN_PATH, "r", encoding="utf-8") as fh:
        token = fh.read().strip()
    ns_q, pod_q = urllib.parse.quote(namespace, safe=""), urllib.parse.quote(pod, safe="")
    url = f"https://{host}:{port}/api/v1/namespaces/{ns_q}/pods/{pod_q}"
    body = json.dumps({"metadata": {"labels": {LABEL_KEY: LABEL_VAL}}}).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="PATCH",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/merge-patch+json",
            "Accept": "application/json",
        },
    )
    ctx = ssl.create_default_context(cafile=SA_CA_PATH)
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=5) as resp:
            return f"http_{resp.status}"
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return "pod_not_found"
        raise


class WebhookHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            return self._send_json(200, {"status": "ok"})
        return self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if self.path != "/alert":
            return self._send_json(404, {"error": "not_found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._send_json(400, {"error": "invalid_content_length"})
        if length <= 0 or length > MAX_BODY_BYTES:
            return self._send_json(400, {"error": "invalid_content_length"})
        try:
            alert = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(alert, dict):
                raise ValueError("not an object")
        except (ValueError, UnicodeDecodeError):
            return self._send_json(400, {"error": "invalid_json"})
        if str(alert.get("priority", "")).lower() not in PRIORITIES:
            return self._send_json(200, {"status": "ignored", "reason": "priority"})
        fields = alert.get("output_fields") or {}
        ns = fields.get("k8s.ns.name") if isinstance(fields, dict) else None
        pod = fields.get("k8s.pod.name") if isinstance(fields, dict) else None
        if not ns or not pod or not isinstance(ns, str) or not isinstance(pod, str):
            return self._send_json(200, {"status": "ignored", "reason": "missing_pod_fields"})
        if ns not in ALLOWED_NS:
            return self._send_json(200, {"status": "ignored", "reason": "namespace_not_allowed"})
        try:
            result = patch_pod_quarantine(ns, pod)
        except Exception as exc:
            self.log_error("quarantine patch failed for %s/%s: %s", ns, pod, exc)
            return self._send_json(502, {"error": "k8s_patch_failed"})
        return self._send_json(200, {"status": "quarantined", "namespace": ns, "pod": pod, "result": result})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), WebhookHandler).serve_forever()
