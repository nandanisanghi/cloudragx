"""OpenTelemetry (OTLP/HTTP) trace ingestion: request body -> unified ``Span`` records.

Accepts the two encodings the OTLP/HTTP spec defines: JSON (always) and protobuf (when the optional
``opentelemetry-proto`` package is installed, extra ``otel``). Only what the platform uses is kept: service, operation,
timing, error status and, for client spans, the peer service.
"""

from __future__ import annotations

import base64
import re
from datetime import UTC, datetime
from urllib.parse import urlparse

from cloudragx.telemetry.schema import Span

SERVER, CLIENT, PRODUCER, CONSUMER = 2, 3, 4, 5
_KIND = {"SPAN_KIND_SERVER": SERVER, "SPAN_KIND_CLIENT": CLIENT, "SPAN_KIND_PRODUCER": PRODUCER,
         "SPAN_KIND_CONSUMER": CONSUMER}
PEER_KEYS = ("peer.service", "server.address", "net.peer.name", "http.host")
URL_KEYS = ("url.full", "http.url")


def _attr_value(v: dict):
    for k in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if k in v:
            return int(v[k]) if k == "intValue" else v[k]
    return None


def _attrs(lst) -> dict:
    return {a["key"]: _attr_value(a.get("value", {})) for a in (lst or []) if "key" in a}


def _id(v) -> str:
    """OTLP/JSON ids are hex; tolerate base64 from exporters that send the protobuf JSON mapping."""
    if not v:
        return ""
    if re.fullmatch(r"[0-9a-fA-F]+", v):
        return v.lower()
    try:
        return base64.b64decode(v).hex()
    except ValueError:
        return str(v)


def peer_name(attrs: dict) -> str:
    """Logical name of the called service: peer.service, else the host of server.address / URL, without the
    Kubernetes DNS suffix (order.shop.svc.cluster.local -> order)."""
    host = None
    for k in PEER_KEYS:
        if attrs.get(k):
            host = str(attrs[k])
            break
    if host is None:
        for k in URL_KEYS:
            if attrs.get(k):
                host = urlparse(str(attrs[k])).hostname
                break
    if not host:
        return ""
    host = host.split(":")[0].lower()
    if re.fullmatch(r"[\d.]+", host):
        return host
    return host.split(".")[0] if (".svc" in host or host.count(".") <= 1) else host


def _is_error(sp: dict, attrs: dict) -> bool:
    code = (sp.get("status") or {}).get("code")
    if code in (2, "STATUS_CODE_ERROR"):
        return True
    st = attrs.get("http.response.status_code") or attrs.get("http.status_code")
    return st is not None and int(st) >= 500


def spans_from_json(body: dict) -> list[Span]:
    out: list[Span] = []
    for rs in body.get("resourceSpans", []) or []:
        res = _attrs((rs.get("resource") or {}).get("attributes"))
        service = str(res.get("service.name") or "unknown")
        for ss in (rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []):
            for sp in ss.get("spans", []) or []:
                attrs = _attrs(sp.get("attributes"))
                kind = sp.get("kind", 0)
                kind = _KIND.get(kind, kind) if isinstance(kind, str) else int(kind)
                t0, t1 = int(sp.get("startTimeUnixNano", 0)), int(sp.get("endTimeUnixNano", 0))
                if not t0:
                    continue
                peer = peer_name(attrs) if kind in (CLIENT, PRODUCER) else ""
                out.append(Span(trace_id=_id(sp.get("traceId")), span_id=_id(sp.get("spanId")),
                                parent_id=_id(sp.get("parentSpanId")), service=service,
                                operation=str(sp.get("name", ""))[:200],
                                start=datetime.fromtimestamp(t0 / 1e9, UTC),
                                duration_ms=max(t1 - t0, 0) / 1e6, error=_is_error(sp, attrs),
                                peer="" if peer == service else peer))
    return out


def spans_from_protobuf(data: bytes) -> list[Span]:
    try:
        from google.protobuf.json_format import MessageToDict
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    except ImportError as e:
        raise RuntimeError("protobuf OTLP needs the 'otel' extra (opentelemetry-proto); send JSON instead") from e
    req = ExportTraceServiceRequest()
    req.ParseFromString(data)
    return spans_from_json(MessageToDict(req))
