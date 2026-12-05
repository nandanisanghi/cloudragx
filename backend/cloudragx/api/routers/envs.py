"""Environments, scenario controls, digital twin and telemetry endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from cloudragx.actions.actuators import DisabledActuator
from cloudragx.analyzers.base import PipelineConfig
from cloudragx.analyzers.blast import blast_radius
from cloudragx.analyzers.slo import service_health
from cloudragx.api.deps import Principal, current_user, env_now, get_env, get_session, require
from cloudragx.api.serialize import row, rows
from cloudragx.core.ids import as_utc
from cloudragx.db.models import Anomaly, Connection, Environment, Incident, Snapshot, SyncRun
from cloudragx.incidents.engine import OPEN, EngineOptions
from cloudragx.incidents.ledger import audit, emit
from cloudragx.runtime.env_runtime import EnvRuntime
from cloudragx.runtime.observed_runtime import ObservedRuntime
from cloudragx.simulator.scenarios import SCENARIOS, scenario_public
from cloudragx.telemetry.schema import ChangeEvent, LogRecord, MetricPoint
from cloudragx.twin.service import graph_at, node_history

router = APIRouter(tags=["environments", "digital-twin", "telemetry"])


# ---------------------------------------------------------------------------- scenarios + environments
@router.get("/scenarios")
def list_scenarios(_: Principal = Depends(current_user)):
    return [scenario_public(s) for s in SCENARIOS.values()]


class KubeIn(BaseModel):
    """Read-only Kubernetes connection. ``kubeconfig`` is a path on the API host (not uploaded, not stored in the DB
    as content); use a read-only identity such as deploy/kind/rbac-reader.yaml."""

    kubeconfig: str | None = None
    context: str | None = None
    namespaces: list[str] = Field(default_factory=lambda: ["default"], min_length=1, max_length=20)
    interval_s: float = Field(10.0, ge=5.0, le=120.0)


class AwsIn(BaseModel):
    """Read-only AWS connection. Credentials come from the API host's standard AWS chain; ``profile`` picks a named
    profile. Nothing secret is sent or stored. Use the IAM policy in docs/aws.md."""

    region: str = Field(pattern=r"^[a-z]{2}(-gov)?-[a-z]+-\d$")
    profile: str | None = Field(None, max_length=128, pattern=r"^[\w.+=@-]+$")
    interval_s: float = Field(60.0, ge=60.0, le=900.0)
    max_metrics: int = Field(200, ge=1, le=2000)
    # separate profile used only to apply approved fixes; never the read-only profile (see docs/aws-remediation.md)
    actions_profile: str | None = Field(None, max_length=128, pattern=r"^[\w.+=@-]+$")
    # optional path (on the API host) to a terraform.tfstate or `terraform show -json` file: adds declared edges and
    # drift; read-only, values other than names and sizes are not kept
    terraform_state: str | None = Field(None, max_length=1024)


class AzureIn(BaseModel):
    """Read-only Azure connection (Reader + Monitoring Reader). Credentials come from the API host's
    DefaultAzureCredential (``az login``, managed identity); nothing secret is sent or stored."""

    subscription_id: str = Field(pattern=r"^[0-9a-fA-F-]{36}$")
    resource_groups: list[str] = Field(default_factory=list, max_length=20)
    interval_s: float = Field(60.0, ge=60.0, le=900.0)
    max_metrics: int = Field(200, ge=1, le=2000)


class GcpIn(BaseModel):
    """Read-only Google Cloud connection (Cloud Asset Viewer + Monitoring Viewer + Logs Viewer). Credentials come from
    the API host's Application Default Credentials; nothing secret is sent or stored."""

    project_id: str = Field(pattern=r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
    interval_s: float = Field(60.0, ge=60.0, le=900.0)
    max_metrics: int = Field(200, ge=1, le=2000)


class LinkIn(BaseModel):
    src: str = Field(min_length=1, max_length=200)
    dst: str = Field(min_length=1, max_length=200)
    kind: Literal["calls", "publishes_to", "consumes_from", "depends_on"] = "calls"


class EnvIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    mode: str = Field("simulated", pattern="^(simulated|observed)$")
    scenario_id: str = "bad-deployment"
    seed: int = 7
    auto_remediate: bool = False
    start: bool = True
    kubernetes: KubeIn | None = None
    aws: AwsIn | None = None
    azure: AzureIn | None = None
    gcp: GcpIn | None = None
    # multi-cloud only: dependencies no connector can see (cross-cloud calls without a shared host name or tag)
    links: list[LinkIn] = Field(default_factory=list, max_length=200)


CLOUDS = ("aws", "azure", "gcp")


def _cloud_member(cloud: str, a: dict):
    if cloud == "aws":
        from cloudragx.connectors.aws import AwsConnector, LiveAwsSource

        return AwsConnector(LiveAwsSource(a["region"], a.get("profile")), a["region"], a.get("max_metrics", 200),
                            terraform_state=a.get("terraform_state"))
    if cloud == "azure":
        from cloudragx.connectors.azure import AzureConnector, LiveAzureSource

        return AzureConnector(LiveAzureSource(a["subscription_id"], a.get("resource_groups")), a["subscription_id"],
                              a.get("resource_groups"), a.get("max_metrics", 200))
    from cloudragx.connectors.gcp import GcpConnector, LiveGcpSource

    return GcpConnector(LiveGcpSource(a["project_id"]), a["project_id"], a.get("max_metrics", 200))


HINT = {"aws": "profile/region", "azure": "subscription (az login?)", "gcp": "project (gcloud auth application-default login?)"}


def _connector(env: Environment):
    cfg = env.config or {}
    clouds = [c for c in CLOUDS if c in cfg]
    if clouds:
        members = {}
        for c in clouds:
            try:
                members[c] = _cloud_member(c, cfg[c])
                members[c].discover()
            except Exception as e:  # credentials never echoed; type (and our own install hint) only
                hint = str(e) if isinstance(e, RuntimeError) and "SDK not installed" in str(e) else type(e).__name__
                raise HTTPException(422, f"cannot read {c.upper()} with this {HINT[c]} ({hint})") from e
        interval = max(float(cfg[c].get("interval_s", 60.0)) for c in clouds)
        if len(members) == 1 and not cfg.get("links"):
            return members[clouds[0]], interval
        from cloudragx.connectors.multicloud import MultiCloudConnector

        mc = MultiCloudConnector(members, cfg.get("links"))
        mc.discover()  # joins the clouds now so the summary (cross-cloud edges) is right from the start
        return mc, interval
    from cloudragx.connectors.kubernetes import KubernetesConnector, LiveKubeSource

    k = cfg.get("kubernetes") or {}
    try:
        src = LiveKubeSource(kubeconfig=k.get("kubeconfig"), context=k.get("context"))
        conn = KubernetesConnector(src, k.get("namespaces") or ["default"])
        conn.discover()
    except Exception as e:  # never echo file contents; type + short message only
        raise HTTPException(422, f"cannot reach the cluster with this kubeconfig/context ({type(e).__name__})") from e
    return conn, float(k.get("interval_s", 10.0))


def _actuator(app, env: Environment, conn):
    """The AWS actuator only when every lock is open; otherwise recommendations only."""
    st = app.state.settings
    a = (env.config or {}).get("aws")
    if not a or env.mutability != "mutable" or not st.allow_real_actions or not a.get("actions_profile"):
        return DisabledActuator()
    import boto3

    from cloudragx.actions.aws_actuator import AwsActuator

    # multi-cloud: approved fixes run on the AWS resources only (their keys are never renamed); Azure and GCP
    # resources stay recommendation-only, and the engine marks their options "unsupported"
    aws_conn = getattr(conn, "members", {}).get("aws", conn)
    return AwsActuator(boto3.Session(profile_name=a["actions_profile"], region_name=a["region"]), aws_conn,
                       app.state.store, env.id, enabled=True)


def make_observed(app, env: Environment) -> ObservedRuntime:
    st = app.state.settings
    conn, interval = _connector(env)
    cfg = PipelineConfig.from_dict({**PipelineConfig("live").to_dict(), "use_llm": bool(st.anthropic_api_key),
                                    "use_early_warning": st.early_warning})
    opts = EngineOptions(use_llm=bool(st.anthropic_api_key), api_key=st.anthropic_api_key, llm_model=st.llm_model,
                         llm_max_steps=st.llm_max_steps, allow_real_actions=st.allow_real_actions, seed=env.seed,
                         detect_every=1 if interval >= 30 else 3,  # slow collectors: detect on every collection
                         # cloud metrics (CloudWatch, Azure Monitor, Cloud Monitoring) publish minutes late: verify
                         # after 10 min over the last 5 min of data
                         **({"verify_s": 600, "verify_window_s": 300}
                            if any(c in (env.config or {}) for c in CLOUDS) else {}))
    rt = ObservedRuntime(app.state.db, app.state.store, env.org_id, env.id, conn, cfg, opts, interval,
                         actuator=_actuator(app, env, conn))
    app.state.runtimes.add(rt)
    return rt


def make_runtime(request: Request, env: Environment) -> EnvRuntime | ObservedRuntime:
    if env.mode == "observed":
        return make_observed(request.app, env)
    st = request.app.state.settings
    cfg = PipelineConfig.from_dict({**PipelineConfig("live").to_dict(), "use_llm": bool(st.anthropic_api_key),
                                    "use_early_warning": st.early_warning,
                                    **(env.config.get("pipeline", {}) if env.config else {})})
    opts = EngineOptions(use_llm=bool(st.anthropic_api_key), api_key=st.anthropic_api_key, llm_model=st.llm_model,
                         llm_max_steps=st.llm_max_steps, allow_real_actions=st.allow_real_actions, seed=env.seed)
    rt = EnvRuntime(request.app.state.db, request.app.state.store, env.org_id, env.id, env.scenario_id, env.seed, cfg,
                    opts, st.sim_ticks_per_second)
    request.app.state.runtimes.add(rt)
    return rt


def runtime_for(request: Request, env: Environment) -> EnvRuntime:
    rt = request.app.state.runtimes.get(env.id)
    if rt is None:
        rt = make_runtime(request, env)
    return rt


def env_summary(request: Request, env: Environment) -> dict:
    d = row(env)
    cfg = dict(env.config or {})
    d["otlp_ingest_configured"] = bool(cfg.pop("otlp_key_sha256", None))
    if "aws" in cfg:  # host file paths are not for the browser
        cfg["aws"] = {k: v for k, v in cfg["aws"].items() if k != "terraform_state"} | (
            {"terraform": True} if cfg["aws"].get("terraform_state") else {})
    if "kubernetes" in cfg:  # the kubeconfig path is host detail, not for the browser
        cfg["kubernetes"] = {k: v for k, v in cfg["kubernetes"].items() if k != "kubeconfig"}
    d["config"] = cfg
    rt = request.app.state.runtimes.get(env.id)
    d["running"] = bool(rt and rt.running)
    d["tick"] = (rt.sim.tick if isinstance(rt, EnvRuntime) else rt.tick) if rt else None
    if isinstance(rt, ObservedRuntime):
        d["last_error"] = rt.last_error
        if hasattr(rt.connector, "monthly_cost_estimate"):
            d["aws_cost_estimate"] = rt.connector.monthly_cost_estimate(rt.interval_s)
        if hasattr(rt.connector, "summary"):
            d["multicloud"] = rt.connector.summary()
        d["kubernetes"] = {k: v for k, v in ((env.config or {}).get("kubernetes") or {}).items() if k != "kubeconfig"}
    d["ticks_per_second"] = rt.ticks_per_second if rt else None
    d["duration_ticks"] = SCENARIOS[env.scenario_id].duration_ticks if env.scenario_id in SCENARIOS else None
    d["scenario"] = scenario_public(SCENARIOS[env.scenario_id]) if env.scenario_id in SCENARIOS else None
    return d


@router.get("/environments")
def list_envs(request: Request, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    return [env_summary(request, e) for e in s.scalars(select(Environment).where(Environment.org_id == p.org_id)
                                                       .order_by(Environment.created_at.desc()))]


@router.post("/environments", status_code=201)
def create_env(body: EnvIn, request: Request, p: Principal = Depends(require("responder")), s: Session = Depends(get_session)):
    if body.mode == "observed":
        if p.role != "admin":
            raise HTTPException(403, "connecting a real cluster requires the admin role")
        clouds = {c: getattr(body, c) for c in CLOUDS if getattr(body, c) is not None}
        if (body.kubernetes is None) == (not clouds):
            raise HTTPException(422, "observed environments need either 'kubernetes' or one or more clouds "
                                     "('aws', 'azure', 'gcp')")
        if body.links and len(clouds) < 2:
            raise HTTPException(422, "'links' are for multi-cloud environments (two or more clouds)")
        conns = {"kubernetes": body.kubernetes.model_dump()} if body.kubernetes else \
            {c: m.model_dump() for c, m in clouds.items()}
        config = dict(conns)
        if body.links:
            config["links"] = [x.model_dump() for x in body.links]
        env = Environment(org_id=p.org_id, name=body.name, mode="observed", mutability="read_only", scenario_id=None,
                          auto_remediate=False, config=config)
        s.add(env)
        s.flush()
        for kind, conn_cfg in conns.items():
            s.add(Connection(org_id=p.org_id, env_id=env.id, kind=kind, status="connected",
                             config={k: v for k, v in conn_cfg.items() if k not in ("kubeconfig", "terraform_state")},
                             secret_ref=conn_cfg.get("kubeconfig") or conn_cfg.get("profile")))
        kind = "multicloud" if len(conns) > 1 else next(iter(conns))
        audit(s, p.org_id, p.email, "environment.create", env.name, {"mode": "observed", "kind": kind,
                                                                     "clouds": sorted(clouds)})
        try:
            rt = make_runtime(request, env)
        except HTTPException:
            s.rollback()
            raise
        s.commit()
        if body.start:
            rt.start()
        return env_summary(request, env)
    if body.scenario_id not in SCENARIOS:
        raise HTTPException(422, f"unknown scenario {body.scenario_id}")
    env = Environment(org_id=p.org_id, name=body.name, mode="simulated", mutability="simulated", scenario_id=body.scenario_id,
                      seed=body.seed, auto_remediate=body.auto_remediate)
    s.add(env)
    audit(s, p.org_id, p.email, "environment.create", env.name, {"scenario": body.scenario_id})
    s.commit()
    rt = make_runtime(request, env)
    if body.start:
        rt.start()
    return env_summary(request, env)


@router.get("/environments/{env_id}")
def get_environment(env_id: str, request: Request, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    return env_summary(request, get_env(env_id, s, p))


class EnvPatch(BaseModel):
    auto_remediate: bool | None = None
    name: str | None = None
    # AWS only: "mutable" lets approved fixes run with ``actions_profile`` (needs CLOUDRAGX_ALLOW_REAL_ACTIONS=true)
    mutability: Literal["read_only", "mutable"] | None = None
    actions_profile: str | None = Field(None, max_length=128, pattern=r"^[\w.+=@-]+$")


@router.patch("/environments/{env_id}")
def patch_env(env_id: str, body: EnvPatch, request: Request, p: Principal = Depends(require("admin")),
              s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    if body.auto_remediate is not None:
        env.auto_remediate = body.auto_remediate
    if body.name:
        env.name = body.name
    if body.mutability is not None or body.actions_profile is not None:
        _set_mutability(request, env, body)
    audit(s, p.org_id, p.email, "environment.update", env.id, body.model_dump(exclude_none=True))
    return env_summary(request, env)


def _set_mutability(request: Request, env: Environment, body: EnvPatch) -> None:
    a = dict((env.config or {}).get("aws") or {})
    if env.mode != "observed" or not a:
        raise HTTPException(409, "only AWS environments can be made mutable")
    if body.actions_profile is not None:
        if body.actions_profile == a.get("profile"):
            raise HTTPException(422, "actions_profile must differ from the read-only connector profile")
        a["actions_profile"] = body.actions_profile
    target = body.mutability or env.mutability
    if target == "mutable":
        if not request.app.state.settings.allow_real_actions:
            raise HTTPException(409, "real actions are disabled on this server (CLOUDRAGX_ALLOW_REAL_ACTIONS=false)")
        if not a.get("actions_profile"):
            raise HTTPException(422, "set actions_profile (a separate, write-scoped AWS profile) first")
    env.config = {**(env.config or {}), "aws": a}
    env.mutability = target
    rt = request.app.state.runtimes.get(env.id)
    if isinstance(rt, ObservedRuntime):
        rt.set_actuator(_actuator(request.app, env, rt.connector), request.app.state.settings.allow_real_actions)


@router.get("/environments/{env_id}/terraform/drift")
def terraform_drift(env_id: str, request: Request, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    """Differences between the Terraform state and the AWS resources discovered at the last poll."""
    env = get_env(env_id, s, p)
    rt = request.app.state.runtimes.get(env.id)
    conn = getattr(rt, "connector", None)
    conn = getattr(conn, "members", {}).get("aws", conn)  # multi-cloud: Terraform state belongs to the AWS part
    if not getattr(conn, "terraform_state", None):
        raise HTTPException(409, "no Terraform state configured for this environment")
    managed = sum(1 for r in conn.resources.values() if "tf_address" in r.attrs)
    return {"managed": managed, "discovered": len(conn.resources), "drift": conn.drift}


@router.post("/environments/{env_id}/ingest-key")
def create_ingest_key(env_id: str, request: Request, p: Principal = Depends(require("admin")),
                      s: Session = Depends(get_session)):
    """New OTLP ingest key for an observed environment (replaces any previous one). Returned once, stored hashed."""
    import secrets

    from cloudragx.api.routers.otlp import key_hash

    env = get_env(env_id, s, p)
    if env.mode == "simulated":
        raise HTTPException(409, "simulated environments generate their own traces")
    key = f"crx_{env.id}_{secrets.token_urlsafe(24).replace('_', '-')}"
    env.config = {**(env.config or {}), "otlp_key_sha256": key_hash(key)}
    audit(s, p.org_id, p.email, "environment.ingest_key.rotate", env.id)
    base = str(request.base_url).rstrip("/")
    return {"key": key, "otlp_endpoint": f"{base}/otlp",
            "env": {"OTEL_EXPORTER_OTLP_ENDPOINT": f"{base}/otlp",
                    "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer {key}",
                    "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json"}}


@router.post("/environments/{env_id}/{action}")
def control_env(env_id: str, action: str, request: Request, ticks: int = Query(30, ge=1, le=2000),
                p: Principal = Depends(require("responder")), s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    s.commit()
    rt = runtime_for(request, env)
    if isinstance(rt, ObservedRuntime) and action not in ("start", "pause"):
        raise HTTPException(409, f"'{action}' only applies to simulated environments")
    if action == "start":
        rt.start()
    elif action == "pause":
        rt.pause()
    elif action == "speed":
        rt.set_speed(float(request.query_params.get("tps", 2)))
    elif action == "jump":  # skip the warm-up: fast-forward to just before the fault
        rt.jump_to_fault()
    elif action == "step":  # fast-forward (deterministic) while paused
        if rt.running:
            raise HTTPException(409, "pause the environment before stepping")
        rt.run_ticks(ticks)
    elif action in ("reset", "replay"):
        was = rt.running
        if was:
            rt.pause()
        s.execute(update(Incident).where(Incident.env_id == env.id, Incident.status.in_(OPEN))
                  .values(status="CLOSED", summary="closed: environment reset"))
        s.execute(update(Anomaly).where(Anomaly.env_id == env.id).values(active=False))
        s.commit()
        rt.reset()
        if action == "replay":
            rt.start()
    else:
        raise HTTPException(404, f"unknown action {action}")
    with request.app.state.db.session() as s2:
        emit(s2, p.org_id, f"environment.{action}", {"tick": rt.sim.tick if isinstance(rt, EnvRuntime) else rt.tick},
             env_id=env.id, actor=p.email, origin="simulated" if isinstance(rt, EnvRuntime) else "observed")
        audit(s2, p.org_id, p.email, f"environment.{action}", env.id)
    s.expire_all()
    return env_summary(request, s.get(Environment, env.id))


@router.delete("/environments/{env_id}", status_code=204)
def delete_env(env_id: str, request: Request, p: Principal = Depends(require("admin")), s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    request.app.state.runtimes.remove(env.id)
    request.app.state.store.drop_env(env.id)
    env.status = "deleted"
    env.name = f"{env.name} (deleted)"
    audit(s, p.org_id, p.email, "environment.delete", env.id)


# ---------------------------------------------------------------------------- digital twin
@router.get("/digital-twin/{env_id}/graph")
def twin_graph(env_id: str, request: Request, at: datetime | None = None, p: Principal = Depends(current_user),
               s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    gv = graph_at(s, env.id, as_utc(at))
    store = request.app.state.store
    latest = store.latest(env.id) if at is None else {}
    if at is not None:  # historical state from the telemetry store
        t = as_utc(at)
        for n in gv.nodes:
            st = {}
            for m in ("cpu", "memory", "p95_ms", "error_rate", "saturation", "rps", "replicas"):
                _, v = store.series(env.id, n, m, t - timedelta(seconds=30), t)
                if len(v):
                    st[m] = float(v[-1])
            latest[n] = st
    anomalous = {a.node_key for a in s.scalars(select(Anomaly).where(Anomaly.env_id == env.id, Anomaly.active.is_(True)))
                 if not (a.details or {}).get("residual")}
    crit = gv.criticality()
    d = gv.to_dict()
    for n in d["nodes"]:
        st = latest.get(n["key"], {})
        n["state"] = {k: round(v, 4) for k, v in st.items()}
        n["health"] = service_health(st, n["key"] in anomalous) if n.get("kind") != "k8s_node" else "healthy"
        n["anomalous"] = n["key"] in anomalous
        n["criticality"] = crit.get(n["key"])
    last_sync = s.scalar(select(SyncRun).where(SyncRun.env_id == env.id).order_by(SyncRun.t.desc()))
    now = env_now(request, env)
    return {**d, "at": (as_utc(at) or now).isoformat(), "graph_hash": gv.hash(),
            "sync": {"last": last_sync.t.isoformat() if last_sync else None,
                     "stale": bool(last_sync and (now - last_sync.t).total_seconds() > 180)}}


@router.get("/digital-twin/{env_id}/nodes/{key}")
def twin_node(env_id: str, key: str, request: Request, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    gv = graph_at(s, env.id)
    if key not in gv.g:
        raise HTTPException(404, "node not found")
    return {"node": {"key": key, **gv.node(key)}, "neighbours": gv.neighbours(key),
            "dependents": gv.dependents(key), "dependencies": gv.dependencies(key),
            "history": node_history(s, env.id, key), "state": request.app.state.store.latest(env.id).get(key, {}),
            "anomalies": rows(s.scalars(select(Anomaly).where(Anomaly.env_id == env.id, Anomaly.node_key == key)
                                        .order_by(Anomaly.detected_at.desc()).limit(20)))}


@router.get("/digital-twin/{env_id}/snapshots")
def twin_snapshots(env_id: str, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    return rows(s.scalars(select(Snapshot).where(Snapshot.env_id == env.id).order_by(Snapshot.t.desc()).limit(50)),
                exclude=("nodes", "edges", "state"))


class WhatIfIn(BaseModel):
    ops: list[dict] = Field(default_factory=list, description="overlay ops: set_attr | add_node | remove_node | add_edge | remove_edge")
    failure_origin: str | None = None


@router.post("/digital-twin/{env_id}/what-if")
def twin_what_if(env_id: str, body: WhatIfIn, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    """Apply overlay ops to an isolated copy of the twin and evaluate the blast radius of a hypothetical failure."""
    env = get_env(env_id, s, p)
    gv = graph_at(s, env.id)
    try:
        br = gv.apply_ops(body.ops)
    except Exception as e:
        raise HTTPException(422, f"invalid ops: {e}") from e
    out = {"graph": br.to_dict(), "graph_hash": br.hash(), "origin": "simulated",
           "note": "what-if graph lives only in this response; the live twin is unchanged"}
    if body.failure_origin:
        out["blast_radius"] = blast_radius(br, body.failure_origin, {})
    return out


@router.get("/digital-twin/{env_id}/diff")
def twin_diff(env_id: str, a: datetime, b: datetime, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    ga, gb = graph_at(s, env.id, as_utc(a)).to_dict(), graph_at(s, env.id, as_utc(b)).to_dict()
    na, nb = {n["key"]: n for n in ga["nodes"]}, {n["key"]: n for n in gb["nodes"]}
    changed = [{"key": k, "before": na[k].get("attrs"), "after": nb[k].get("attrs")} for k in na.keys() & nb.keys()
               if na[k].get("attrs") != nb[k].get("attrs")]
    return {"added": sorted(nb.keys() - na.keys()), "removed": sorted(na.keys() - nb.keys()), "changed": changed}


# ---------------------------------------------------------------------------- telemetry
def _window(request, env, minutes: int, end: datetime | None):
    e = as_utc(end) or env_now(request, env)
    return e - timedelta(minutes=minutes), e


@router.get("/telemetry/{env_id}/series")
def series(env_id: str, request: Request, metric: str, service: str | None = None, minutes: int = Query(30, le=1440),
           end: datetime | None = None, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    a, b = _window(request, env, minutes, end)
    store = request.app.state.store
    services = [service] if service else sorted({svc for svc, m in store.list_series(env.id) if m == metric})
    out = {}
    for svc in services:
        ts, v = store.series(env.id, svc, metric, a, b)
        out[svc] = [[int(t * 1000), round(float(x), 5)] for t, x in zip(ts, v, strict=False)]
    return {"metric": metric, "start": a.isoformat(), "end": b.isoformat(), "series": out,
            "origin": "simulated" if env.mode == "simulated" else "observed"}


@router.get("/telemetry/{env_id}/logs")
def logs(env_id: str, request: Request, service: str | None = None, severity: str | None = None, q: str | None = None,
         minutes: int = Query(15, le=1440), limit: int = Query(200, le=1000), p: Principal = Depends(current_user),
         s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    a, b = _window(request, env, minutes, None)
    return [r.to_dict() for r in request.app.state.store.search_logs(env.id, a, b, service, severity, q, limit)]


@router.get("/telemetry/{env_id}/log-patterns")
def log_patterns(env_id: str, request: Request, service: str | None = None, minutes: int = 15,
                 p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    a, b = _window(request, env, minutes, None)
    return request.app.state.store.log_patterns(env.id, a, b, service)


@router.get("/telemetry/{env_id}/traces")
def traces(env_id: str, request: Request, service: str | None = None, minutes: int = 5, limit: int = Query(20, le=100),
           p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    a, b = _window(request, env, minutes, None)
    out = []
    for spans in request.app.state.store.traces(env.id, a, b, service, limit):
        spans = sorted(spans, key=lambda x: x.span_id)
        root = next((x for x in spans if not x.parent_id), spans[0])
        out.append({"trace_id": root.trace_id, "root": root.service, "start": root.start.isoformat(),
                    "duration_ms": root.duration_ms, "error": any(x.error for x in spans), "spans": [x.to_dict() for x in spans]})
    return out


@router.get("/telemetry/{env_id}/call-stats")
def call_stats(env_id: str, request: Request, minutes: int = 5, p: Principal = Depends(current_user),
               s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    a, b = _window(request, env, minutes, None)
    return request.app.state.store.call_stats(env.id, a, b)


@router.get("/telemetry/{env_id}/changes")
def changes(env_id: str, request: Request, minutes: int = Query(60, le=1440), p: Principal = Depends(current_user),
            s: Session = Depends(get_session)):
    env = get_env(env_id, s, p)
    a, b = _window(request, env, minutes, None)
    return [c.to_dict() for c in request.app.state.store.changes(env.id, a, b)][::-1]


class IngestIn(BaseModel):
    metrics: list[dict] = Field(default_factory=list)  # {ts, service, metric, value}
    logs: list[dict] = Field(default_factory=list)  # {ts, service, severity, message, trace_id?}
    changes: list[dict] = Field(default_factory=list)  # {ts, service, kind, description}


@router.post("/telemetry/{env_id}/ingest", status_code=202)
def ingest(env_id: str, body: IngestIn, request: Request, p: Principal = Depends(require("responder")),
           s: Session = Depends(get_session)):
    """Normalised ingestion for observed/hybrid environments (connectors and custom exporters)."""
    env = get_env(env_id, s, p)
    if env.mode == "simulated":
        raise HTTPException(409, "simulated environments are fed by the simulator")
    store = request.app.state.store
    try:
        store.write_metrics(env.id, [MetricPoint(as_utc(datetime.fromisoformat(m["ts"])), m["service"], m["metric"],
                                                 float(m["value"])) for m in body.metrics], "observed")
        store.write_logs(env.id, [LogRecord(as_utc(datetime.fromisoformat(r["ts"])), r["service"], r.get("severity", "INFO"),
                                            _redact(r["message"]), trace_id=r.get("trace_id", "")) for r in body.logs], "observed")
        store.write_changes(env.id, [ChangeEvent(as_utc(datetime.fromisoformat(c["ts"])), c["service"], c["kind"],
                                                 c.get("description", ""), actor=c.get("actor", "external"))
                                     for c in body.changes], "observed")
    except (KeyError, ValueError) as e:
        raise HTTPException(422, f"invalid telemetry: {e}") from e
    return {"accepted": {"metrics": len(body.metrics), "logs": len(body.logs), "changes": len(body.changes)}}


def _redact(msg: str) -> str:
    import re

    msg = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "<email>", msg)
    msg = re.sub(r"(?i)(password|secret|token|api[_-]?key)=\S+", r"\1=<redacted>", msg)
    return re.sub(r"\bAKIA[0-9A-Z]{16}\b", "<aws-key>", msg)
