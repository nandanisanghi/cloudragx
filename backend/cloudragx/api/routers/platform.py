"""Dashboard, anomalies, predictions, knowledge, evaluations, policies, audit, SSE stream, system info."""

from __future__ import annotations

import asyncio
import json
import statistics
import threading
from collections import Counter
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from cloudragx.actions.policy import DEFAULT_RULES
from cloudragx.analyzers.slo import service_health, slo_status
from cloudragx.api.deps import (
    Principal,
    current_user,
    env_now,
    get_env,
    get_session,
    require,
    user_from_query_token,
)
from cloudragx.api.serialize import row, rows
from cloudragx.core.ids import utcnow
from cloudragx.db.models import (
    Anomaly,
    AuditLog,
    Chunk,
    Document,
    Event,
    Execution,
    ExperimentRun,
    Incident,
    Policy,
    Prediction,
)
from cloudragx.incidents.ledger import audit
from cloudragx.knowledge.search import ingest, search
from cloudragx.twin.service import graph_at

router = APIRouter(tags=["platform"])


# ---------------------------------------------------------------------------- dashboard
@router.get("/dashboard/{env_id}")
def dashboard(env_id: str, request: Request, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    now = env_now(request, env)
    store = request.app.state.store
    gv = graph_at(s, env.id)
    latest = store.latest(env.id)
    active = [a for a in s.scalars(select(Anomaly).where(Anomaly.env_id == env.id, Anomaly.active.is_(True)))
              if not (a.details or {}).get("residual")]
    anom_nodes = {a.node_key for a in active}
    health = {n: service_health(latest.get(n, {}), n in anom_nodes) for n in gv.service_nodes()}
    incs = list(s.scalars(select(Incident).where(Incident.env_id == env.id)))
    open_incs = [i for i in incs if i.status not in ("RESOLVED", "CLOSED")]
    preds = list(s.scalars(select(Prediction).where(Prediction.env_id == env.id, Prediction.predicted_at >= now - timedelta(minutes=2))
                           .order_by(Prediction.risk_score.desc()).limit(8)))
    anoms_hour = list(s.scalars(select(Anomaly).where(Anomaly.env_id == env.id, Anomaly.detected_at >= now - timedelta(hours=1))))
    buckets = Counter(int((now - a.detected_at).total_seconds() // 300) for a in anoms_hour)
    resolved = [i for i in incs if i.resolved_at]
    mttd = [(i.detected_at - i.onset).total_seconds() for i in incs]
    mttr = [(i.resolved_at - i.onset).total_seconds() for i in resolved]
    auto_fixed = sum(1 for i in resolved if s.scalar(select(Execution.id).where(Execution.incident_id == i.id,
                                                                                 Execution.status == "succeeded").limit(1)))
    return {
        "env_id": env.id, "now": now.isoformat(),
        "health": health, "health_counts": Counter(health.values()),
        "open_incidents": rows(open_incs, exclude=("details",)),
        "slos": slo_status(store, env.id, now),
        "predictions": rows(preds, exclude=("forecast",)),
        "anomaly_trend": [{"minutes_ago": k * 5, "count": buckets.get(k, 0)} for k in range(11, -1, -1)],
        "active_anomalies": len(active),
        "reliability": {
            "incidents_total": len(incs), "incidents_open": len(open_incs),
            "mttd_s": round(statistics.fmean(mttd), 1) if mttd else None,
            "mttr_s": round(statistics.fmean(mttr), 1) if mttr else None,
            "auto_remediated": auto_fixed,
            "escalated": sum(1 for i in incs if i.status == "ESCALATED"),
            "note": "MTTD/MTTR measured from the estimated symptom onset of each incident",
        },
    }


@router.get("/anomalies")
def anomalies(env_id: str, active: bool | None = None, limit: int = Query(200, le=1000), p: Principal = Depends(current_user),
              s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    q = select(Anomaly).where(Anomaly.env_id == env.id)
    if active is not None:
        q = q.where(Anomaly.active.is_(active))
    return rows(s.scalars(q.order_by(Anomaly.detected_at.desc()).limit(limit)))


@router.get("/predictions")
def predictions(env_id: str, request: Request, minutes: int = 10, p: Principal = Depends(current_user),
                s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    now = env_now(request, env)
    return rows(s.scalars(select(Prediction).where(Prediction.env_id == env.id, Prediction.predicted_at >= now - timedelta(minutes=minutes))
                          .order_by(Prediction.predicted_at.desc(), Prediction.risk_score.desc()).limit(200)))


# ---------------------------------------------------------------------------- knowledge
class DocIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    content: str = Field(min_length=1, max_length=200_000)
    kind: str = "runbook"


@router.get("/knowledge/documents")
def documents(p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    out = []
    for d in s.scalars(select(Document).where(Document.org_id == p.org_id).order_by(Document.created_at.desc())):
        n = len(list(s.scalars(select(Chunk.id).where(Chunk.document_id == d.id))))
        out.append({**row(d, exclude=("content",)), "chunks": n, "chars": len(d.content)})
    return out


@router.get("/knowledge/documents/{doc_id}")
def document(doc_id: str, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    d = s.get(Document, doc_id)
    if d is None or d.org_id != p.org_id:
        raise HTTPException(404, "document not found")
    return row(d)


@router.post("/knowledge/documents", status_code=201)
def add_document(body: DocIn, p: Principal = Depends(require("responder")), s: Session = Depends(get_session)):
    d = ingest(s, p.org_id, body.title, body.content, body.kind, source=f"upload:{p.email}")
    audit(s, p.org_id, p.email, "knowledge.ingest", d.title, {"version": d.version})
    return row(d, exclude=("content",))


@router.delete("/knowledge/documents/{doc_id}", status_code=204)
def delete_document(doc_id: str, p: Principal = Depends(require("admin")), s: Session = Depends(get_session)):
    d = s.get(Document, doc_id)
    if d is None or d.org_id != p.org_id:
        raise HTTPException(404, "document not found")
    s.execute(delete(Chunk).where(Chunk.document_id == d.id))
    s.delete(d)
    audit(s, p.org_id, p.email, "knowledge.delete", d.title)


@router.get("/knowledge/search")
def knowledge_search(q: str = Query(min_length=2), k: int = Query(5, le=20), hybrid: bool = True, rerank: bool = True,
                     p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    return search(s, p.org_id, q, k, hybrid, rerank)


# ---------------------------------------------------------------------------- evaluations
class EvalIn(BaseModel):
    name: str = "experiment"
    scenarios: list[str] | None = None
    seeds: list[int] = Field(default_factory=lambda: [201, 202, 203])
    baselines: list[str] = Field(default_factory=lambda: ["A_threshold", "B_statistical", "C_no_dependency", "D_dependency", "E_full"])
    ablations: list[str] = Field(default_factory=list)


@router.get("/evaluations")
def list_evals(_: Principal = Depends(current_user), s: Session = Depends(get_session)):
    return rows(s.scalars(select(ExperimentRun).order_by(ExperimentRun.started_at.desc()).limit(50)), exclude=("rows",))


@router.get("/evaluations/{run_id}")
def get_eval(run_id: str, _: Principal = Depends(current_user), s: Session = Depends(get_session)):
    r = s.get(ExperimentRun, run_id)
    if r is None:
        raise HTTPException(404, "run not found")
    return row(r)


@router.post("/evaluations", status_code=202)
def start_eval(body: EvalIn, request: Request, p: Principal = Depends(require("responder")), s: Session = Depends(get_session)):
    from cloudragx.analyzers.base import ABLATIONS, BASELINES
    from cloudragx.research.harness import run_experiment
    from cloudragx.simulator.scenarios import SCENARIOS

    scen = body.scenarios or [k for k, v in SCENARIOS.items() if v.suite == "core"]
    bad = [b for b in body.baselines if b not in BASELINES] + [a for a in body.ablations if a not in ABLATIONS] + \
          [x for x in scen if x not in SCENARIOS]
    if bad:
        raise HTTPException(422, f"unknown: {bad}")
    n = (len(body.baselines) + len(body.ablations)) * len(scen) * len(body.seeds)
    if n > 240:
        raise HTTPException(422, f"{n} cases requested; run large experiments from the CLI (limit 240 via API)")
    run = ExperimentRun(name=body.name, config=body.model_dump())
    s.add(run)
    s.commit()
    db = request.app.state.db
    run_id = run.id

    def work():
        try:
            res = run_experiment(body.name, scen, tuple(body.seeds), body.baselines, body.ablations, progress=None)
            with db.session() as s2:
                r = s2.get(ExperimentRun, run_id)
                r.status, r.finished_at, r.summary, r.rows = "completed", utcnow(), res["summary"], res["rows"]
                r.git_sha = res["meta"]["git_sha"]
        except Exception as e:  # pragma: no cover
            with db.session() as s2:
                r = s2.get(ExperimentRun, run_id)
                r.status, r.finished_at, r.summary = "failed", utcnow(), {"error": str(e)}

    threading.Thread(target=work, daemon=True, name=f"eval-{run_id[:8]}").start()
    audit(s, p.org_id, p.email, "evaluation.start", run_id, {"cases": n})
    return {"id": run_id, "cases": n, "status": "running"}


# ---------------------------------------------------------------------------- policies / audit / system
@router.get("/policies")
def get_policy(p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    pol = s.scalar(select(Policy).where(Policy.org_id == p.org_id, Policy.active.is_(True)))
    return {"rules": pol.rules if pol else DEFAULT_RULES, "defaults": DEFAULT_RULES,
            "levels": {"L0": "read-only investigation", "L1": "recommendation only", "L2": "human-approved low risk",
                       "L3": "pre-authorised narrow scope", "L4": "high impact, admin approval"}}


class PolicyIn(BaseModel):
    rules: dict


@router.put("/policies")
def put_policy(body: PolicyIn, p: Principal = Depends(require("admin")), s: Session = Depends(get_session)):
    unknown = set(body.rules) - set(DEFAULT_RULES)
    if unknown:
        raise HTTPException(422, f"unknown policy keys {sorted(unknown)}")
    pol = s.scalar(select(Policy).where(Policy.org_id == p.org_id, Policy.active.is_(True)))
    if pol is None:
        pol = Policy(org_id=p.org_id, name="default", rules={})
        s.add(pol)
    pol.rules = {**DEFAULT_RULES, **(pol.rules or {}), **body.rules}
    audit(s, p.org_id, p.email, "policy.update", "default", body.rules)
    return {"rules": pol.rules}


@router.get("/audit")
def audit_log(limit: int = Query(200, le=1000), p: Principal = Depends(require("admin")), s: Session = Depends(get_session)):
    return rows(s.scalars(select(AuditLog).where(AuditLog.org_id == p.org_id).order_by(AuditLog.id.desc()).limit(limit)))


@router.get("/events")
def events(env_id: str | None = None, after: int = 0, limit: int = Query(200, le=1000), p: Principal = Depends(current_user),
           s: Session = Depends(get_session)):
    q = select(Event).where(Event.org_id == p.org_id, Event.id > after)
    if env_id:
        q = q.where(Event.env_id == env_id)
    return rows(s.scalars(q.order_by(Event.id.desc()).limit(limit)))


@router.get("/system")
def system(request: Request, _: Principal = Depends(current_user)):
    st = request.app.state.settings
    return {"version": "0.1.0", "telemetry_backend": st.telemetry_backend,
            "database": request.app.state.db.engine.dialect.name,
            "llm": {"configured": bool(st.anthropic_api_key), "model": st.llm_model if st.anthropic_api_key else None,
                    "fallback": "deterministic playbook"},
            "real_actions_enabled": st.allow_real_actions,
            "modes": {"simulation": "available", "cloud_connected": "connectors present, untested against real accounts",
                      "hybrid": "graph overlay supported; ingestion via /telemetry/{env}/ingest"}}


@router.get("/stream")
async def stream(request: Request, env_id: str | None = None, after: int = 0, p: Principal = Depends(user_from_query_token)):
    """Server-Sent Events over the ledger. Works across processes because it tails the events table."""
    db = request.app.state.db

    async def gen():
        last = after
        if last == 0:
            with db.session() as s:
                last = s.scalar(select(Event.id).where(Event.org_id == p.org_id).order_by(Event.id.desc()).limit(1)) or 0
        idle = 0
        while not await request.is_disconnected():
            with db.session() as s:
                q = select(Event).where(Event.org_id == p.org_id, Event.id > last)
                if env_id:
                    q = q.where(Event.env_id == env_id)
                evs = list(s.scalars(q.order_by(Event.id).limit(200)))
            for e in evs:
                last = e.id
                yield f"id: {e.id}\nevent: {e.type}\ndata: {json.dumps(row(e), default=str)}\n\n"
            idle = 0 if evs else idle + 1
            if idle and idle % 15 == 0:
                yield ": keep-alive\n\n"
            await asyncio.sleep(1.0)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
