"""AWS actuator: applies an approved catalog action to one AWS account/region.

It is off by default and has four locks, all of which must be open before anything changes:

1. ``CLOUDRAGX_ALLOW_REAL_ACTIONS=true`` on the API host,
2. the environment marked ``mutability=mutable`` by an admin, with a separate *actions* profile
   (the read-only connector profile is never used to write),
3. the policy gate, which for real infrastructure always asks a human (never auto-allows),
4. the target resource tagged ``cloudragx:remediate=true``: resources without the tag are refused.

Every change returns an inverse so a failed verification can be rolled back. Lambda state is snapshotted with
``PublishVersion`` before a change, so the inverse is a version number: environment variable values move from
AWS to AWS and are never stored by CloudRAG X.

Supported (resource type: actions):
  Lambda    rollback_deployment (code of the newest earlier published version with different code),
            rollback_config (re-enable disabled SQS event sources; otherwise env/memory/timeout of the newest
            earlier published version with a different configuration)
  DynamoDB  rollback_config (provisioned read/write capacity before the last recorded config change)
  ECS       rollback_deployment (previous task definition revision), scale_service, restart_service
  ASG       scale_service (within MaxSize), restart_service (instance refresh)
"""

from __future__ import annotations

import time
import urllib.request
from datetime import UTC, datetime, timedelta

from cloudragx.actions.catalog import validate

REMEDIATE_TAG = "cloudragx:remediate"
SNAPSHOT = "cloudragx: state before remediation"
_ON = ("Enabled", "Enabling", "Updating", "Creating")


def _download(url: str) -> bytes:  # pragma: no cover - presigned S3 URL from GetFunction, real AWS only
    if not url.startswith("https://"):
        raise ValueError("unexpected code location")
    with urllib.request.urlopen(url, timeout=60) as r:  # noqa: S310 - https only, URL from AWS GetFunction
        return r.read()


def _fail(msg: str) -> dict:
    return {"ok": False, "message": msg}


def _lambda_cfg(c: dict) -> dict:
    return {"Environment": {"Variables": dict((c.get("Environment") or {}).get("Variables") or {})},
            "MemorySize": c.get("MemorySize"), "Timeout": c.get("Timeout")}


class AwsActuator:
    name = "aws"

    def __init__(self, session, connector, store=None, env_id: str | None = None, *, enabled: bool,
                 fetch_code=None, wait: bool = True):
        if not enabled:
            raise PermissionError("real actions disabled (CLOUDRAGX_ALLOW_REAL_ACTIONS=false)")
        self.sess, self.conn, self.store, self.env_id = session, connector, store, env_id
        self.fetch_code = fetch_code or _download
        self.wait = wait
        self._c: dict = {}

    def c(self, name):
        if name not in self._c:
            self._c[name] = self.sess.client(name)
        return self._c[name]

    # ------------------------------------------------------------------ entry point
    def supports(self, action: dict) -> bool:
        """Whether ``apply`` could run this action at all (resource known, opted in, type handled)."""
        r = self.conn.resources.get((action.get("params") or {}).get("service") or "")
        return bool(r is not None and str(r.tags.get(REMEDIATE_TAG, "")).lower() == "true"
                    and hasattr(self, f"_{r.rtype}_{action.get('id')}"))

    def apply(self, action: dict) -> dict:
        err = validate(action)
        if err:
            return _fail(err)
        p = dict(action.get("params") or {})
        key = p.get("service")
        r = self.conn.resources.get(key) if key else None
        if r is None:
            return _fail(f"{key!r} is not a discovered AWS resource")
        if str(r.tags.get(REMEDIATE_TAG, "")).lower() != "true":
            return _fail(f"{key} is not opted in to remediation (tag {REMEDIATE_TAG}=true); recommendation only")
        fn = getattr(self, f"_{r.rtype}_{action['id']}", None)
        if fn is None:
            return _fail(f"{action['id']} is not supported on {r.attrs.get('aws_type', r.rtype)} by the AWS actuator")
        try:
            out = fn(r, p)
        except Exception as e:  # AWS error text can include ARNs but no secrets; keep it short
            return _fail(f"{type(e).__name__}: {str(e)[:240]}")
        out.setdefault("pre_state", {})
        out.setdefault("inverse", None)
        return out

    # ------------------------------------------------------------------ Lambda
    def _wait_fn(self, fn: str) -> None:
        if not self.wait:
            return
        lam = self.c("lambda")
        for _ in range(60):
            c = lam.get_function_configuration(FunctionName=fn)
            if c.get("LastUpdateStatus", "Successful") != "InProgress" and c.get("State", "Active") != "Pending":
                return
            time.sleep(2)

    def _versions(self, fn: str) -> list[dict]:
        out = []
        for page in self.c("lambda").get_paginator("list_versions_by_function").paginate(FunctionName=fn):
            out += [v for v in page.get("Versions", []) if v.get("Version") != "$LATEST"]
        return sorted(out, key=lambda v: int(v["Version"]), reverse=True)

    def _snapshot(self, fn: str) -> str:
        return self.c("lambda").publish_version(FunctionName=fn, Description=SNAPSHOT)["Version"]

    def _releases(self, fn: str) -> list[dict]:
        """Published versions that are real releases, newest first: CloudRAG X's own pre-change snapshots are
        excluded, otherwise a second rollback would 'restore' the bad state the first one saved."""
        return [v for v in self._versions(fn) if v.get("Description") != SNAPSHOT]

    def _lambda_rollback_deployment(self, r, p):
        fn, lam = r.ident["name"], self.c("lambda")
        cur = lam.get_function_configuration(FunctionName=fn)
        snap = self._snapshot(fn)
        target = next((v for v in self._releases(fn) if v["Version"] != snap
                       and v.get("CodeSha256") != cur.get("CodeSha256")), None)
        if target is None:
            return _fail(f"no earlier published version of {fn} with different code (publish a version per release)")
        loc = lam.get_function(FunctionName=fn, Qualifier=target["Version"])["Code"]["Location"]
        lam.update_function_code(FunctionName=fn, ZipFile=self.fetch_code(loc))
        self._wait_fn(fn)
        return {"ok": True, "message": f"{fn}: code restored from version {target['Version']}",
                "pre_state": {"snapshot_version": snap, "code_sha256": (cur.get("CodeSha256") or "")[:12]},
                "inverse": {"id": "redeploy", "params": {"service": fn, "version": snap, "part": "code"}}}

    def _lambda_rollback_config(self, r, p):
        fn, lam = r.ident["name"], self.c("lambda")
        off = [m for m in lam.list_event_source_mappings(FunctionName=fn).get("EventSourceMappings", [])
               if m.get("State") not in _ON]
        if off:
            for m in off:
                lam.update_event_source_mapping(UUID=m["UUID"], Enabled=True)
            ids = [m["UUID"] for m in off]
            return {"ok": True, "message": f"{fn}: re-enabled {len(ids)} event source mapping(s)",
                    "pre_state": {"disabled_mappings": ids},
                    "inverse": {"id": "set_event_source", "params": {"service": fn, "uuids": ids, "enabled": False}}}
        cur = _lambda_cfg(lam.get_function_configuration(FunctionName=fn))
        snap = self._snapshot(fn)
        target = None
        for v in self._releases(fn):
            if v["Version"] == snap:
                continue
            cfg = _lambda_cfg(lam.get_function_configuration(FunctionName=fn, Qualifier=v["Version"]))
            if cfg != cur:
                target = (v["Version"], cfg)
                break
        if target is None:
            return _fail(f"no earlier published version of {fn} with a different configuration")
        lam.update_function_configuration(FunctionName=fn, **target[1])
        self._wait_fn(fn)
        changed = sorted(k for k in cur if cur[k] != target[1][k])
        return {"ok": True, "message": f"{fn}: configuration ({', '.join(changed)}) restored from version {target[0]}",
                "pre_state": {"snapshot_version": snap},
                "inverse": {"id": "redeploy", "params": {"service": fn, "version": snap, "part": "config"}}}

    def _lambda_redeploy(self, r, p):
        fn, lam, ver = r.ident["name"], self.c("lambda"), str(p["version"])
        if p.get("part") == "code":
            loc = lam.get_function(FunctionName=fn, Qualifier=ver)["Code"]["Location"]
            lam.update_function_code(FunctionName=fn, ZipFile=self.fetch_code(loc))
        else:
            lam.update_function_configuration(
                FunctionName=fn, **_lambda_cfg(lam.get_function_configuration(FunctionName=fn, Qualifier=ver)))
        self._wait_fn(fn)
        return {"ok": True, "message": f"{fn}: {p.get('part', 'config')} restored from version {ver}"}

    def _lambda_set_event_source(self, r, p):
        lam = self.c("lambda")
        for u in p["uuids"]:
            lam.update_event_source_mapping(UUID=u, Enabled=bool(p["enabled"]))
        return {"ok": True, "message": f"{r.key}: event source mapping(s) {'enabled' if p['enabled'] else 'disabled'}"}

    # ------------------------------------------------------------------ DynamoDB
    def _ddb_rollback_config(self, r, p):
        table, ddb = r.ident["name"], self.c("dynamodb")
        prov = ddb.describe_table(TableName=table)["Table"].get("ProvisionedThroughput") or {}
        cur = {"rcu": prov.get("ReadCapacityUnits"), "wcu": prov.get("WriteCapacityUnits")}
        if not cur["rcu"]:
            return _fail(f"{table} is on-demand; there is no provisioned capacity to restore")
        prev = self._last_capacity_change(table)
        if prev is None:
            return _fail(f"no recorded capacity change for {table} in the last 24 h")
        new = {"rcu": prev.get("rcu") or cur["rcu"], "wcu": prev.get("wcu") or cur["wcu"]}
        if new == cur:
            return _fail(f"{table} already has the capacity it had before the last change")
        self._set_capacity(table, new)
        return {"ok": True, "message": f"{table}: capacity {cur['rcu']}/{cur['wcu']} -> {new['rcu']}/{new['wcu']} RCU/WCU",
                "pre_state": cur, "inverse": {"id": "set_config", "params": {"service": table, **cur}}}

    def _ddb_set_config(self, r, p):
        self._set_capacity(r.ident["name"], {"rcu": int(p["rcu"]), "wcu": int(p["wcu"])})
        return {"ok": True, "message": f"{r.key}: capacity set to {p['rcu']}/{p['wcu']} RCU/WCU"}

    def _set_capacity(self, table: str, cap: dict) -> None:
        ddb = self.c("dynamodb")
        ddb.update_table(TableName=table, ProvisionedThroughput={"ReadCapacityUnits": int(cap["rcu"]),
                                                                 "WriteCapacityUnits": int(cap["wcu"])})
        if self.wait:
            for _ in range(60):
                if ddb.describe_table(TableName=table)["Table"].get("TableStatus") == "ACTIVE":
                    return
                time.sleep(5)

    def _last_capacity_change(self, table: str) -> dict | None:
        if self.store is None or self.env_id is None:
            return None
        now = datetime.now(UTC)
        for ch in sorted(self.store.changes(self.env_id, now - timedelta(hours=24), now + timedelta(minutes=5), table),
                         key=lambda c: c.ts, reverse=True):
            if ch.kind == "config" and ({"rcu", "wcu"} & set(ch.before or {})):
                return ch.before
        return None

    # ------------------------------------------------------------------ ECS
    def _ecs_svc(self, r) -> dict:
        return self.c("ecs").describe_services(cluster=r.ident["cluster"], services=[r.ident["name"]])["services"][0]

    def _ecs_rollback_deployment(self, r, p):
        ecs = self.c("ecs")
        cur = self._ecs_svc(r)["taskDefinition"]
        fam, rev = cur.rsplit("/", 1)[-1].rsplit(":", 1)
        arns = ecs.list_task_definitions(familyPrefix=fam, sort="DESC").get("taskDefinitionArns", [])
        prev = next((a for a in arns if int(a.rsplit(":", 1)[-1]) < int(rev)), None)
        if prev is None:
            return _fail(f"{r.key}: no earlier revision of task definition {fam}")
        ecs.update_service(cluster=r.ident["cluster"], service=r.ident["name"], taskDefinition=prev)
        return {"ok": True, "message": f"{r.key}: task definition {fam}:{rev} -> {prev.rsplit('/', 1)[-1]}",
                "pre_state": {"task_definition": cur},
                "inverse": {"id": "redeploy", "params": {"service": r.key, "task_definition": cur}}}

    def _ecs_redeploy(self, r, p):
        self.c("ecs").update_service(cluster=r.ident["cluster"], service=r.ident["name"],
                                     taskDefinition=p["task_definition"])
        return {"ok": True, "message": f"{r.key}: task definition set to {p['task_definition'].rsplit('/', 1)[-1]}"}

    def _ecs_scale_service(self, r, p):
        prev = self._ecs_svc(r)["desiredCount"]
        self.c("ecs").update_service(cluster=r.ident["cluster"], service=r.ident["name"],
                                     desiredCount=int(p["replicas"]))
        return {"ok": True, "message": f"{r.key}: desired count {prev} -> {p['replicas']}",
                "pre_state": {"replicas": prev},
                "inverse": {"id": "set_replicas", "params": {"service": r.key, "replicas": prev}}}

    _ecs_set_replicas = _ecs_scale_service

    def _ecs_restart_service(self, r, p):
        self.c("ecs").update_service(cluster=r.ident["cluster"], service=r.ident["name"], forceNewDeployment=True)
        return {"ok": True, "message": f"{r.key}: new deployment forced (tasks replaced)"}

    # ------------------------------------------------------------------ Auto Scaling groups
    def _asg_scale_service(self, r, p):
        asg = self.c("autoscaling")
        g = asg.describe_auto_scaling_groups(AutoScalingGroupNames=[r.ident["name"]])["AutoScalingGroups"][0]
        n = int(p["replicas"])
        if n > g["MaxSize"] or n < g["MinSize"]:
            return _fail(f"{r.key}: {n} is outside the group's MinSize..MaxSize ({g['MinSize']}..{g['MaxSize']})")
        asg.set_desired_capacity(AutoScalingGroupName=r.ident["name"], DesiredCapacity=n, HonorCooldown=False)
        return {"ok": True, "message": f"{r.key}: desired capacity {g['DesiredCapacity']} -> {n}",
                "pre_state": {"replicas": g["DesiredCapacity"]},
                "inverse": {"id": "set_replicas", "params": {"service": r.key, "replicas": g["DesiredCapacity"]}}}

    _asg_set_replicas = _asg_scale_service

    def _asg_restart_service(self, r, p):
        rid = self.c("autoscaling").start_instance_refresh(AutoScalingGroupName=r.ident["name"])["InstanceRefreshId"]
        return {"ok": True, "message": f"{r.key}: instance refresh {rid} started"}
