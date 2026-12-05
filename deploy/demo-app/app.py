"""Tiny instrumented HTTP service for the CloudRAG X Kubernetes demo (stdlib only).

GET /        handle a request: optional CPU work, optional injected errors, then call every URL in CALLS.
GET /metrics Prometheus text format: http_requests_total{code}, http_request_duration_seconds{quantile}.
GET /healthz liveness.

Behaviour is configured by environment variables so faults are ordinary Kubernetes changes:
  CALLS             comma-separated downstream URLs
  ERROR_RATE        fraction of requests that fail with 500 (default from the image: DEFAULT_ERROR_RATE)
  LEAK_MB_PER_MIN   memory retained per minute (simulates a leak; OOMKilled once over the container limit)
  CPU_WORK_MS       busy-loop per request
  LOAD_RPS          if set, this pod is a load generator calling CALLS at this rate instead of serving

Tracing (OpenTelemetry conventions, no SDK): W3C ``traceparent`` propagation, a SERVER span per request and a CLIENT
span per downstream call, exported as OTLP/HTTP JSON when OTEL_EXPORTER_OTLP_ENDPOINT is set.
  OTEL_SERVICE_NAME, OTEL_EXPORTER_OTLP_ENDPOINT, OTEL_EXPORTER_OTLP_HEADERS ("k=v,k2=v2"),
  OTEL_TRACES_SAMPLER_ARG (head sampling ratio for traces started here, default 0.2)
"""

import json
import os
import random
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

CALLS = [u for u in os.environ.get("CALLS", "").split(",") if u]
ERROR_RATE = float(os.environ.get("ERROR_RATE", os.environ.get("DEFAULT_ERROR_RATE", "0")))
LEAK = float(os.environ.get("LEAK_MB_PER_MIN", "0"))
CPU_MS = float(os.environ.get("CPU_WORK_MS", "0"))
LOAD = float(os.environ.get("LOAD_RPS", "0"))

SERVICE = os.environ.get("OTEL_SERVICE_NAME", "unknown")
OTLP = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").rstrip("/")
OTLP_HEADERS = dict(kv.split("=", 1) for kv in os.environ.get("OTEL_EXPORTER_OTLP_HEADERS", "").split(",") if "=" in kv)
RATIO = float(os.environ.get("OTEL_TRACES_SAMPLER_ARG", "0.2"))
spans_out: deque = deque(maxlen=5000)

lock = threading.Lock()
counts = {"200": 0, "500": 0}
durations = deque(maxlen=500)
leaked = []


def new_ctx(parent: str | None):
    """(trace_id, parent_span_id, sampled) from an incoming traceparent, or a new head-sampled trace."""
    if parent:
        parts = parent.split("-")
        if len(parts) == 4 and len(parts[1]) == 32 and len(parts[2]) == 16:
            return parts[1], parts[2], parts[3] == "01"
    return secrets.token_hex(16), "", random.random() < RATIO


def record(trace_id, span_id, parent_id, kind, name, t0, t1, status_code, attrs):
    spans_out.append({"traceId": trace_id, "spanId": span_id, "parentSpanId": parent_id, "name": name, "kind": kind,
                      "startTimeUnixNano": str(int(t0 * 1e9)), "endTimeUnixNano": str(int(t1 * 1e9)),
                      "status": {"code": 2 if status_code >= 500 else 1},
                      "attributes": [{"key": k, "value": {"intValue": str(v)} if isinstance(v, int) else {"stringValue": str(v)}}
                                     for k, v in {**attrs, "http.response.status_code": status_code}.items()]})


def call(url: str, timeout: float = 2.0, ctx=None) -> bool:
    span_id = secrets.token_hex(8)
    headers = {}
    if ctx:
        headers["traceparent"] = f"00-{ctx[0]}-{span_id}-{'01' if ctx[2] else '00'}"
    t0, code = time.time(), 599
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception:
        code = 599  # connection error / timeout
    if ctx and ctx[2] and OTLP:
        host = urlparse(url).hostname or ""
        record(ctx[0], span_id, ctx[1], 3, "GET", t0, time.time(), code, {"url.full": url, "server.address": host})
    return code < 500


def export_loop():
    while OTLP:
        time.sleep(5)
        batch = []
        while spans_out and len(batch) < 2000:
            batch.append(spans_out.popleft())
        if not batch:
            continue
        body = json.dumps({"resourceSpans": [{"resource": {"attributes": [
            {"key": "service.name", "value": {"stringValue": SERVICE}}]},
            "scopeSpans": [{"scope": {"name": "cragx-demo"}, "spans": batch}]}]}).encode()
        req = urllib.request.Request(OTLP + "/v1/traces", data=body, method="POST",
                                     headers={"Content-Type": "application/json", **OTLP_HEADERS})
        try:
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            pass  # telemetry must never break the app


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code: int, body: bytes, ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            return self._send(200, b"ok")
        if self.path == "/metrics":
            with lock:
                d = sorted(durations)
                q = lambda p: d[min(int(p * len(d)), len(d) - 1)] if d else 0.0  # noqa: E731
                lines = ["# TYPE http_requests_total counter"]
                lines += [f'http_requests_total{{code="{c}"}} {n}' for c, n in counts.items()]
                lines += ["# TYPE http_request_duration_seconds summary"]
                lines += [f'http_request_duration_seconds{{quantile="{p}"}} {q(p):.6f}' for p in (0.5, 0.95, 0.99)]
            return self._send(200, ("\n".join(lines) + "\n").encode(), "text/plain; version=0.0.4")
        t0 = time.perf_counter()
        w0 = time.time()
        trace_id, parent_id, sampled = new_ctx(self.headers.get("traceparent"))
        my_span = secrets.token_hex(8)
        ctx = (trace_id, my_span, sampled)
        if CPU_MS:
            end = t0 + CPU_MS / 1000
            while time.perf_counter() < end:
                pass
        ok = random.random() >= ERROR_RATE
        for u in CALLS:
            ok &= call(u, ctx=ctx)
        code = 200 if ok else 500
        if sampled and OTLP:
            record(trace_id, my_span, parent_id, 2, "GET /", w0, time.time(), code, {"http.route": "/"})
        with lock:
            counts[str(code)] += 1
            durations.append(time.perf_counter() - t0)
        self._send(code, b"ok" if ok else b"error")


def leak_loop():
    while LEAK > 0:
        leaked.append(bytearray(b"\x01") * int(LEAK * 1024 * 1024 / 6))  # every 10 s; touched so it is resident
        time.sleep(10)


def load_loop():
    while True:
        t0 = time.perf_counter()
        for u in CALLS:
            threading.Thread(target=call, args=(u, 5.0, new_ctx(None)), daemon=True).start()
        time.sleep(max(0.0, 1.0 / LOAD - (time.perf_counter() - t0)))


if __name__ == "__main__":
    threading.Thread(target=leak_loop, daemon=True).start()
    threading.Thread(target=export_loop, daemon=True).start()
    if LOAD:
        threading.Thread(target=load_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
