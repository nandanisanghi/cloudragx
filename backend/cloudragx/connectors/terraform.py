"""Terraform connector (read-only): the declared side of the twin.

Reads a Terraform state file (format v4, ``terraform.tfstate``) or the JSON of ``terraform show -json``, and turns
the AWS resources it manages into twin nodes and edges whose keys match the AWS connector's (the AWS resource name),
so the two can be compared. It adds two things the AWS APIs do not give:

- **declared dependencies**: event source mappings, API integrations, environment references and Terraform's own
  dependency list, so the graph has edges even before traffic shows them;
- **drift**: resources Terraform manages that are missing in AWS, resources in AWS that Terraform does not manage,
  and settings whose live value differs from the state (capacity, memory, timeout, counts, instance class).

State files can contain secrets. Only resource names, identifiers and the numeric settings listed in ``_COMPARE``
are kept; environment variable values are scanned for references to other resources and then dropped. Nothing is
written back and Terraform is never run.
"""

from __future__ import annotations

import json
from pathlib import Path

# resource type -> (node kind, attribute holding the AWS name the AWS connector uses as node key, AWS connector rtype)
TYPES: dict[str, tuple[str, str, str]] = {
    "aws_lambda_function": ("service", "function_name", "lambda"),
    "aws_dynamodb_table": ("database", "name", "ddb"),
    "aws_sqs_queue": ("message_queue", "name", "sqs"),
    "aws_db_instance": ("database", "identifier", "rds"),
    "aws_elasticache_cluster": ("cache", "cluster_id", "cache"),
    "aws_autoscaling_group": ("service", "name", "asg"),
    "aws_ecs_service": ("service", "name", "ecs"),
    "aws_lb": ("api_gateway", "name", "lb"),
    "aws_alb": ("api_gateway", "name", "lb"),
    "aws_apigatewayv2_api": ("api_gateway", "name", "apigw"),
    "aws_api_gateway_rest_api": ("api_gateway", "name", "apigw"),
    "aws_instance": ("service", "id", "ec2"),
}
COMPUTE = {"lambda", "ecs", "asg", "ec2"}
STORES = {"ddb", "sqs", "rds", "cache"}

# rtype -> [(twin config field, terraform attribute)]; the AWS connector exposes the same fields in attrs.config
_COMPARE: dict[str, list[tuple[str, str]]] = {
    "lambda": [("memory_mb", "memory_size"), ("timeout_s", "timeout")],
    "ddb": [("rcu", "read_capacity"), ("wcu", "write_capacity")],
    "rds": [("instance_class", "instance_class"), ("allocated_gb", "allocated_storage")],
    "cache": [("node_type", "node_type")],
    "asg": [("min", "min_size"), ("max", "max_size")],
}
_REPLICAS = {"ecs": "desired_count"}


# ---------------------------------------------------------------------------------------------- loading
def load_state(path: str | Path) -> list[dict]:
    """Managed resource instances as ``[{"address", "type", "values", "deps"}]`` from tfstate v4 or show -json."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    return parse_state(doc)


def parse_state(doc: dict) -> list[dict]:
    out: list[dict] = []
    if "values" in doc:  # terraform show -json
        def walk(mod):
            for r in mod.get("resources", []):
                if r.get("mode", "managed") == "managed":
                    out.append({"address": r["address"], "type": r["type"], "values": r.get("values") or {},
                                "deps": list(r.get("depends_on") or [])})
            for c in mod.get("child_modules", []):
                walk(c)

        walk((doc.get("values") or {}).get("root_module") or {})
        return out
    if doc.get("version") != 4:
        raise ValueError(f"unsupported Terraform state version {doc.get('version')!r} (need 4)")
    for r in doc.get("resources", []):
        if r.get("mode") != "managed":
            continue
        base = f"{r['module'] + '.' if r.get('module') else ''}{r['type']}.{r['name']}"
        for inst in r.get("instances", []):
            ik = inst.get("index_key")
            addr = base if ik is None else f"{base}[{json.dumps(ik)}]"
            out.append({"address": addr, "type": r["type"], "values": inst.get("attributes") or {},
                        "deps": list(inst.get("dependencies") or [])})
    return out


def _strip_index(addr: str) -> str:
    return addr.split("[", 1)[0]


# ---------------------------------------------------------------------------------------------- inventory
def inventory(resources: list[dict]) -> dict:
    """Twin nodes/edges declared by Terraform. Node keys are AWS names, so they line up with the AWS connector."""
    nodes: dict[str, dict] = {}
    by_addr: dict[str, str] = {}
    refs: dict[str, str] = {}  # arn / url / id / name -> node key
    rtype: dict[str, str] = {}
    for r in resources:
        spec = TYPES.get(r["type"])
        if not spec:
            continue
        kind, name_attr, rt = spec
        v = r["values"]
        key = ((v.get("tags") or {}).get("Name") if rt == "ec2" else None) or v.get(name_attr) or v.get("id")
        if not key:
            continue
        cfg = {f: v.get(a) for f, a in _COMPARE.get(rt, []) if v.get(a) not in (None, "")}
        attrs = {"aws_type": r["type"].removeprefix("aws_"), "managed_by": "terraform", "tf_address": r["address"],
                 "config": cfg}
        if rt in _REPLICAS and v.get(_REPLICAS[rt]) is not None:
            attrs["replicas"] = v[_REPLICAS[rt]]
        nodes[key] = {"key": key, "kind": kind, "name": key, "origin": "declared", "attrs": attrs}
        rtype[key] = rt
        by_addr[r["address"]] = by_addr[_strip_index(r["address"])] = key
        for a in ("arn", "url", "id", "name", "invoke_arn", "dns_name", "endpoint", "address"):
            if isinstance(v.get(a), str) and v[a]:
                refs[v[a]] = key

    edges: dict[tuple, dict] = {}

    def edge(a, b, kind, how):
        if a in nodes and b in nodes and a != b:
            edges.setdefault((a, b, kind), {"src": a, "dst": b, "kind": kind,
                                            "attrs": {"fanout": 1.0, "declared": "terraform", "via": how}})

    def resolve(x) -> str | None:
        x = str(x or "")
        if x in refs:
            return refs[x]
        return next((k for ref, k in refs.items() if ref.startswith("arn:") and ref in x), None)

    for r in resources:
        v, t = r["values"], r["type"]
        if t == "aws_lambda_event_source_mapping":
            fn, src = resolve(v.get("function_name") or v.get("function_arn")), resolve(v.get("event_source_arn"))
            if fn and src:
                edge(fn, src, "consumes_from", t)
                nodes[fn]["kind"] = "worker"
        elif t in ("aws_apigatewayv2_integration", "aws_api_gateway_integration"):
            api = resolve(v.get("api_id") or v.get("rest_api_id"))
            dst = resolve(v.get("integration_uri") or v.get("uri"))
            if api and dst:
                edge(api, dst, "calls", t)
        elif t in ("aws_lambda_function", "aws_ecs_service"):
            src = by_addr.get(r["address"])
            env = ((v.get("environment") or [{}])[0] or {}).get("variables") or {} if t == "aws_lambda_function" else {}
            for val in env.values():  # values are matched against known names, then dropped
                dst = resolve(val)
                if src and dst:
                    edge(src, dst, "publishes_to" if rtype.get(dst) == "sqs" else "calls", "environment")
        # Terraform's own dependency list: compute that depends on a data store most likely calls it
        src = by_addr.get(r["address"])
        if src and rtype.get(src) in COMPUTE:
            for d in r["deps"]:
                dst = by_addr.get(d) or by_addr.get(_strip_index(d))
                if dst and rtype.get(dst) in STORES and not any((src, dst, k) in edges for k in
                                                                ("calls", "publishes_to", "consumes_from")):
                    edge(src, dst, "calls", "depends_on")
    return {"nodes": list(nodes.values()), "edges": list(edges.values()), "rtypes": rtype}


# ---------------------------------------------------------------------------------------------- drift
def drift(declared: dict, observed_nodes: list[dict], observed_rtypes: dict[str, str] | None = None) -> list[dict]:
    """Differences between Terraform's declared inventory and what the AWS connector discovered."""
    obs = {n["key"]: n for n in observed_nodes}
    out: list[dict] = []
    for n in declared["nodes"]:
        k = n["key"]
        o = obs.get(k)
        if o is None:
            out.append({"key": k, "type": "missing", "tf_address": n["attrs"]["tf_address"],
                        "message": f"{k}: managed by Terraform ({n['attrs']['tf_address']}) but not found in AWS"})
            continue
        ocfg = (o.get("attrs") or {}).get("config") or {}
        for f, val in n["attrs"]["config"].items():
            live = ocfg.get(f)
            if live is not None and str(live) != str(val):
                out.append({"key": k, "type": "config", "field": f, "terraform": val, "observed": live,
                            "tf_address": n["attrs"]["tf_address"],
                            "message": f"{k}: {f} is {live} in AWS but {val} in Terraform"})
        if "replicas" in n["attrs"] and (o.get("attrs") or {}).get("replicas") not in (None, n["attrs"]["replicas"]):
            live = o["attrs"]["replicas"]
            out.append({"key": k, "type": "config", "field": "replicas", "terraform": n["attrs"]["replicas"],
                        "observed": live, "tf_address": n["attrs"]["tf_address"],
                        "message": f"{k}: replicas is {live} in AWS but {n['attrs']['replicas']} in Terraform"})
    managed_types = set(declared["rtypes"].values())
    for k in sorted(set(obs) - {n["key"] for n in declared["nodes"]}):
        if observed_rtypes is None or observed_rtypes.get(k) in managed_types:  # only types this state manages
            out.append({"key": k, "type": "unmanaged", "message": f"{k}: exists in AWS but not in Terraform state"})
    return out
