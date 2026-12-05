"""Control-plane schema. Telemetry lives in the telemetry store, not here.

Every fact-bearing row carries ``origin`` in {observed, simulated, predicted, inferred}.
Every tenant-owned row carries ``org_id``.
"""

from datetime import datetime

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from cloudragx.core.ids import new_id, utcnow
from cloudragx.db.base import Base, UTCDateTime

ID = String(32)


def pk() -> Mapped[str]:
    return mapped_column(ID, primary_key=True, default=new_id)


def created() -> Mapped[datetime]:
    return mapped_column(UTCDateTime, default=utcnow, nullable=False)


# --------------------------------------------------------------------------- identity
class Organization(Base):
    __tablename__ = "organizations"
    id: Mapped[str] = pk()
    name: Mapped[str] = mapped_column(String(200), unique=True)
    created_at: Mapped[datetime] = created()


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, ForeignKey("organizations.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    password_hash: Mapped[str] = mapped_column(String(400))
    role: Mapped[str] = mapped_column(String(20), default="viewer")  # viewer | responder | admin
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = created()


# --------------------------------------------------------------------------- environments
class Environment(Base):
    __tablename__ = "environments"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    mode: Mapped[str] = mapped_column(String(20), default="simulated")  # simulated | observed | hybrid
    mutability: Mapped[str] = mapped_column(String(20), default="simulated")  # simulated | read_only | mutable
    scenario_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    seed: Mapped[int] = mapped_column(Integer, default=7)
    auto_remediate: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(20), default="stopped")  # running | paused | stopped
    sim_time: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = created()


class Connection(Base):
    __tablename__ = "connections"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, ForeignKey("organizations.id"), index=True)
    env_id: Mapped[str] = mapped_column(ID, ForeignKey("environments.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))  # simulator | kubernetes | aws | terraform
    config: Mapped[dict] = mapped_column(JSON, default=dict)  # never secrets
    secret_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="unknown")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = created()


# --------------------------------------------------------------------------- twin (bitemporal)
class Node(Base):
    __tablename__ = "nodes"
    __table_args__ = (Index("ix_nodes_env_key_valid", "env_id", "key", "valid_to"),)
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, index=True)
    env_id: Mapped[str] = mapped_column(ID, ForeignKey("environments.id"), index=True)
    key: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(200))
    attrs: Mapped[dict] = mapped_column(JSON, default=dict)
    origin: Mapped[str] = mapped_column(String(12), default="observed")
    valid_from: Mapped[datetime] = mapped_column(UTCDateTime)
    valid_to: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Edge(Base):
    __tablename__ = "edges"
    __table_args__ = (Index("ix_edges_env_valid", "env_id", "valid_to"),)
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, index=True)
    env_id: Mapped[str] = mapped_column(ID, ForeignKey("environments.id"), index=True)
    src_key: Mapped[str] = mapped_column(String(200))
    dst_key: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(30))
    attrs: Mapped[dict] = mapped_column(JSON, default=dict)
    origin: Mapped[str] = mapped_column(String(12), default="observed")
    valid_from: Mapped[datetime] = mapped_column(UTCDateTime)
    valid_to: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Snapshot(Base):
    __tablename__ = "snapshots"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, index=True)
    env_id: Mapped[str] = mapped_column(ID, ForeignKey("environments.id"), index=True)
    t: Mapped[datetime] = mapped_column(UTCDateTime)
    reason: Mapped[str] = mapped_column(String(100), default="manual")
    graph_hash: Mapped[str] = mapped_column(String(64))
    nodes: Mapped[list] = mapped_column(JSON, default=list)
    edges: Mapped[list] = mapped_column(JSON, default=list)
    state: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = created()


class Branch(Base):
    __tablename__ = "branches"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, index=True)
    env_id: Mapped[str] = mapped_column(ID, ForeignKey("environments.id"), index=True)
    snapshot_id: Mapped[str] = mapped_column(ID, ForeignKey("snapshots.id"))
    ops: Mapped[list] = mapped_column(JSON, default=list)
    purpose: Mapped[str] = mapped_column(String(200), default="what-if")
    created_at: Mapped[datetime] = created()


class SyncRun(Base):
    __tablename__ = "sync_runs"
    id: Mapped[str] = pk()
    env_id: Mapped[str] = mapped_column(ID, ForeignKey("environments.id"), index=True)
    t: Mapped[datetime] = mapped_column(UTCDateTime)
    added: Mapped[int] = mapped_column(Integer, default=0)
    removed: Mapped[int] = mapped_column(Integer, default=0)
    changed: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="ok")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


# --------------------------------------------------------------------------- analysis
class Anomaly(Base):
    __tablename__ = "anomalies"
    __table_args__ = (Index("ix_anom_env_onset", "env_id", "onset"),)
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, index=True)
    env_id: Mapped[str] = mapped_column(ID, ForeignKey("environments.id"), index=True)
    incident_id: Mapped[str | None] = mapped_column(ID, ForeignKey("incidents.id"), nullable=True, index=True)
    node_key: Mapped[str] = mapped_column(String(200))
    metric: Mapped[str] = mapped_column(String(60))
    method: Mapped[str] = mapped_column(String(40))
    onset: Mapped[datetime] = mapped_column(UTCDateTime)
    detected_at: Mapped[datetime] = mapped_column(UTCDateTime)
    last_seen: Mapped[datetime] = mapped_column(UTCDateTime)
    score: Mapped[float] = mapped_column(Float)
    value: Mapped[float] = mapped_column(Float)
    baseline: Mapped[float] = mapped_column(Float)
    direction: Mapped[str] = mapped_column(String(6), default="up")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    origin: Mapped[str] = mapped_column(String(12), default="inferred")
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class Prediction(Base):
    __tablename__ = "predictions"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, index=True)
    env_id: Mapped[str] = mapped_column(ID, ForeignKey("environments.id"), index=True)
    node_key: Mapped[str] = mapped_column(String(200))
    metric: Mapped[str] = mapped_column(String(60))
    prediction_type: Mapped[str] = mapped_column(String(40))  # saturation | slo_breach
    predicted_at: Mapped[datetime] = mapped_column(UTCDateTime)
    horizon_s: Mapped[int] = mapped_column(Integer)
    eta_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    risk_score: Mapped[float] = mapped_column(Float)
    limit: Mapped[float] = mapped_column(Float)
    forecast: Mapped[list] = mapped_column(JSON, default=list)
    features: Mapped[dict] = mapped_column(JSON, default=dict)
    model_id: Mapped[str] = mapped_column(String(60))
    model_version: Mapped[str] = mapped_column(String(20))
    uncertainty: Mapped[float] = mapped_column(Float, default=0.0)
    calibrated: Mapped[bool] = mapped_column(Boolean, default=False)
    origin: Mapped[str] = mapped_column(String(12), default="predicted")


class ModelVersion(Base):
    __tablename__ = "model_versions"
    __table_args__ = (UniqueConstraint("name", "version"),)
    id: Mapped[str] = pk()
    name: Mapped[str] = mapped_column(String(100))
    version: Mapped[str] = mapped_column(String(20))
    kind: Mapped[str] = mapped_column(String(40))
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = created()


# --------------------------------------------------------------------------- incidents
class Incident(Base):
    __tablename__ = "incidents"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, index=True)
    env_id: Mapped[str] = mapped_column(ID, ForeignKey("environments.id"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(30), default="DETECTED", index=True)
    severity: Mapped[str] = mapped_column(String(10), default="sev3")
    onset: Mapped[datetime] = mapped_column(UTCDateTime)
    detected_at: Mapped[datetime] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    root_node_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    fault_class: Mapped[str | None] = mapped_column(String(60), nullable=True)
    confirmed_root_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    confirmed_fault_class: Mapped[str | None] = mapped_column(String(60), nullable=True)
    affected: Mapped[list] = mapped_column(JSON, default=list)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    summary: Mapped[str] = mapped_column(Text, default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class Hypothesis(Base):
    __tablename__ = "hypotheses"
    id: Mapped[str] = pk()
    incident_id: Mapped[str] = mapped_column(ID, ForeignKey("incidents.id"), index=True)
    rank: Mapped[int] = mapped_column(Integer)
    node_key: Mapped[str] = mapped_column(String(200))
    fault_class: Mapped[str] = mapped_column(String(60))
    score: Mapped[float] = mapped_column(Float)
    components: Mapped[dict] = mapped_column(JSON, default=dict)
    description: Mapped[str] = mapped_column(Text)
    supporting: Mapped[list] = mapped_column(JSON, default=list)  # evidence ids
    contradicting: Mapped[list] = mapped_column(JSON, default=list)
    tests: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(40), default="candidate")  # candidate|supported|confirmed_by_intervention|confirmed|rejected


class Evidence(Base):
    __tablename__ = "evidence"
    id: Mapped[str] = pk()
    incident_id: Mapped[str] = mapped_column(ID, ForeignKey("incidents.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))  # anomaly | change | log_pattern | trace | topology | lab
    node_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    summary: Mapped[str] = mapped_column(Text)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    source: Mapped[str] = mapped_column(String(80))  # analyzer/tool that produced it
    origin: Mapped[str] = mapped_column(String(12), default="inferred")
    ts: Mapped[datetime] = mapped_column(UTCDateTime)


class Investigation(Base):
    __tablename__ = "investigations"
    id: Mapped[str] = pk()
    incident_id: Mapped[str] = mapped_column(ID, ForeignKey("incidents.id"), index=True)
    mode: Mapped[str] = mapped_column(String(20))  # deterministic | llm
    status: Mapped[str] = mapped_column(String(20), default="running")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    steps_used: Mapped[int] = mapped_column(Integer, default=0)
    budget: Mapped[dict] = mapped_column(JSON, default=dict)
    report: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class InvestigationStep(Base):
    __tablename__ = "investigation_steps"
    id: Mapped[str] = pk()
    investigation_id: Mapped[str] = mapped_column(ID, ForeignKey("investigations.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    thought: Mapped[str] = mapped_column(Text, default="")
    tool: Mapped[str] = mapped_column(String(60))
    args: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    evidence_ids: Mapped[list] = mapped_column(JSON, default=list)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = created()


# --------------------------------------------------------------------------- actions
class Plan(Base):
    __tablename__ = "plans"
    id: Mapped[str] = pk()
    incident_id: Mapped[str] = mapped_column(ID, ForeignKey("incidents.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="proposed")
    hypothesis_id: Mapped[str | None] = mapped_column(ID, nullable=True)
    assumptions: Mapped[list] = mapped_column(JSON, default=list)
    model_fit: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = created()


class PlanOption(Base):
    __tablename__ = "plan_options"
    id: Mapped[str] = pk()
    plan_id: Mapped[str] = mapped_column(ID, ForeignKey("plans.id"), index=True)
    rank: Mapped[int] = mapped_column(Integer)
    action: Mapped[dict] = mapped_column(JSON)  # {"id": ..., "params": {...}}
    branch_id: Mapped[str | None] = mapped_column(ID, nullable=True)
    expected: Mapped[dict] = mapped_column(JSON, default=dict)
    utility: Mapped[float] = mapped_column(Float)
    risk: Mapped[float] = mapped_column(Float)
    cost_delta_per_hour: Mapped[float] = mapped_column(Float, default=0.0)
    reversible: Mapped[bool] = mapped_column(Boolean, default=True)
    level: Mapped[int] = mapped_column(Integer, default=2)
    policy: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="proposed")


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, index=True)
    incident_id: Mapped[str] = mapped_column(ID, ForeignKey("incidents.id"), index=True)
    plan_option_id: Mapped[str] = mapped_column(ID, ForeignKey("plan_options.id"))
    level: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    requested_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")


class Execution(Base):
    __tablename__ = "executions"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, index=True)
    incident_id: Mapped[str] = mapped_column(ID, ForeignKey("incidents.id"), index=True)
    plan_option_id: Mapped[str | None] = mapped_column(ID, nullable=True)
    kind: Mapped[str] = mapped_column(String(20), default="remediation")  # remediation | rollback
    action: Mapped[dict] = mapped_column(JSON)
    actuator: Mapped[str] = mapped_column(String(40))
    idempotency_key: Mapped[str] = mapped_column(String(100), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|succeeded|failed
    started_at: Mapped[datetime] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    pre_state: Mapped[dict] = mapped_column(JSON, default=dict)
    inverse_action: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Verification(Base):
    __tablename__ = "verifications"
    id: Mapped[str] = pk()
    execution_id: Mapped[str] = mapped_column(ID, ForeignKey("executions.id"), index=True)
    incident_id: Mapped[str] = mapped_column(ID, ForeignKey("incidents.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="waiting")  # waiting|passed|failed
    started_at: Mapped[datetime] = mapped_column(UTCDateTime)
    due_at: Mapped[datetime] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    checks: Mapped[list] = mapped_column(JSON, default=list)
    before: Mapped[dict] = mapped_column(JSON, default=dict)
    after: Mapped[dict] = mapped_column(JSON, default=dict)


class Policy(Base):
    __tablename__ = "policies"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, index=True)
    name: Mapped[str] = mapped_column(String(100))
    rules: Mapped[dict] = mapped_column(JSON, default=dict)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = created()


# --------------------------------------------------------------------------- ledger + audit
class Event(Base):
    __tablename__ = "events"
    __table_args__ = (Index("ix_events_org_id_id", "org_id", "id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(ID)
    env_id: Mapped[str | None] = mapped_column(ID, nullable=True, index=True)
    incident_id: Mapped[str | None] = mapped_column(ID, nullable=True, index=True)
    type: Mapped[str] = mapped_column(String(60))
    actor: Mapped[str] = mapped_column(String(320), default="system")
    origin: Mapped[str] = mapped_column(String(12), default="inferred")
    sim_time: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = created()


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(ID, index=True)
    actor: Mapped[str] = mapped_column(String(320))
    action: Mapped[str] = mapped_column(String(80))
    target: Mapped[str] = mapped_column(String(300), default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = created()


# --------------------------------------------------------------------------- knowledge
class Document(Base):
    __tablename__ = "documents"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, index=True)
    title: Mapped[str] = mapped_column(String(300))
    kind: Mapped[str] = mapped_column(String(30), default="runbook")  # runbook | incident_report | doc
    source: Mapped[str] = mapped_column(String(500), default="upload")
    version: Mapped[int] = mapped_column(Integer, default=1)
    content: Mapped[str] = mapped_column(Text)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = created()


class Chunk(Base):
    __tablename__ = "chunks"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, index=True)
    document_id: Mapped[str] = mapped_column(ID, ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    heading: Mapped[str] = mapped_column(String(300), default="")
    text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list] = mapped_column(JSON, default=list)


# --------------------------------------------------------------------------- research
class GroundTruth(Base):
    """Sealed scenario truth. Only the research harness reads this table."""

    __tablename__ = "ground_truth"
    id: Mapped[str] = pk()
    env_id: Mapped[str] = mapped_column(ID, ForeignKey("environments.id"), index=True)
    scenario_id: Mapped[str] = mapped_column(String(100))
    root_node_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    fault_class: Mapped[str | None] = mapped_column(String(60), nullable=True)
    onset: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    affected: Mapped[list] = mapped_column(JSON, default=list)
    valid_actions: Mapped[list] = mapped_column(JSON, default=list)
    faults: Mapped[list | None] = mapped_column(JSON, default=list, nullable=True)  # one entry per injected fault (hard suite has two)


class ChatMessage(Base):
    """One turn of an Ask conversation. Private to the user who asked; deleted with the conversation."""

    __tablename__ = "chat_messages"
    id: Mapped[str] = pk()
    org_id: Mapped[str] = mapped_column(ID, ForeignKey("organizations.id"), index=True)
    env_id: Mapped[str] = mapped_column(ID, ForeignKey("environments.id"), index=True)
    user_id: Mapped[str] = mapped_column(ID, ForeignKey("users.id"), index=True)
    conversation_id: Mapped[str] = mapped_column(ID, index=True)
    role: Mapped[str] = mapped_column(String(20))  # user | assistant
    content: Mapped[str] = mapped_column(Text)
    reply: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # assistant turns: citations, tool calls, mode
    created_at: Mapped[datetime] = created()


class ExperimentRun(Base):
    __tablename__ = "experiment_runs"
    id: Mapped[str] = pk()
    name: Mapped[str] = mapped_column(String(200))
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="running")
    synthetic: Mapped[bool] = mapped_column(Boolean, default=True)
    git_sha: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    rows: Mapped[list] = mapped_column(JSON, default=list)
