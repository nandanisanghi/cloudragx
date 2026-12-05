"""Incidents, investigations, root cause, blast radius, Lab simulations, approvals, remediation, recovery."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cloudragx.actions.catalog import ACTIONS
from cloudragx.analyzers.blast import blast_radius
from cloudragx.api.deps import Principal, current_user, env_now, get_env, get_session, require
from cloudragx.api.serialize import page, row, rows
from cloudragx.core.ids import utcnow
from cloudragx.db.models import (
    Anomaly,
    Approval,
    Environment,
    Event,
    Evidence,
    Execution,
    Hypothesis,
    Incident,
    Investigation,
    InvestigationStep,
    Plan,
    PlanOption,
    Verification,
)
from cloudragx.incidents.ledger import audit, emit
from cloudragx.knowledge.search import ingest
from cloudragx.lab.model import run_lab
from cloudragx.twin.service import graph_at

router = APIRouter(tags=["incidents"])


def get_incident(s: Session, p: Principal, incident_id: str) -> Incident:
    inc = s.get(Incident, incident_id)
    if inc is None or inc.org_id != p.org_id:
        raise HTTPException(404, "incident not found")
    return inc


@router.get("/incidents")
def list_incidents(env_id: str | None = None, status: str | None = None, limit: int = Query(50, le=200), offset: int = 0,
                   p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    q = select(Incident).where(Incident.org_id == p.org_id)
    if env_id:
        q = q.where(Incident.env_id == env_id)
    if status == "open":
        q = q.where(Incident.status.notin_(("RESOLVED", "CLOSED")))
    elif status:
        q = q.where(Incident.status == status)
    total = s.scalar(select(func.count()).select_from(q.subquery()))
    items = rows(s.scalars(q.order_by(Incident.detected_at.desc()).limit(limit).offset(offset)), exclude=("details",))
    return page(items, total, limit, offset)


@router.get("/incidents/{incident_id}")
def incident_detail(incident_id: str, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    inc = get_incident(s, p, incident_id)
    plan = s.scalar(select(Plan).where(Plan.incident_id == inc.id).order_by(Plan.created_at.desc()))
    inv = s.scalar(select(Investigation).where(Investigation.incident_id == inc.id).order_by(Investigation.started_at.desc()))
    return {
        "incident": row(inc),
        "anomalies": rows(s.scalars(select(Anomaly).where(Anomaly.incident_id == inc.id).order_by(Anomaly.onset))),
        "hypotheses": rows(s.scalars(select(Hypothesis).where(Hypothesis.incident_id == inc.id).order_by(Hypothesis.rank))),
        "evidence": rows(s.scalars(select(Evidence).where(Evidence.incident_id == inc.id).order_by(Evidence.ts))),
        "timeline": rows(s.scalars(select(Event).where(Event.incident_id == inc.id).order_by(Event.id))),
        "investigation": row(inv) if inv else None,
        "steps": rows(s.scalars(select(InvestigationStep).where(InvestigationStep.investigation_id == inv.id)
                                .order_by(InvestigationStep.seq))) if inv else [],
        "plan": row(plan) if plan else None,
        "options": rows(s.scalars(select(PlanOption).where(PlanOption.plan_id == plan.id).order_by(PlanOption.rank))) if plan else [],
        "approvals": rows(s.scalars(select(Approval).where(Approval.incident_id == inc.id).order_by(Approval.requested_at))),
        "executions": rows(s.scalars(select(Execution).where(Execution.incident_id == inc.id).order_by(Execution.started_at))),
        "verifications": rows(s.scalars(select(Verification).where(Verification.incident_id == inc.id)
                                        .order_by(Verification.started_at))),
    }


class CloseIn(BaseModel):
    confirmed_root: str
    confirmed_fault_class: str
    notes: str = Field("", max_length=4000)


@router.post("/incidents/{incident_id}/close")
def close_incident(incident_id: str, body: CloseIn, request: Request, p: Principal = Depends(require("responder")),
                   s: Session = Depends(get_session)):
    """Human confirmation of the root cause. Feeds evaluation and becomes a searchable incident report."""
    inc = get_incident(s, p, incident_id)
    if inc.status not in ("RESOLVED", "ESCALATED"):
        raise HTTPException(409, f"incident is {inc.status}; only RESOLVED or ESCALATED incidents can be closed")
    inc.confirmed_root_key, inc.confirmed_fault_class = body.confirmed_root, body.confirmed_fault_class
    inc.closed_at, inc.status = utcnow(), "CLOSED"
    for h in s.scalars(select(Hypothesis).where(Hypothesis.incident_id == inc.id)):
        h.status = "confirmed" if (h.node_key, h.fault_class) == (body.confirmed_root, body.confirmed_fault_class) else (
            "rejected" if h.rank == 1 else h.status)
    actions = [e.action for e in s.scalars(select(Execution).where(Execution.incident_id == inc.id))]
    report = (f"# Incident report: {inc.title}\n\n## Summary\n{inc.summary}\n\n## Confirmed cause\n"
              f"{body.confirmed_fault_class.replace('_', ' ')} at {body.confirmed_root}. Predicted: {inc.fault_class} at "
              f"{inc.root_node_key}.\n\n## Actions\n" + "\n".join(f"- {a['id']} {a['params']}" for a in actions) +
              f"\n\n## Notes\n{body.notes or '-'}\n")
    ingest(s, p.org_id, f"Incident {inc.id[:8]}: {inc.title}", report, kind="incident_report", source=f"incident:{inc.id}")
    emit(s, p.org_id, "incident.status_changed", {"from": "RESOLVED", "to": "CLOSED", "confirmed_root": body.confirmed_root,
                                                  "correct": inc.root_node_key == body.confirmed_root},
         env_id=inc.env_id, incident_id=inc.id, actor=p.email)
    audit(s, p.org_id, p.email, "incident.close", inc.id, body.model_dump())
    return row(inc)


@router.get("/investigations/{investigation_id}")
def investigation(investigation_id: str, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    inv = s.get(Investigation, investigation_id)
    if inv is None:
        raise HTTPException(404, "investigation not found")
    get_incident(s, p, inv.incident_id)
    return {"investigation": row(inv), "steps": rows(s.scalars(select(InvestigationStep).where(
        InvestigationStep.investigation_id == inv.id).order_by(InvestigationStep.seq)))}


@router.get("/root-cause/{incident_id}")
def root_cause(incident_id: str, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    inc = get_incident(s, p, incident_id)
    hyps = list(s.scalars(select(Hypothesis).where(Hypothesis.incident_id == inc.id).order_by(Hypothesis.rank)))
    ev = {e.id: row(e) for e in s.scalars(select(Evidence).where(Evidence.incident_id == inc.id))}
    return [{**row(h), "supporting_evidence": [ev[i] for i in h.supporting if i in ev],
             "contradicting_evidence": [ev[i] for i in h.contradicting if i in ev]} for h in hyps]


@router.get("/blast-radius/{env_id}")
def blast(env_id: str, node: str, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    gv = graph_at(s, env.id)
    if node not in gv.g:
        raise HTTPException(404, "node not in twin")
    anomalous = {a.node_key: a.onset for a in s.scalars(select(Anomaly).where(Anomaly.env_id == env.id, Anomaly.active.is_(True)))}
    return blast_radius(gv, node, anomalous)


class LabIn(BaseModel):
    node: str | None = None
    fault_class: str | None = None


@router.post("/simulations/{incident_id}")
def run_simulation(incident_id: str, body: LabIn, request: Request, p: Principal = Depends(current_user),
                   s: Session = Depends(get_session)):
    """Re-run the recovery Lab for an incident now (read-only; results are predictions)."""
    inc = get_incident(s, p, incident_id)
    env = s.get(Environment, inc.env_id)
    node = body.node or inc.root_node_key
    fc = body.fault_class or inc.fault_class
    if not node or not fc:
        raise HTTPException(409, "incident has no diagnosis yet; pass node and fault_class")
    now = env_now(request, env)
    store = request.app.state.store
    changes = [c for c in store.changes(env.id, inc.onset - timedelta(minutes=30), now)]
    top = s.scalar(select(Hypothesis).where(Hypothesis.incident_id == inc.id, Hypothesis.node_key == node))
    lab = run_lab(store, env.id, graph_at(s, env.id), node, fc, top.score if top else 0.3, changes, inc.onset, now)
    return {"node": node, "fault_class": fc, "at": now.isoformat(), "origin": "predicted",
            "assumptions": lab["assumptions"], "current_deficit": lab["current_deficit"], "model_fit": lab["model_fit"],
            "options": [{"action": o.action, "expected_improvement": o.expected_improvement, "interval": o.interval,
                         "time_to_recover_s": o.time_to_recover_s, "durable": o.durable, "risk": o.risk,
                         "cost_delta_per_hour": o.cost_delta_per_hour, "reversible": o.reversible, "utility": o.utility,
                         "rationale": o.rationale, "curve": o.curve} for o in lab["options"]]}


# ---------------------------------------------------------------------------- approvals / remediation / recovery
@router.get("/approvals")
def approvals(status: str | None = "pending", p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    q = select(Approval).where(Approval.org_id == p.org_id)
    if status:
        q = q.where(Approval.status == status)
    out = []
    for a in s.scalars(q.order_by(Approval.requested_at.desc()).limit(100)):
        opt = s.get(PlanOption, a.plan_option_id)
        inc = s.get(Incident, a.incident_id)
        out.append({**row(a), "option": row(opt), "incident": {"id": inc.id, "env_id": inc.env_id, "title": inc.title, "status": inc.status}})
    return out


class DecisionIn(BaseModel):
    reason: str = Field("", max_length=2000)


@router.post("/approvals/{approval_id}/{decision}")
def decide(approval_id: str, decision: str, body: DecisionIn, p: Principal = Depends(require("responder")),
           s: Session = Depends(get_session)):
    if decision not in ("approve", "reject"):
        raise HTTPException(404, "decision must be approve or reject")
    a = s.get(Approval, approval_id)
    if a is None or a.org_id != p.org_id:
        raise HTTPException(404, "approval not found")
    if a.status != "pending":
        raise HTTPException(409, f"approval already {a.status}")
    if a.level >= 4 and p.role != "admin":
        raise HTTPException(403, "L4 actions require an admin approver")
    a.status = "approved" if decision == "approve" else "rejected"
    a.decided_at, a.decided_by, a.reason = utcnow(), p.email, body.reason
    audit(s, p.org_id, p.email, f"approval.{a.status}", a.id, {"option": a.plan_option_id, "reason": body.reason})
    emit(s, p.org_id, f"approval.{a.status}", {"approval_id": a.id}, incident_id=a.incident_id, actor=p.email,
         env_id=s.get(Incident, a.incident_id).env_id)
    return row(a)


@router.get("/remediation/catalog")
def catalog(_: Principal = Depends(current_user)):
    return ACTIONS


@router.get("/remediation/executions")
def executions(env_id: str | None = None, limit: int = Query(100, le=500), p: Principal = Depends(current_user),
               s: Session = Depends(get_session)):
    q = select(Execution).where(Execution.org_id == p.org_id)
    if env_id:
        q = q.join(Incident, Incident.id == Execution.incident_id).where(Incident.env_id == env_id)
    return rows(s.scalars(q.order_by(Execution.started_at.desc()).limit(limit)))


@router.get("/recovery/verifications")
def verifications(incident_id: str, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    get_incident(s, p, incident_id)
    return rows(s.scalars(select(Verification).where(Verification.incident_id == incident_id).order_by(Verification.started_at)))
