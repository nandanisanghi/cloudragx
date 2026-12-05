"""OTLP/HTTP trace receiver: POST {base}/otlp/v1/traces (point OTEL_EXPORTER_OTLP_ENDPOINT at {base}/otlp).

Authentication is a per-environment ingest key (``Authorization: Bearer crx_<env>_<secret>``), created by an admin
with POST /api/v1/environments/{id}/ingest-key. Only its SHA-256 is stored. The key can only write spans into that
one environment; it cannot read anything.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections import defaultdict, deque

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from cloudragx.db.models import Environment
from cloudragx.telemetry.otlp import spans_from_json, spans_from_protobuf

router = APIRouter(tags=["otlp"])
MAX_BODY = 5 * 2**20
MAX_SPANS = 20_000
PER_MINUTE = 1200
_hits: dict[str, deque] = defaultdict(deque)


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _env_for_key(request: Request) -> Environment:
    auth = request.headers.get("authorization", "")
    key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    parts = key.split("_")
    if len(parts) != 3 or parts[0] != "crx":
        raise HTTPException(401, "missing or malformed ingest key")
    with request.app.state.db.session() as s:
        env = s.get(Environment, parts[1])
        stored = ((env.config or {}).get("otlp_key_sha256") if env else None) or ""
        if not env or not hmac.compare_digest(stored, key_hash(key)):
            raise HTTPException(401, "invalid ingest key")
        s.expunge(env)
    return env


@router.post("/otlp/v1/traces")
async def receive_traces(request: Request):
    env = _env_for_key(request)
    q, now = _hits[env.id], time.monotonic()
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= PER_MINUTE:
        raise HTTPException(429, "ingest rate limit exceeded")
    q.append(now)
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(413, "payload too large")
    ctype = request.headers.get("content-type", "").split(";")[0].strip()
    try:
        if ctype == "application/x-protobuf":
            spans = spans_from_protobuf(body)
        else:
            spans = spans_from_json(json.loads(body or b"{}"))
    except RuntimeError as e:
        raise HTTPException(415, str(e)) from e
    except (ValueError, KeyError, TypeError) as e:
        raise HTTPException(400, f"invalid OTLP payload ({type(e).__name__})") from e
    if len(spans) > MAX_SPANS:
        raise HTTPException(413, f"at most {MAX_SPANS} spans per request")
    request.app.state.store.write_spans(env.id, spans, "observed")
    return JSONResponse({"partialSuccess": {}})
