"""Unified telemetry schema shared by every source (simulator, OTLP, cloud connectors)."""

from dataclasses import asdict, dataclass, field
from datetime import datetime

ORIGINS = ("observed", "simulated", "predicted", "inferred")

METRICS = (
    "cpu",  # percent
    "memory",  # percent of limit
    "rps",  # requests / s
    "p95_ms",
    "error_rate",  # 0..1
    "saturation",  # utilisation 0..1+
    "db_connections",
    "queue_depth",
    "restarts",  # cumulative counter
    "replicas",
)


@dataclass(slots=True)
class MetricPoint:
    ts: datetime
    service: str
    metric: str
    value: float


@dataclass(slots=True)
class LogRecord:
    ts: datetime
    service: str
    severity: str  # DEBUG INFO WARN ERROR FATAL
    message: str
    template: str = ""
    trace_id: str = ""
    attrs: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ts"] = self.ts.isoformat()
        return d


@dataclass(slots=True)
class Span:
    trace_id: str
    span_id: str
    parent_id: str
    service: str
    operation: str
    start: datetime
    duration_ms: float
    error: bool = False
    peer: str = ""  # callee service for client spans

    def to_dict(self) -> dict:
        d = asdict(self)
        d["start"] = self.start.isoformat()
        return d


@dataclass(slots=True)
class ChangeEvent:
    ts: datetime
    service: str
    kind: str  # deploy | config | scale | restart | rollback
    description: str
    before: dict = field(default_factory=dict)
    after: dict = field(default_factory=dict)
    actor: str = "ci"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ts"] = self.ts.isoformat()
        return d
