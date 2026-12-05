"""Incident engine: detection -> grouping -> investigation -> planning -> policy -> execution -> verification.

Tick-driven and deterministic for a given simulator seed, so the live runtime and the research
harness run the exact same code.

States: DETECTED -> TRIAGED -> INVESTIGATING -> DIAGNOSED -> PLANNING -> AWAITING_APPROVAL
        -> EXECUTING -> VERIFYING -> RESOLVED -> CLOSED
        (VERIFYING -> ROLLED_BACK -> PLANNING, bounded; anything -> ESCALATED)
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

import networkx as nx
import numpy as np
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from cloudragx.actions import policy as policy_mod
from cloudragx.actions.catalog import ACTIONS
from cloudragx.analyzers.base import AnomalyCandidate, PipelineConfig
from cloudragx.analyzers.detect import detect, refine_onset
from cloudragx.analyzers.early_warning import MODEL_ID as EW_MODEL
from cloudragx.analyzers.early_warning import EarlyWarning, early_warnings
from cloudragx.analyzers.forecast import MODEL_VERSION, forecast_env, trend_to_limit
from cloudragx.analyzers.rca import summarise_symptoms
from cloudragx.analyzers.slo import health_check, slo_limits, slo_status
from cloudragx.db.base import Database
from cloudragx.db.models import (
    Anomaly,
    Approval,
    Environment,
    Evidence,
    Execution,
    Hypothesis,
    Incident,
    Plan,
    PlanOption,
    Policy,
    Prediction,
    Verification,
)
from cloudragx.incidents.ledger import audit, emit
from cloudragx.investigator.runner import Budget, investigate
from cloudragx.investigator.tools import InvestigationContext
from cloudragx.lab.model import run_lab
from cloudragx.twin.service import create_branch, graph_at, take_snapshot

OPEN = ("DETECTED", "TRIAGED", "INVESTIGATING", "DIAGNOSED", "PLANNING", "AWAITING_APPROVAL", "EXECUTING",
        "VERIFYING", "ROLLED_BACK")
TERMINAL = ("RESOLVED", "CLOSED", "ESCALATED")

PLAYBOOK = {  # static first-response mapping, used when the Lab is disabled (baselines / ablation)
    "memory_leak": "restart_service", "bad_deployment": "rollback_deployment",
    "connection_exhaustion": "rollback_config", "queue_backlog": "scale_service",
    "cpu_saturation": "scale_service", "error_spike": "restart_service", "latency_regression": "scale_service",
    "cache_degradation": "restart_service", "node_network_degradation": "drain_node",
    "dependency_outage": "failover_dependency", "traffic_surge": "scale_service", "disk_exhaustion": "expand_volume",
}


@dataclass
class EngineOptions:
    detect_every: int = 3  # ticks
    forecast_every: int = 6
    settle_s: int = 60
    verify_s: int = 300
    verify_window_s: int = 60  # recent window compared with the baseline (longer for delayed metrics, e.g. CloudWatch)
    max_attempts: int = 3
    use_llm: bool = False
    api_key: str | None = None
    llm_model: str = "claude-opus-5-5"
    llm_max_steps: int = 12
    allow_real_actions: bool = False
    seed: int = 0


class IncidentEngine:
    def __init__(self, db: Database, store, org_id: str, env_id: str, cfg: PipelineConfig, actuator,
                 opts: EngineOptions | None = None):
        self.db, self.store, self.org_id, self.env_id = db, store, org_id, env_id
        self.cfg, self.actuator = cfg, actuator
        self.opts = opts or EngineOptions()
        self.tick = 0
        self.early: list[EarlyWarning] = []  # confirmed early warnings (seen on two consecutive scans)
        self._ew_streak: dict[tuple[str, str], int] = {}
        self._ew_emitted: dict[tuple[str, str], datetime] = {}  # one notification per warning per 30 min

    # ------------------------------------------------------------------ main entry
    def on_tick(self, now: datetime) -> None:
        self.tick += 1
        with self.db.session() as s:
            env = s.get(Environment, self.env_id)
            if self.tick % self.opts.detect_every == 0:
                self._detect(s, env, now)
            if self.cfg.use_forecast and self.tick % self.opts.forecast_every == 0:
                self._forecast(s, now)
            for inc in s.scalars(select(Incident).where(Incident.env_id == self.env_id, Incident.status.in_(OPEN))):
                self._advance(s, env, inc, now)
            if env is not None and env.mode != "simulated" and self.tick % self.opts.detect_every == 0:
                self._watch_escalated(s, inc_env=env, now=now)

    # ------------------------------------------------------------------ detection + grouping
    def _detect(self, s: Session, env: Environment, now: datetime) -> None:
        graph = graph_at(s, self.env_id)
        services = graph.service_nodes()
        if not services:
            return
        infra = [n for n in graph.nodes if graph.node(n).get("kind") == "k8s_node"]
        cands = detect(self.store, self.env_id, services, now, self.cfg.detectors, infra)
        if env is not None and env.mode != "simulated":
            # real systems: a demand rise at a service other services call is a consequence (recovery, retries, a
            # fix letting more requests through), not a fault; demand surges are judged at the entry points
            cands = [c for c in cands if not (c.metric == "rps" and c.method == "ratio"
                                               and graph.neighbours(c.node)["upstream"])]
        if self.cfg.use_early_warning:
            cands += self._early_warnings(s, graph, now, cands)
        active ={(a.node_key, a.metric): a for a in s.scalars(
            select(Anomaly).where(Anomaly.env_id == self.env_id, Anomaly.active.is_(True)))}
        seen = set()
        for c in cands:
            key = (c.node, c.metric)
            seen.add(key)
            row = active.get(key)
            if row is None:
                row = Anomaly(org_id=self.org_id, env_id=self.env_id, node_key=c.node, metric=c.metric, method=c.method,
                              onset=c.onset, detected_at=now, last_seen=now, score=c.score, value=c.value,
                              baseline=c.baseline, direction=c.direction, details={**c.details, "hits": 1})
                s.add(row)
                active[key] = row
            else:
                if c.onset > row.last_seen:
                    # the condition cleared between detections (e.g. a short deploy blip) and is back: new episode
                    row.details = {**c.details, "hits": 0, "previous_episode_onset": row.onset.isoformat()}
                    row.onset, row.score, row.method = c.onset, c.score, c.method
                else:
                    row.onset = min(row.onset, c.onset)
                    row.score = max(row.score, c.score)
                if row.method == "early_warning" and c.method != "early_warning":
                    # the predicted fault has now become a real alarm: keep the record that it was seen first
                    row.method = c.method
                    row.details = {**row.details, "predicted_before_alarm": True, "alarm_at": now.isoformat()}
                row.last_seen, row.value = now, c.value
                row.details = {**row.details, "hits": int(row.details.get("hits", 1)) + 1}
        for key, row in active.items():
            if key not in seen and row.last_seen < now - timedelta(seconds=90):
                row.active = False
        s.flush()

        open_incs = list(s.scalars(select(Incident).where(Incident.env_id == self.env_id, Incident.status.in_(OPEN))))
        if env.mode != "simulated":
            # in a read-only environment an escalated incident is still live (waiting for a human fix): new symptoms
            # it explains belong to it, not to a new incident
            open_incs += list(s.scalars(select(Incident).where(
                Incident.env_id == self.env_id, Incident.status == "ESCALATED", Incident.resolved_at.is_(None),
                Incident.updated_at >= now - timedelta(hours=2))))
        recent = list(s.scalars(select(Incident).where(Incident.env_id == self.env_id, Incident.status.in_(TERMINAL),
                                                       Incident.resolved_at >= now - timedelta(minutes=15))))
        ug = graph.g.to_undirected(as_view=True)
        for row in sorted(active.values(), key=lambda r: r.onset):
            if row.incident_id is not None or not row.active or int(row.details.get("hits", 1)) < 2:
                continue
            target = None
            for inc in open_incs:
                if abs((row.onset - inc.onset).total_seconds()) > 1200:
                    continue
                if inc.root_node_key and self.cfg.use_graph:
                    # once diagnosed, an incident only absorbs symptoms its root cause can explain
                    if row.node_key in graph.explained_by(inc.root_node_key, inc.fault_class):
                        target = inc
                        break
                    continue
                members = set(inc.affected or []) | {a.node_key for a in s.scalars(
                    select(Anomaly).where(Anomaly.incident_id == inc.id))}
                if any(_dist(ug, row.node_key, m) <= 3 for m in members):
                    target = inc
                    break
            if target is None:
                for inc in recent:
                    members = set(inc.affected or []) | ({inc.root_node_key} if inc.root_node_key else set())
                    if row.node_key in members and inc.resolved_at and row.onset <= inc.resolved_at + timedelta(seconds=60):
                        target = inc  # residual symptom of a recently resolved incident
                        row.details = {**row.details, "residual": True}
                        break
            if target is None:
                title = f"Anomaly on {row.node_key} ({row.metric})"
                if row.method == "early_warning":
                    eta = (row.details or {}).get("eta_s")
                    title = (f"Early warning: {row.node_key} {row.metric} heading for its limit"
                             + (f" in ~{max(1, round(eta / 60))} min" if eta is not None else ""))
                target = Incident(org_id=self.org_id, env_id=self.env_id, title=title,
                                  status="DETECTED", onset=row.onset, detected_at=now, updated_at=now, affected=[row.node_key])
                s.add(target)
                s.flush()
                open_incs.append(target)
                emit(s, self.org_id, "incident.opened", {"incident_id": target.id, "first_node": row.node_key,
                                                         "metric": row.metric,
                                                         "predicted": row.method == "early_warning"}, env_id=self.env_id,
                     incident_id=target.id, sim_time=now)
            row.incident_id = target.id
            if (target.status == "ESCALATED" and target.resolved_at is None
                    and row.node_key not in (target.affected or [])):
                # new evidence after escalation (a symptom on a service it did not cover): the earlier diagnosis may be
                # wrong, e.g. a false alarm that is now absorbing a real fault's symptoms, so investigate again
                for h in s.scalars(select(Hypothesis).where(Hypothesis.incident_id == target.id)):
                    h.status, h.rank = "superseded", h.rank + 100
                self._set(s, target, "TRIAGED", now, reason=f"new symptom on {row.node_key} after escalation; "
                                                            "re-investigating")
            if row.node_key not in (target.affected or []):
                target.affected = [*(target.affected or []), row.node_key]
            target.onset = min(target.onset, row.onset)
            emit(s, self.org_id, "anomaly.detected", {"node": row.node_key, "metric": row.metric, "score": round(row.score, 2),
                                                      "method": row.method}, env_id=self.env_id, incident_id=target.id,
                 sim_time=now)

    # ------------------------------------------------------------------ early warnings (prior-fault detection)
    def _early_warnings(self, s: Session, graph, now: datetime, cands: list[AnomalyCandidate]) -> list[AnomalyCandidate]:
        """Confirm early warnings over two consecutive scans; preventive ones enter the pipeline as anomalies."""
        # a node that already has an alarm (or belongs to an open incident) is past the early-warning stage
        busy = {c.node for c in cands} | {a.node_key for a in s.scalars(
            select(Anomaly).where(Anomaly.env_id == self.env_id, Anomaly.active.is_(True),
                                  Anomaly.method != "early_warning"))}
        for inc in s.scalars(select(Incident).where(Incident.env_id == self.env_id, Incident.status.in_(OPEN))):
            busy |= set(inc.affected or []) | ({inc.root_node_key} if inc.root_node_key else set())
        # preventive warnings keep flowing: they are the evidence of the preventive incident they opened
        ews = [w for w in early_warnings(self.store, self.env_id, graph, now) if w.preventive or w.node not in busy]
        streak = {}
        for w in ews:
            k = (w.node, w.metric)
            streak[k] = self._ew_streak.get(k, 0) + 1
            last = self._ew_emitted.get(k)
            if streak[k] == 2 and (last is None or now - last > timedelta(minutes=30) or w.preventive):
                self._ew_emitted[k] = now
                emit(s, self.org_id, "prediction.early_warning", w.to_dict(), env_id=self.env_id, sim_time=now,
                     origin="predicted")
        self._ew_streak = streak
        self.early = [w for w in ews if streak[(w.node, w.metric)] >= 2]
        alarmed = {(c.node, c.metric) for c in cands}
        return [w.to_candidate() for w in self.early if w.preventive and (w.node, w.metric) not in alarmed]

    # ------------------------------------------------------------------ forecasts
    def _forecast(self, s: Session, now: datetime) -> None:
        graph = graph_at(s, self.env_id)
        fcs = forecast_env(self.store, self.env_id, graph, now, slo=slo_limits())
        s.execute(delete(Prediction).where(Prediction.env_id == self.env_id, Prediction.predicted_at < now - timedelta(minutes=30)))
        for w in self.early:
            s.add(Prediction(org_id=self.org_id, env_id=self.env_id, node_key=w.node, metric=w.metric,
                             prediction_type="early_warning", predicted_at=now, horizon_s=900, eta_s=w.eta_s,
                             risk_score=round(w.risk, 4), limit=w.limit if w.limit is not None else 0.0, forecast=[],
                             features={"signals": w.signals, "onset": w.onset.isoformat(), "summary": w.summary(),
                                       "preventive": w.preventive, "value": w.value, "baseline": w.baseline},
                             model_id=EW_MODEL, model_version=MODEL_VERSION, uncertainty=0.0, calibrated=False))
        for f in fcs:
            s.add(Prediction(org_id=self.org_id, env_id=self.env_id, node_key=f.node, metric=f.metric,
                             prediction_type=f.prediction_type, predicted_at=now, horizon_s=f.horizon_s,
                             eta_s=f.eta_s, risk_score=round(f.risk_score, 4), limit=f.limit,
                             forecast=[list(p) for p in f.points], features=f.features, model_id=f.model_id,
                             model_version=MODEL_VERSION, uncertainty=round(f.uncertainty, 4), calibrated=False))

    # ------------------------------------------------------------------ state machine
    def _set(self, s, inc: Incident, status: str, now: datetime, **payload) -> None:
        old = inc.status
        inc.status, inc.updated_at = status, now
        emit(s, self.org_id, "incident.status_changed", {"from": old, "to": status, **payload}, env_id=self.env_id,
             incident_id=inc.id, sim_time=now)

    def _advance(self, s: Session, env: Environment, inc: Incident, now: datetime) -> None:
        st = inc.status
        if st == "DETECTED":
            self._triage(s, inc, now)
        elif st == "TRIAGED":
            if not self._has_active(s, inc) and now - inc.detected_at > timedelta(minutes=3):
                inc.resolved_at = now
                inc.summary = "Symptoms cleared without intervention before diagnosis (transient)."
                self._set(s, inc, "RESOLVED", now, reason="self-recovered")
            elif now - inc.detected_at >= timedelta(seconds=self.opts.settle_s):
                self._set(s, inc, "INVESTIGATING", now)
                self._investigate(s, inc, now)
        elif st == "DIAGNOSED":
            self._set(s, inc, "PLANNING", now)
            self._plan(s, inc, now)
            self._select_and_gate(s, env, inc, now)
        elif st in ("PLANNING", "ROLLED_BACK"):
            if st == "ROLLED_BACK":
                self._set(s, inc, "PLANNING", now)
            self._select_and_gate(s, env, inc, now)
        elif st == "AWAITING_APPROVAL":
            ap = s.scalar(select(Approval).join(PlanOption, PlanOption.id == Approval.plan_option_id)
                          .where(Approval.incident_id == inc.id, PlanOption.status == "proposed"))
            if ap is None:
                return
            if ap.status == "approved":
                self._execute(s, env, inc, s.get(PlanOption, ap.plan_option_id), now, actor=ap.decided_by or "human")
            elif ap.status == "rejected":
                s.get(PlanOption, ap.plan_option_id).status = "rejected"
                self._set(s, inc, "PLANNING", now, reason="approval rejected")
                self._select_and_gate(s, env, inc, now)
        elif st == "VERIFYING":
            ver = s.scalar(select(Verification).where(Verification.incident_id == inc.id, Verification.status == "waiting"))
            if ver and now >= ver.due_at:
                self._verify(s, env, inc, ver, now)

    def _has_active(self, s, inc) -> bool:
        return s.scalar(select(Anomaly.id).where(Anomaly.incident_id == inc.id, Anomaly.active.is_(True)).limit(1)) is not None

    def _triage(self, s, inc: Incident, now: datetime) -> None:
        graph = graph_at(s, self.env_id)
        crit = graph.criticality()
        slos = slo_status(self.store, self.env_id, now)
        breached = any(x.get("breached") for x in slos)
        top_crit = max((crit.get(n, 0.5) for n in inc.affected or []), default=0.5)
        inc.severity = "sev1" if breached and top_crit >= 0.9 else ("sev2" if breached or top_crit >= 0.9 else "sev3")
        self._set(s, inc, "TRIAGED", now, severity=inc.severity)

    # ------------------------------------------------------------------ investigation
    def _anomaly_candidates(self, s, inc) -> list[AnomalyCandidate]:
        rows = list(s.scalars(select(Anomaly).where(Anomaly.incident_id == inc.id)))
        out = []
        for r in rows:
            if r.details.get("residual"):
                continue
            onset = r.onset
            if self.cfg.use_temporal and r.metric not in ("restarts",):
                onset = refine_onset(self.store, self.env_id, r.node_key, r.metric, r.onset)
            out.append(AnomalyCandidate(r.node_key, r.metric, r.method, onset, r.score, r.value, r.baseline, r.direction))
        return out

    def _investigate(self, s, inc: Incident, now: datetime) -> None:
        graph = graph_at(s, self.env_id)
        anoms = self._anomaly_candidates(s, inc)
        symptoms = summarise_symptoms(anoms)
        ctx = InvestigationContext(s, self.store, self.org_id, self.env_id, inc.id, graph, now, inc.onset, self.cfg,
                                   anoms, symptoms)
        inv, report = investigate(ctx, use_llm=self.opts.use_llm and self.cfg.use_llm, api_key=self.opts.api_key,
                                  model=self.opts.llm_model, budget=Budget(max_steps=self.opts.llm_max_steps))
        tool_ev = list(s.scalars(select(Evidence).where(Evidence.incident_id == inc.id)))
        for rank, h in enumerate(ctx.hypotheses, start=1):
            sup_ids = []
            for ev in h.supporting:
                row = Evidence(incident_id=inc.id, kind=ev["kind"], node_key=ev.get("node"), summary=ev["summary"],
                               data=ev.get("data", {}), source="rank_root_causes", ts=now)
                s.add(row)
                s.flush()
                sup_ids.append(row.id)
            sup_ids += [e.id for e in tool_ev if e.node_key == h.node and e.kind in ("log_pattern", "trace", "metric")]
            con_ids = []
            for ev in h.contradicting:
                row = Evidence(incident_id=inc.id, kind=ev["kind"], node_key=ev.get("node"), summary=ev["summary"],
                               data=ev.get("data", {}), source="rank_root_causes", ts=now)
                s.add(row)
                s.flush()
                con_ids.append(row.id)
            s.add(Hypothesis(incident_id=inc.id, rank=rank, node_key=h.node, fault_class=h.fault_class, score=h.score,
                             components=h.components, description=h.description, supporting=sup_ids,
                             contradicting=con_ids, tests=h.tests, status="supported" if rank == 1 else "candidate"))
        top = ctx.hypotheses[0] if ctx.hypotheses else None
        inc.root_node_key = top.node if top else None
        inc.fault_class = top.fault_class if top else None
        expl = graph.explained_by(top.node, top.fault_class) if top and self.cfg.use_graph else None
        if expl is not None:
            self._split_unexplained(s, inc, expl, now)
        if ctx.blast:
            observed = [a["node"] for a in ctx.blast["affected"] if a["status"] == "observed"]
            inc.affected = sorted(set(inc.affected or []) | set(observed) | ({top.node} if top else set()))
        if expl is not None:
            inc.affected = sorted(n for n in inc.affected if n in expl)
        inc.summary = report.get("summary", "")
        inc.title = (f"{top.fault_class.replace('_', ' ').capitalize()} suspected at {top.node}" if top
                     else inc.title)
        inc.details = {**(inc.details or {}), "investigation_id": inv.id, "uncertainty": report.get("uncertainty"),
                       "blast_radius": ctx.blast, "symptom_nodes": sorted(symptoms),
                       "changes": [c.to_dict() for c in ctx.changes]}
        emit(s, self.org_id, "investigation.completed", {"investigation_id": inv.id, "top": report.get("top"),
                                                         "mode": inv.mode}, env_id=self.env_id, incident_id=inc.id,
             sim_time=now)
        if top is None:
            self._set(s, inc, "ESCALATED", now, reason="no hypothesis")
            return
        self._set(s, inc, "DIAGNOSED", now, root=top.node, fault_class=top.fault_class)

    def _watch_escalated(self, s, inc_env: Environment, now: datetime) -> None:
        """Observed environments only recommend. When a human applies a fix outside CloudRAG X, the escalated
        incident is closed as resolved once its symptoms have cleared and post-incident health checks pass; the
        change that most likely fixed it is recorded."""
        for inc in s.scalars(select(Incident).where(Incident.env_id == self.env_id, Incident.status == "ESCALATED",
                                                    Incident.resolved_at.is_(None))):
            if now - inc.updated_at < timedelta(seconds=90):
                continue
            if self._has_active(s, inc):
                live = {a.node_key for a in s.scalars(select(Anomaly).where(Anomaly.incident_id == inc.id,
                                                                            Anomaly.active.is_(True)))}
                redo = int((inc.details or {}).get("reinvestigations", 0))
                if inc.root_node_key and inc.root_node_key not in live and redo < 2:  # bounded: no loop
                    inc.details = {**(inc.details or {}), "reinvestigations": redo + 1}
                    # the suspected root's own symptoms have cleared but others persist: the diagnosis no longer
                    # fits what is happening, so investigate again with the symptoms that are still live
                    for a in s.scalars(select(Anomaly).where(Anomaly.incident_id == inc.id, Anomaly.active.is_(False))):
                        a.details = {**(a.details or {}), "residual": True}
                    # the incident now starts when its live symptoms started (a stale onset mis-times every change)
                    inc.onset = min(a.onset for a in s.scalars(select(Anomaly).where(Anomaly.incident_id == inc.id,
                                                                                     Anomaly.active.is_(True))))
                    for h in s.scalars(select(Hypothesis).where(Hypothesis.incident_id == inc.id)):
                        h.status, h.rank = "superseded", h.rank + 100
                    self._set(s, inc, "TRIAGED", now, reason=f"symptoms at suspected root {inc.root_node_key} "
                                                             "cleared while others persist; re-investigating")
                continue
            checks, ok = [], True
            for n in self._verify_nodes(inc):
                hc = health_check(self.store, self.env_id, n, now, inc.onset, window_s=self.opts.verify_window_s)
                checks += hc["checks"]
                ok &= hc["ok"]
            if not ok:
                continue
            fix = [c for c in self.store.changes(self.env_id, inc.updated_at - timedelta(minutes=5), now)
                   if c.service == inc.root_node_key]
            inc.resolved_at = now
            note = f"; most likely fix: {fix[-1].description} by {fix[-1].actor}" if fix else ""
            inc.summary = (inc.summary or "") + f" Resolved outside CloudRAG X (read-only environment){note}."
            inc.details = {**(inc.details or {}), "external_resolution": {"checks": checks,
                                                                          "change": fix[-1].to_dict() if fix else None}}
            top = s.scalar(select(Hypothesis).where(Hypothesis.incident_id == inc.id).order_by(Hypothesis.rank))
            if top and fix:
                top.status = "consistent_with_external_fix"
            self._set(s, inc, "RESOLVED", now, reason="symptoms cleared after an external change" if fix
                      else "symptoms cleared", external=True)

    def _split_unexplained(self, s, inc: Incident, expl: set[str], now: datetime) -> None:
        """Anomalies the chosen root cannot account for belong to a different, independent problem: move them to a
        new incident so each root gets its own diagnosis, fix and verification."""
        stray = [r for r in s.scalars(select(Anomaly).where(Anomaly.incident_id == inc.id))
                 if r.node_key not in expl and not (r.details or {}).get("residual")]
        if not stray:
            return
        new = Incident(org_id=self.org_id, env_id=self.env_id, status="DETECTED", onset=min(r.onset for r in stray),
                       detected_at=now, updated_at=now, affected=sorted({r.node_key for r in stray}),
                       title=f"Anomaly on {stray[0].node_key} ({stray[0].metric})",
                       details={"split_from": inc.id})
        s.add(new)
        s.flush()
        for r in stray:
            r.incident_id = new.id
        inc.affected = [n for n in (inc.affected or []) if n in expl]
        emit(s, self.org_id, "incident.split", {"from": inc.id, "to": new.id, "nodes": new.affected,
                                                "reason": f"not explained by a fault at {inc.root_node_key}"},
             env_id=self.env_id, incident_id=inc.id, sim_time=now)
        emit(s, self.org_id, "incident.opened", {"incident_id": new.id, "first_node": stray[0].node_key,
                                                 "metric": stray[0].metric, "split_from": inc.id},
             env_id=self.env_id, incident_id=new.id, sim_time=now)

    def _attribute_elsewhere(self, s, inc: Incident, checks: list[dict]) -> bool:
        """A failing check on a node that another open incident already owns is not evidence against this fix."""
        graph = graph_at(s, self.env_id)
        others = [o for o in s.scalars(select(Incident).where(Incident.env_id == self.env_id, Incident.status.in_(OPEN)))
                  if o.id != inc.id]
        for c in checks:
            if c.get("ok") or c.get("check") == "trend_to_limit" or c["node"] == inc.root_node_key:
                continue
            for o in others:
                owned = (graph.explained_by(o.root_node_key, o.fault_class) if o.root_node_key
                         else set(o.affected or []))
                if c["node"] in owned:
                    c["ok"], c["attributed_to"] = True, o.id
                    break
        return all(c.get("ok") for c in checks)

    # ------------------------------------------------------------------ planning
    def _plan(self, s, inc: Incident, now: datetime) -> None:
        graph = graph_at(s, self.env_id)
        latest = self.store.latest(self.env_id)
        snap = take_snapshot(s, self.org_id, self.env_id, now, latest, f"incident {inc.id} planning")
        top = s.scalar(select(Hypothesis).where(Hypothesis.incident_id == inc.id).order_by(Hypothesis.rank))
        changes = [c for c in self.store.changes(self.env_id, inc.onset - timedelta(minutes=30), now)]
        plan = Plan(incident_id=inc.id, hypothesis_id=top.id)
        s.add(plan)
        s.flush()
        if self.cfg.use_lab:
            lab = run_lab(self.store, self.env_id, graph, top.node_key, top.fault_class, top.score, changes, inc.onset,
                          now, seed=self.opts.seed)
            plan.assumptions = lab["assumptions"]
            plan.model_fit = {"fits": lab["model_fit"], "current_deficit": lab["current_deficit"]}
            for rank, o in enumerate(lab["options"], start=1):
                br = create_branch(s, snap, o.ops, f"lab option {rank} for incident {inc.id}")
                s.add(PlanOption(plan_id=plan.id, rank=rank, action=o.action, branch_id=br.id,
                                 expected={"improvement": o.expected_improvement, "interval": list(o.interval),
                                           "time_to_recover_s": o.time_to_recover_s, "durable": o.durable,
                                           "rationale": o.rationale, "curve": o.curve, "origin": "predicted"},
                                 utility=o.utility, risk=o.risk, cost_delta_per_hour=o.cost_delta_per_hour,
                                 reversible=o.reversible, level=ACTIONS[o.action["id"]]["level"]))
        else:
            aid = PLAYBOOK.get(top.fault_class, "restart_service")
            node = top.node_key
            if graph.node(node).get("kind") == "message_queue":
                node = next((a for a in graph.neighbours(node)["upstream"] if graph.node(a).get("kind") == "worker"), node)
            params = {"node": node} if aid == "drain_node" else {"service": node}
            if aid == "scale_service":
                params["replicas"] = int(graph.node(node).get("attrs", {}).get("replicas", 1) or 1) * 2
            spec = ACTIONS[aid]
            s.add(PlanOption(plan_id=plan.id, rank=1, action={"id": aid, "params": params}, expected={"note": "playbook (no Lab)"},
                             utility=0.5, risk=spec["risk"], reversible=spec["reversible"], level=spec["level"]))
        s.flush()
        emit(s, self.org_id, "plan.created", {"plan_id": plan.id, "lab": self.cfg.use_lab}, env_id=self.env_id,
             incident_id=inc.id, sim_time=now)

    def _select_and_gate(self, s, env: Environment, inc: Incident, now: datetime) -> None:
        plan = s.scalar(select(Plan).where(Plan.incident_id == inc.id).order_by(Plan.created_at.desc()))
        if plan is None:
            self._set(s, inc, "ESCALATED", now, reason="no plan")
            return
        opts = list(s.scalars(select(PlanOption).where(PlanOption.plan_id == plan.id, PlanOption.status == "proposed")
                              .order_by(PlanOption.rank)))
        opts = [o for o in opts if o.expected.get("improvement", 1.0) >= 0.25 and o.utility > 0]
        supports = getattr(self.actuator, "supports", None)
        if supports is not None:  # never ask a human to approve something this actuator cannot do
            for o in opts:
                if not supports(o.action):
                    o.status = "unsupported"
            opts = [o for o in opts if o.status == "proposed"]
        if not opts or inc.attempts >= self.opts.max_attempts:
            self._set(s, inc, "ESCALATED", now, reason="no remaining option with expected benefit" if not opts
                      else "attempt budget exhausted")
            return
        opt = opts[0]
        graph = graph_at(s, self.env_id)
        p_ = opt.action["params"]
        target = p_.get("service") or p_.get("node") or (p_.get("services") or ["gateway"])[0]
        crit = graph.criticality().get(target, 0.5)
        n_exec = len(list(s.scalars(select(Execution.id).where(Execution.incident_id == inc.id))))
        pol_row = s.scalar(select(Policy).where(Policy.org_id == self.org_id, Policy.active.is_(True)))
        decision = policy_mod.evaluate(opt.action, risk=opt.risk, env_mode=env.mode, mutability=env.mutability,
                                       auto_remediate=env.auto_remediate, criticality=crit, executions_so_far=n_exec,
                                       allow_real_actions=self.opts.allow_real_actions,
                                       rules=pol_row.rules if pol_row else None)
        opt.policy = decision
        plan.status = "selected"
        emit(s, self.org_id, "policy.evaluated", {"option_id": opt.id, "action": opt.action, **decision},
             env_id=self.env_id, incident_id=inc.id, sim_time=now)
        if decision["decision"] == "deny":
            opt.status = "denied"
            inc.details = {**(inc.details or {}), "recommendation": opt.action, "policy": decision}
            self._set(s, inc, "ESCALATED", now, reason="; ".join(decision["reasons"]))
        elif decision["decision"] == "require_approval":
            s.add(Approval(org_id=self.org_id, incident_id=inc.id, plan_option_id=opt.id, level=decision["level"],
                           requested_at=now))
            self._set(s, inc, "AWAITING_APPROVAL", now, option_id=opt.id, level=decision["level"])
            emit(s, self.org_id, "approval.requested", {"option_id": opt.id, "action": opt.action, "level": decision["level"]},
                 env_id=self.env_id, incident_id=inc.id, sim_time=now)
        else:
            self._execute(s, env, inc, opt, now, actor="policy:L3")

    # ------------------------------------------------------------------ execution + verification
    def _execute(self, s, env, inc: Incident, opt: PlanOption, now: datetime, actor: str) -> None:
        self._set(s, inc, "EXECUTING", now, option_id=opt.id)
        key = f"{inc.id}:{opt.id}:remediation"
        if s.scalar(select(Execution).where(Execution.idempotency_key == key)) is not None:
            return  # idempotent: already executed
        ex = Execution(org_id=self.org_id, incident_id=inc.id, plan_option_id=opt.id, action=opt.action,
                       actuator=self.actuator.name, idempotency_key=key, started_at=now)
        s.add(ex)
        res = self.actuator.apply(opt.action)
        ex.finished_at = now
        ex.result = {"message": res.get("message")}
        ex.pre_state = res.get("pre_state", {})
        ex.inverse_action = res.get("inverse")
        ex.status = "succeeded" if res.get("ok") else "failed"
        opt.status = "executed" if res.get("ok") else "failed"
        inc.attempts += 1
        audit(s, self.org_id, actor, "remediation.execute", f"incident:{inc.id}", {"action": opt.action, "ok": res.get("ok")})
        emit(s, self.org_id, f"execution.{ex.status}", {"action": opt.action, "message": res.get("message"), "actor": actor},
             env_id=self.env_id, incident_id=inc.id, actor=actor, sim_time=now)
        s.flush()
        if not res.get("ok"):
            ex.error = res.get("message")
            self._set(s, inc, "PLANNING", now, reason=f"execution failed: {res.get('message')}")
            return
        nodes = self._verify_nodes(inc)
        before = {n: self.store.latest(self.env_id).get(n, {}) for n in nodes}
        s.add(Verification(execution_id=ex.id, incident_id=inc.id, started_at=now,
                           due_at=now + timedelta(seconds=self.opts.verify_s), before=before))
        self._set(s, inc, "VERIFYING", now, execution_id=ex.id)

    def _falling(self, node: str, metric: str, now: datetime) -> bool | None:
        ts, v = self.store.series(self.env_id, node, metric, now - timedelta(minutes=3), now)
        if len(v) < 6:
            return None
        return float(np.polyfit(ts - ts[0], v, 1)[0]) < 0

    def _recovering(self, inc, failed: list[dict], now: datetime) -> bool:
        graph = None
        for c in failed:
            if c.get("check") == "trend_to_limit":
                return False
            if self._falling(c["node"], c["metric"], now):
                continue
            if c["metric"] in ("saturation", "p95_ms", "cpu"):
                # consumers run flat out (busy, slow) while they work off a backlog: that is recovery, not a failed fix
                if graph is None:
                    with self.db.session() as s2:
                        graph = graph_at(s2, self.env_id)
                if graph.node(c["node"]).get("kind") == "worker" and any(
                        graph.node(q).get("kind") == "message_queue" and self._falling(q, "queue_depth", now)
                        for q in graph.neighbours(c["node"])["downstream"]):
                    continue
            return False
        return True

    @property
    def _kinds(self) -> dict[str, str]:
        with self.db.session() as s:
            gv = graph_at(s, self.env_id)
        return {n: gv.node(n).get("kind", "") for n in gv.nodes}

    def _verify_nodes(self, inc) -> list[str]:
        # a drained node stays broken by design; verify the workloads it hosted, not the node itself
        nodes = [inc.root_node_key] if inc.root_node_key and inc.fault_class != "node_network_degradation" else []
        with self.db.session() as s2:
            gv = graph_at(s2, self.env_id)
        kinds = {n: gv.node(n).get("kind", "") for n in gv.nodes}
        expl = (gv.explained_by(inc.root_node_key, inc.fault_class)
                if inc.root_node_key and self.cfg.use_graph else None)
        nodes += [n for n in (inc.affected or []) if n not in nodes and kinds.get(n) != "k8s_node"
                  and (expl is None or n in expl)]
        if "gateway" not in nodes:
            nodes.append("gateway")
        return nodes[:8]

    def _verify(self, s, env, inc: Incident, ver: Verification, now: datetime) -> None:
        checks, ok = [], True
        for n in self._verify_nodes(inc):
            hc = health_check(self.store, self.env_id, n, now, inc.onset, window_s=self.opts.verify_window_s)
            checks += hc["checks"]
            ok &= hc["ok"]
        # regression risk: a resource still trending toward exhaustion on the root fails verification
        if inc.root_node_key:
            graph = graph_at(s, self.env_id)
            from cloudragx.analyzers.forecast import resource_limits

            for metric in ("memory", "queue_depth", "db_connections", "disk"):
                lim = resource_limits(graph.node(inc.root_node_key), metric)
                if lim is None:
                    continue
                ts, v = self.store.series(self.env_id, inc.root_node_key, metric, now - timedelta(minutes=4), now)
                f = trend_to_limit(ts, v, lim, 1800, inc.root_node_key, metric) if len(v) else None
                if f and f.risk_score > 0.5:
                    ok = False
                    checks.append({"node": inc.root_node_key, "metric": metric, "check": "trend_to_limit",
                                   "risk_30m": round(f.risk_score, 3), "eta_s": f.eta_s, "ok": False})
        if not ok and self.cfg.use_graph:
            ok = self._attribute_elsewhere(s, inc, checks)
        failed = [c for c in checks if not c.get("ok")]
        if failed and not ver.after.get("_extended") and self._recovering(inc, failed, now):
            # symptoms still above baseline but trending back (e.g. a queue draining): extend once
            ver.due_at = now + timedelta(seconds=self.opts.verify_s)
            ver.after = {"_extended": True, "checks_at_first_due": checks}
            emit(s, self.org_id, "verification.extended", {"failed_checks": failed}, env_id=self.env_id,
                 incident_id=inc.id, sim_time=now)
            return
        ver.checks, ver.finished_at = checks, now
        ver.after = {n: self.store.latest(self.env_id).get(n, {}) for n in self._verify_nodes(inc)}
        ver.status = "passed" if ok else "failed"
        emit(s, self.org_id, f"verification.{ver.status}", {"failed_checks": [c for c in checks if not c.get("ok")]},
             env_id=self.env_id, incident_id=inc.id, sim_time=now)
        if ok:
            inc.resolved_at = now
            for a in s.scalars(select(Anomaly).where(Anomaly.incident_id == inc.id, Anomaly.active.is_(True))):
                a.details = {**(a.details or {}), "residual": True}
            top = s.scalar(select(Hypothesis).where(Hypothesis.incident_id == inc.id).order_by(Hypothesis.rank))
            if top:
                top.status = "confirmed_by_intervention"
            self._set(s, inc, "RESOLVED", now, reason="post-action health and SLO checks passed")
            return
        ex = s.get(Execution, ver.execution_id)
        opt = s.get(PlanOption, ex.plan_option_id) if ex.plan_option_id else None
        if opt:
            opt.status = "verified_failed"
        rules = {**policy_mod.DEFAULT_RULES}
        if ex.inverse_action and rules["auto_rollback_on_failed_verification"]:
            rb_key = f"{inc.id}:{ex.id}:rollback"
            if s.scalar(select(Execution).where(Execution.idempotency_key == rb_key)) is None:
                res = self.actuator.apply(ex.inverse_action)
                s.add(Execution(org_id=self.org_id, incident_id=inc.id, plan_option_id=ex.plan_option_id, kind="rollback",
                                action=ex.inverse_action, actuator=self.actuator.name, idempotency_key=rb_key,
                                started_at=now, finished_at=now, status="succeeded" if res.get("ok") else "failed",
                                result={"message": res.get("message")}))
                audit(s, self.org_id, "policy:auto-rollback", "remediation.rollback", f"incident:{inc.id}",
                      {"action": ex.inverse_action, "ok": res.get("ok")})
            self._set(s, inc, "ROLLED_BACK", now, reason="verification failed; inverse action applied")
        else:
            self._set(s, inc, "PLANNING", now, reason="verification failed; action has no inverse")
        if inc.attempts >= self.opts.max_attempts:
            self._set(s, inc, "ESCALATED", now, reason="verification failed and attempt budget exhausted")


def _dist(ug, a: str, b: str) -> float:
    if a == b:
        return 0
    try:
        return nx.shortest_path_length(ug, a, b)
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        return math.inf
