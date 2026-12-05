"""Policy gate: decides deny | require_approval | allow for a proposed action.

Autonomy levels:
  L0 read-only investigation       L1 recommendation only
  L2 human-approved low risk       L3 pre-authorised, narrowly scoped (simulated envs / explicit policy)
  L4 high impact, always human
"""

from __future__ import annotations

from cloudragx.actions.catalog import ACTIONS

DEFAULT_RULES = {
    "max_auto_level": 3,
    "auto_max_risk": 0.45,
    "max_replicas": 20,
    "max_executions_per_incident": 4,
    "deny_actions": [],
    "critical_threshold": 0.95,
    "auto_rollback_on_failed_verification": True,
}


def evaluate(action: dict, *, risk: float, env_mode: str, mutability: str, auto_remediate: bool,
             criticality: float, executions_so_far: int, allow_real_actions: bool, rules: dict | None = None) -> dict:
    r = {**DEFAULT_RULES, **(rules or {})}
    reasons: list[str] = []
    aid = action["id"]
    spec = ACTIONS.get(aid)
    if spec is None:
        return {"decision": "deny", "level": 0, "reasons": [f"{aid} not in catalog"]}
    level = spec["level"]

    if mutability == "read_only":
        return {"decision": "deny", "level": 1, "reasons": ["environment is read-only: recommendations only (L1)"]}
    if env_mode in ("observed", "hybrid") and (mutability != "mutable" or not allow_real_actions):
        return {"decision": "deny", "level": 1,
                "reasons": ["real infrastructure changes need mutability=mutable AND CLOUDRAGX_ALLOW_REAL_ACTIONS=true"]}
    if aid in r["deny_actions"]:
        return {"decision": "deny", "level": level, "reasons": [f"{aid} denied by policy"]}
    if executions_so_far >= r["max_executions_per_incident"]:
        return {"decision": "deny", "level": level, "reasons": ["execution budget for this incident exhausted"]}
    if aid == "scale_service" and int(action["params"].get("replicas", 0)) > r["max_replicas"]:
        return {"decision": "deny", "level": level, "reasons": [f"replicas above policy max {r['max_replicas']}"]}

    if criticality >= r["critical_threshold"] and risk > 0.35:
        level = max(level, 4)
        reasons.append(f"target criticality {criticality:.2f} with risk {risk:.2f} -> L4")
    if risk > 0.6:
        level = max(level, 4)
        reasons.append(f"estimated risk {risk:.2f} > 0.6 -> L4")

    if env_mode in ("observed", "hybrid"):  # real infrastructure: a human approves every change
        level = max(level, 2)
        reasons.append(f"real infrastructure: requires human approval (L{level})")
        return {"decision": "require_approval", "level": level, "reasons": reasons}
    if level <= r["max_auto_level"] and auto_remediate and risk <= r["auto_max_risk"]:
        reasons.append("pre-authorised: simulated environment with auto-remediation policy (L3)")
        return {"decision": "allow", "level": 3, "reasons": reasons}
    reasons.append(f"requires human approval (L{level})")
    return {"decision": "require_approval", "level": level, "reasons": reasons}
