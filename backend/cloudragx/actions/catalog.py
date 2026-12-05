"""Typed remediation catalog. Agents and planners can only propose actions listed here."""

from __future__ import annotations

ACTIONS: dict[str, dict] = {
    "scale_service": {
        "title": "Scale service horizontally",
        "params": {"service": "str", "replicas": "int"},
        "level": 2, "risk": 0.15, "reversible": True, "max_blast": "service",
        "description": "Change replica count. Inverse: scale back to the previous count.",
    },
    "restart_service": {
        "title": "Rolling restart",
        "params": {"service": "str"},
        "level": 2, "risk": 0.25, "reversible": False, "max_blast": "service",
        "description": "Restart pods one batch at a time. Clears in-process state; no inverse.",
    },
    "rollback_deployment": {
        "title": "Roll back last deployment",
        "params": {"service": "str"},
        "level": 2, "risk": 0.2, "reversible": True, "max_blast": "service",
        "description": "Revert to the previous release. Inverse: redeploy the reverted version.",
    },
    "rollback_config": {
        "title": "Revert last config change",
        "params": {"service": "str"},
        "level": 2, "risk": 0.2, "reversible": True, "max_blast": "service",
        "description": "Restore the previous value of the most recent config change.",
    },
    "drain_node": {
        "title": "Cordon and drain a Kubernetes node",
        "params": {"node": "str"},
        "level": 2, "risk": 0.3, "reversible": True, "max_blast": "node",
        "description": "Stop scheduling on the node and move its pods to healthy nodes. Inverse: uncordon and restore placement.",
    },
    "failover_dependency": {
        "title": "Fail over an external dependency",
        "params": {"service": "str"},
        "level": 2, "risk": 0.2, "reversible": True, "max_blast": "service",
        "description": "Switch clients to the dependency's secondary endpoint. Inverse: switch back.",
    },
    "scale_tier": {
        "title": "Scale a tier of stateless services",
        "params": {"services": "list", "factor": "float"},
        "level": 2, "risk": 0.2, "reversible": True, "max_blast": "tier",
        "description": "Multiply replicas of several stateless services at once (factor 1-4). Inverse: restore previous counts.",
    },
    "expand_volume": {
        "title": "Expand a data volume",
        "params": {"service": "str"},
        "level": 2, "risk": 0.15, "reversible": False, "max_blast": "service",
        "description": "Grow the volume (default 2x). Volumes cannot shrink, so there is no inverse.",
    },
    "shed_load": {
        "title": "Shed a fraction of ingress traffic",
        "params": {"fraction": "float"},
        "level": 4, "risk": 0.55, "reversible": True, "max_blast": "system",
        "description": "Reject a share of requests at the gateway. Users see 429s; last resort.",
    },
}

# inverse-only actions (executed during rollback of a remediation, never proposed)
INTERNAL_ACTIONS = {"redeploy", "set_config", "restore_placement", "set_replicas", "set_event_source"}
STATEFUL_KINDS = {"database", "message_queue", "cache", "external_api"}


def validate(action: dict) -> str | None:
    aid = action.get("id")
    if aid not in ACTIONS and aid not in INTERNAL_ACTIONS:
        return f"action {aid!r} is not in the catalog"
    spec = ACTIONS.get(aid, {}).get("params", {})
    for p in spec:
        if p not in action.get("params", {}):
            return f"missing parameter {p!r} for {aid}"
    return None
