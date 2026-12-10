#!/usr/bin/env python3
"""Lightweight OpenAI-compatible fault-injection mock upstream (stdlib only).

Used in W4 Chaos Scenario B to inject controlled latency, HTTP error codes,
or per-request status sequences into llm-secguard's OpenAICompatBackend.
Supports both /v1/chat/completions and /chat/completions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def _parse_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _parse_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def parse_status_sequence(raw: str) -> list[tuple[int, float | None]]:
    """Parse comma-separated entries like '500,500,200' or '503:0.5,200:0'."""
    entries: list[tuple[int, float | None]] = []
    for token in raw.split(","):
        item = token.strip()
        if not item:
            continue
        if ":" in item:
            code_str, delay_str = item.split(":", 1)
            code = int(code_str.strip())
            delay = float(delay_str.strip())
        else:
            code = int(item)
            delay = None
        if not 100 <= code <= 599:
            raise ValueError(f"HTTP status code out of range: {code}")
        if delay is not None and delay < 0:
            raise ValueError(f"delay must be non-negative: {delay}")
        entries.append((code, delay))
    return entries


@dataclass(frozen=True)
class ChaosConfig:
    host: str = "0.0.0.0"
    port: int = 18080
    delay_seconds: float = 0.0
    status_code: int = 200
    status_sequence: list[tuple[int, float | None]] = field(default_factory=list)
    sequence_loop: bool = False
    model_name: str = "chaos-mock-model"


class ChaosState:
    """Thread-safe counter and deterministic fault-injection selector."""

    def __init__(self, config: ChaosConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._requests_served = 0

    def next_decision(self) -> tuple[int, int, float]:
        with self._lock:
            self._requests_served += 1
            req_index = self._requests_served
        seq = self.config.status_sequence
        if not seq:
            return req_index, self.config.status_code, self.config.delay_seconds
        pos = req_index - 1
        if self.config.sequence_loop:
            code, item_delay = seq[pos % len(seq)]
        else:
            code, item_delay = seq[min(pos, len(seq) - 1)]
        delay = self.config.delay_seconds if item_delay is None else item_delay
        return req_index, code, delay

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            served = self._requests_served
        return {
            "status": "ok",
            "requests_served": served,
            "default_status_code": self.config.status_code,
            "delay_seconds": self.config.delay_seconds,
            "status_sequence": [
                {"status_code": code, "delay_seconds": delay}
                for code, delay in self.config.status_sequence
            ],
            "sequence_loop": self.config.sequence_loop,
        }


def build_chat_completion(payload: dict[str, Any], default_model: str) -> dict[str, Any]:
    """Build an OpenAI Chat Completions response compatible with OpenAICompatBackend."""
    model = str(payload.get("model") or default_model)
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:12]
    messages = payload.get("messages") or []
    last_content = messages[-1].get("content") if messages and isinstance(messages[-1], dict) else ""
    if not isinstance(last_content, str):
        last_content = json.dumps(last_content, default=str) if last_content else ""
    prompt_tokens = max(
        1,
        sum(len(str(m.get("content") or "")) for m in messages if isinstance(m, dict)) // 4,
    )
    completion_tokens = len(last_content) // 4 + 1
    return {
        "id": f"chatcmpl-chaos-{digest}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": f"[chaos-mock:{model}] {last_content}"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def make_handler(state: ChaosState) -> type[BaseHTTPRequestHandler]:
    class ChaosHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(
            self, status: int, body: dict[str, Any], extra_headers: dict[str, str] | None = None
        ) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                self._send_json(200, state.snapshot())
                return
            self._send_json(404, {"error": {"message": f"not found: {path}", "type": "not_found"}})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path not in {"/v1/chat/completions", "/chat/completions"}:
                self._send_json(404, {"error": {"message": f"not found: {path}", "type": "not_found"}})
                return

            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": {"message": "invalid Content-Length", "type": "invalid_request"}})
                return

            raw_body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(raw_body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("JSON body must be an object")
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_json(400, {"error": {"message": f"invalid JSON payload: {exc}", "type": "invalid_request"}})
                return

            req_index, status_code, delay = state.next_decision()
            if delay > 0:
                time.sleep(delay)

            headers = {
                "x-chaos-request-index": str(req_index),
                "x-chaos-injected-status": str(status_code),
            }
            if status_code == 200:
                self._send_json(200, build_chat_completion(payload, state.config.model_name), headers)
            else:
                self._send_json(
                    status_code,
                    {
                        "error": {
                            "message": f"chaos mock injected HTTP {status_code} on request #{req_index}",
                            "type": "chaos_injected_error",
                            "code": status_code,
                        }
                    },
                    headers,
                )

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if _parse_bool_env("CHAOS_QUIET", False):
                return
            sys.stderr.write(f"[chaos-mock] {self.address_string()} - {format % args}\n")

    return ChaosHandler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_server(config: ChaosConfig) -> tuple[ReusableThreadingHTTPServer, ChaosState]:
    state = ChaosState(config)
    server = ReusableThreadingHTTPServer((config.host, config.port), make_handler(state))
    return server, state


def parse_args(argv: list[str] | None = None) -> ChaosConfig:
    parser = argparse.ArgumentParser(
        description="OpenAI-compatible fault-injection mock upstream for W4 chaos drills."
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("CHAOS_MOCK_HOST", "0.0.0.0"),
        help="Bind host (env: CHAOS_MOCK_HOST, default: 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_parse_int_env("CHAOS_MOCK_PORT", 18080),
        help="Bind port (env: CHAOS_MOCK_PORT, default: 18080)",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=_parse_float_env("CHAOS_DELAY_SECONDS", 0.0),
        help="Artificial response delay in seconds (env: CHAOS_DELAY_SECONDS, default: 0.0)",
    )
    parser.add_argument(
        "--status-code",
        type=int,
        default=_parse_int_env("CHAOS_STATUS_CODE", 200),
        help="Default HTTP status code to return (env: CHAOS_STATUS_CODE, default: 200)",
    )
    parser.add_argument(
        "--status-sequence",
        default=os.environ.get("CHAOS_STATUS_SEQUENCE", ""),
        help="Comma-separated per-request status[:delay] sequence, e.g. '500,500,200' or '200:5,200:0'",
    )
    parser.add_argument(
        "--sequence-loop",
        action="store_true",
        default=_parse_bool_env("CHAOS_SEQUENCE_LOOP", False),
        help="Loop status sequence instead of holding the final entry (env: CHAOS_SEQUENCE_LOOP)",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("CHAOS_MODEL_NAME", "chaos-mock-model"),
        help="Fallback model name in responses (env: CHAOS_MODEL_NAME)",
    )
    ns = parser.parse_args(argv)
    if ns.delay_seconds < 0:
        parser.error("--delay-seconds must be >= 0")
    if not 100 <= ns.status_code <= 599:
        parser.error("--status-code must be between 100 and 599")
    try:
        seq = parse_status_sequence(ns.status_sequence)
    except ValueError as exc:
        parser.error(str(exc))
    return ChaosConfig(
        host=ns.host,
        port=ns.port,
        delay_seconds=ns.delay_seconds,
        status_code=ns.status_code,
        status_sequence=seq,
        sequence_loop=ns.sequence_loop,
        model_name=ns.model,
    )


def main(argv: list[str] | None = None) -> int:
    config = parse_args(argv)
    server, _ = create_server(config)

    def _handle_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    print(
        f"[chaos-mock] listening on http://{config.host}:{server.server_port} "
        f"(status={config.status_code}, delay={config.delay_seconds}s, "
        f"sequence={config.status_sequence}, loop={config.sequence_loop})",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
