from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime


@dataclass
class PipelineConfig:
    """Every stage is switchable so baselines and ablations are configuration, not code forks."""

    name: str = "full"
    detectors: tuple[str, ...] = ("threshold", "robust_z")
    use_graph: bool = True
    use_temporal: bool = True
    use_changes: bool = True
    use_severity: bool = True
    use_forecast: bool = True
    # early-warning (prior-fault) detection; off for the benchmark configs so their published numbers stay comparable
    use_early_warning: bool = False
    use_lab: bool = True
    use_retrieval: bool = True
    use_rerank: bool = True
    use_llm: bool = False
    rca_strategy: str = "combined"  # combined | max_severity
    auto_remediate: bool = True  # harness only; live envs follow policy

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> PipelineConfig:
        d = dict(d)
        if "detectors" in d:
            d["detectors"] = tuple(d["detectors"])
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


BASELINES: dict[str, PipelineConfig] = {
    "A_threshold": PipelineConfig("A_threshold", detectors=("threshold",), use_graph=False, use_temporal=False,
                                  use_changes=False, use_forecast=False, use_lab=False, rca_strategy="max_severity"),
    "B_statistical": PipelineConfig("B_statistical", detectors=("robust_z",), use_graph=False, use_temporal=False,
                                    use_changes=False, use_forecast=False, use_lab=False, rca_strategy="max_severity"),
    "C_no_dependency": PipelineConfig("C_no_dependency", use_graph=False, use_lab=False),
    "D_dependency": PipelineConfig("D_dependency", use_lab=False),
    "E_full": PipelineConfig("E_full"),
}

ABLATIONS: dict[str, dict] = {
    "no_graph": {"use_graph": False},
    "no_temporal": {"use_temporal": False},
    "no_changes": {"use_changes": False},
    "no_forecast": {"use_forecast": False},
    "no_lab": {"use_lab": False},
    "no_retrieval": {"use_retrieval": False},
    "no_rerank": {"use_rerank": False},
}


@dataclass
class AnomalyCandidate:
    node: str
    metric: str
    method: str
    onset: datetime
    score: float
    value: float
    baseline: float
    direction: str = "up"
    details: dict = field(default_factory=dict)


@dataclass
class EvidenceItem:
    kind: str
    node: str | None
    summary: str
    source: str
    data: dict = field(default_factory=dict)
    ts: datetime | None = None
    origin: str = "inferred"
