"""A minimal Langfuse server for tests: records what the Langfuse SDK and Aegra send.

It accepts OTLP traces (``POST /api/public/otel/v1/traces``, protobuf, optionally gzipped) and
score batches (``POST /api/public/scores``), checks their Basic authentication and answers the
way Langfuse does. It runs on 127.0.0.1 in a background thread.
"""

from __future__ import annotations

import base64
import gzip
import json
import threading
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PUBLIC_KEY = "pk-lf-test"
SECRET_KEY = "sk-lf-test"


def _value(value: Any) -> Any:
    kind = value.WhichOneof("value")
    if kind == "array_value":
        return [_value(v) for v in value.array_value.values]
    if kind == "kvlist_value":
        return {kv.key: _value(kv.value) for kv in value.kvlist_value.values}
    return getattr(value, kind) if kind else None


class FakeLangfuse:
    def __init__(self) -> None:
        self.spans: list[dict[str, Any]] = []
        self.scores: list[dict[str, Any]] = []
        self.rejected: list[str] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    def clear(self) -> None:
        with self._lock:
            self.spans.clear()
            self.scores.clear()
            self.rejected.clear()

    def traces(self) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        with self._lock:
            for span in self.spans:
                grouped[span["trace_id"]].append(span)
        return dict(grouped)

    def start(self) -> str:
        # Imported here: the module's constants must load without the tracing extra.
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
            ExportTraceServiceResponse,
        )

        fake = self
        expected = "Basic " + base64.b64encode(f"{PUBLIC_KEY}:{SECRET_KEY}".encode()).decode()

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, status: int, body: bytes, kind: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authorized(self) -> bool:
                if self.headers.get("Authorization") == expected:
                    return True
                with fake._lock:
                    fake.rejected.append(self.path)
                self._reply(401, b'{"message": "Invalid credentials"}')
                return False

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if not self._authorized():
                    return
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                if self.path.endswith("/api/public/otel/v1/traces"):
                    spans = [
                        {
                            "trace_id": span.trace_id.hex(),
                            "span_id": span.span_id.hex(),
                            "parent_span_id": span.parent_span_id.hex(),
                            "name": span.name,
                            "attributes": {a.key: _value(a.value) for a in span.attributes},
                        }
                        for resource in ExportTraceServiceRequest.FromString(body).resource_spans
                        for scope in resource.scope_spans
                        for span in scope.spans
                    ]
                    with fake._lock:
                        fake.spans.extend(spans)
                    response = ExportTraceServiceResponse().SerializeToString()
                    self._reply(200, response, "application/x-protobuf")
                elif self.path.endswith("/api/public/scores"):
                    with fake._lock:
                        fake.scores.extend(json.loads(body))
                    self._reply(202, b'{"message": "Accepted"}')
                else:
                    self._reply(404, b'{"message": "Not found"}')

            def do_GET(self) -> None:
                if not self._authorized():
                    return
                if self.path.endswith("/api/public/projects"):
                    project = {"id": "test-project", "name": "test", "metadata": {}}
                    self._reply(200, json.dumps({"data": [project]}).encode())
                else:
                    self._reply(404, b'{"message": "Not found"}')

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
