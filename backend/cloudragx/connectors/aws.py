"""Read-only AWS connector (one account, one region): discovery into the twin, CloudWatch metrics, CloudTrail and
discovery-diff changes, and CloudWatch alarms.

Layers, as for Kubernetes:
  * ``AwsSource``: the only code that calls AWS. Describe/List/Get only (see docs/aws.md for the exact IAM policy).
  * ``AwsConnector``: pure mapping from AWS API dicts to twin inventory, metrics, logs and change events.

Credentials come from the standard AWS chain (profile, SSO, instance role). CloudRAG X never stores them.

What becomes what
  Auto Scaling group      service (instances collapsed into it; replicas = InService instances)
  EC2 instance (no ASG)   service
  ALB / NLB               api_gateway; ``calls`` edges to its targets (ASGs, instances, Lambda functions)
  RDS instance            database
  ElastiCache cluster     cache
  Lambda function         service, or worker when it consumes a queue
  SQS queue               message_queue
  ECS service             service (replicas = desired tasks; version = container images)
  DynamoDB table          database
  API Gateway REST / HTTP api_gateway; ``calls`` edges to its integrations (Lambda functions, load balancers)
  Edges also come from Lambda event sources (consumes_from), Lambda / ECS env values that name another resource's
  endpoint, ARN or table (calls / publishes_to), ECS services registered in a load balancer's target group,
  security groups that admit a compute resource into a data store (calls, inferred), and the tag
  ``cloudragx:depends-on`` ("name,name:fronts"). Tags ``cloudragx:kind`` and ``cloudragx:ignore`` override / skip.
  Environment *values* are scanned for endpoints and never stored (ECS config keeps only a hash per variable).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

from cloudragx.telemetry.schema import ChangeEvent, LogRecord, MetricPoint

KNOWN_KINDS = {"api_gateway", "service", "worker", "database", "cache", "message_queue", "external_api"}
PERIOD = 60
BACKFILL = timedelta(hours=3)
PRICE_PER_1000_METRICS = 0.01  # GetMetricData, USD (us-east-1 list price); shown as an estimate only


class AwsSource(Protocol):
    def instances(self) -> list[dict]: ...
    def auto_scaling_groups(self) -> list[dict]: ...
    def load_balancers(self) -> list[dict]: ...
    def target_groups(self) -> list[dict]: ...
    def target_health(self, tg_arn: str) -> list[dict]: ...
    def db_instances(self) -> list[dict]: ...
    def cache_clusters(self) -> list[dict]: ...
    def functions(self) -> list[dict]: ...
    def event_source_mappings(self) -> list[dict]: ...
    def queues(self) -> list[dict]: ...  # [{"QueueUrl", "QueueArn", "Tags"}]
    def security_groups(self) -> list[dict]: ...
    def metric_data(self, queries: list[dict], start: datetime, end: datetime) -> list[dict]: ...
    def trail_events(self, start: datetime, end: datetime) -> list[dict]: ...
    def alarms_in_alarm(self) -> list[dict]: ...
    # optional (a source without them simply reports none)
    def ecs_services(self) -> list[dict]: ...  # DescribeServices item + "clusterName" + "taskDefinitionDetail"
    def dynamodb_tables(self) -> list[dict]: ...  # DescribeTable "Table" item + "Tags"
    def api_gateways(self) -> list[dict]: ...  # {"Id", "Name", "Type": "REST"|"HTTP", "Integrations": [uri],
                                              #  "Deployment": stage deployment id, "Tags"}


def _tags(lst) -> dict:
    if isinstance(lst, dict):
        return lst
    return {t.get("Key", t.get("key")): t.get("Value", t.get("value")) for t in (lst or [])}


@dataclass
class _Res:
    key: str
    kind: str
    rtype: str  # asg | ec2 | lb | rds | cache | lambda | sqs | ecs | ddb | apigw
    ident: dict  # identifiers for metrics / mapping
    attrs: dict
    tags: dict
    sgs: set = field(default_factory=set)


# metric plan per resource type: (namespace, metric name, dimension builder, stat, our metric, transform)
def _target_group_plan(i: dict) -> list[tuple]:
    """Request metrics of the service's (first) ALB target group: its own traffic, errors and latency."""
    if not i.get("lb_tg"):
        return []
    lb_dim, tg_dim = i["lb_tg"]
    d = [{"Name": "TargetGroup", "Value": tg_dim}, {"Name": "LoadBalancer", "Value": lb_dim}]
    ns = "AWS/ApplicationELB"
    return [(ns, "RequestCount", d, "Sum", "_requests"), (ns, "HTTPCode_Target_5XX_Count", d, "Sum", "_errors"),
            (ns, "TargetResponseTime", d, "p95", "p95_ms")]


def _plan(r: _Res) -> list[tuple]:
    i = r.ident
    if r.rtype == "asg":
        d = [{"Name": "AutoScalingGroupName", "Value": i["name"]}]
        return [("AWS/EC2", "CPUUtilization", d, "Average", "cpu")] + _target_group_plan(i)
    if r.rtype == "ec2":
        return [("AWS/EC2", "CPUUtilization", [{"Name": "InstanceId", "Value": i["id"]}], "Average", "cpu")]
    if r.rtype == "lb":
        ns = "AWS/ApplicationELB" if i["type"] == "application" else "AWS/NetworkELB"
        d = [{"Name": "LoadBalancer", "Value": i["dim"]}]
        if i["type"] != "application":
            return [(ns, "ActiveFlowCount", d, "Average", "rps")]
        return [(ns, "RequestCount", d, "Sum", "_requests"), (ns, "HTTPCode_Target_5XX_Count", d, "Sum", "_errors"),
                (ns, "HTTPCode_ELB_5XX_Count", d, "Sum", "_errors2"), (ns, "TargetResponseTime", d, "p95", "p95_ms")]
    if r.rtype == "rds":
        d = [{"Name": "DBInstanceIdentifier", "Value": i["id"]}]
        return [("AWS/RDS", "CPUUtilization", d, "Average", "cpu"), ("AWS/RDS", "DatabaseConnections", d, "Average", "db_connections"),
                ("AWS/RDS", "FreeStorageSpace", d, "Minimum", "_free_storage")]
    if r.rtype == "cache":
        d = [{"Name": "CacheClusterId", "Value": i["id"]}]
        out = [("AWS/ElastiCache", "CPUUtilization", d, "Average", "cpu")]
        if i.get("engine") == "redis":
            out.append(("AWS/ElastiCache", "CacheHitRate", d, "Average", "_hit_pct"))
        return out
    if r.rtype == "lambda":
        d = [{"Name": "FunctionName", "Value": i["name"]}]
        return [("AWS/Lambda", "Invocations", d, "Sum", "_requests"), ("AWS/Lambda", "Errors", d, "Sum", "_errors"),
                ("AWS/Lambda", "Duration", d, "p95", "p95_ms")]
    if r.rtype == "sqs":
        d = [{"Name": "QueueName", "Value": i["name"]}]
        return [("AWS/SQS", "ApproximateNumberOfMessagesVisible", d, "Maximum", "queue_depth")]
    if r.rtype == "ecs":
        d = [{"Name": "ClusterName", "Value": i["cluster"]}, {"Name": "ServiceName", "Value": i["name"]}]
        return [("AWS/ECS", "CPUUtilization", d, "Average", "cpu"),
                ("AWS/ECS", "MemoryUtilization", d, "Average", "memory")] + _target_group_plan(i)
    if r.rtype == "ddb":
        d = [{"Name": "TableName", "Value": i["name"]}]
        return [("AWS/DynamoDB", "ConsumedReadCapacityUnits", d, "Sum", "_rcu"),
                ("AWS/DynamoDB", "ConsumedWriteCapacityUnits", d, "Sum", "_wcu"),
                ("AWS/DynamoDB", "ReadThrottleEvents", d, "Sum", "_throttles"),
                ("AWS/DynamoDB", "WriteThrottleEvents", d, "Sum", "_throttles2")]
    if r.rtype == "apigw":  # REST APIs are dimensioned by name, HTTP APIs by id
        d = [{"Name": "ApiName", "Value": i["name"]}] if i["type"] == "REST" else [{"Name": "ApiId", "Value": i["id"]}]
        five = "5XXError" if i["type"] == "REST" else "5xx"
        return [("AWS/ApiGateway", "Count", d, "Sum", "_requests"), ("AWS/ApiGateway", five, d, "Sum", "_errors"),
                ("AWS/ApiGateway", "Latency", d, "p95", "p95_ms")]
    return []


# CloudTrail write events that discovery diffs cannot see, and how they map to change kinds
TRAIL_KINDS = {
    "AuthorizeSecurityGroupIngress": "config", "RevokeSecurityGroupIngress": "config",
    "ModifyDBParameterGroup": "config", "ModifyCacheParameterGroup": "config", "ModifyListener": "config",
    "ModifyRule": "config", "ModifyTargetGroup": "config", "ModifyTargetGroupAttributes": "config",
    "PutFunctionConcurrency": "config", "SetQueueAttributes": "config", "RebootDBInstance": "restart",
    "RebootCacheCluster": "restart", "RebootInstances": "restart", "StopInstances": "config",
    "UpdateTable": "config", "UpdateTimeToLive": "config", "CreateDeployment": "deploy", "UpdateStage": "config",
    "UpdateIntegration": "config", "UpdateRoute": "config", "UpdateApi": "config",
}


def _env_hash(value) -> str:
    """A short fingerprint of an env value: detects that it changed without keeping the value."""
    return hashlib.sha256(str(value).encode()).hexdigest()[:8]


@dataclass
class AwsConnector:
    source: AwsSource
    region: str
    max_metrics: int = 200
    resources: dict[str, _Res] = field(default_factory=dict)
    workloads_by_key: dict[str, dict] = field(default_factory=dict)
    _prev: dict[str, dict] = field(default_factory=dict)
    _last_ts: dict[tuple[str, str], datetime] = field(default_factory=dict)
    _seen_trail: set[str] = field(default_factory=set)
    _seen_alarms: set[str] = field(default_factory=set)
    _last_collect: datetime | None = None
    sg_members: dict[str, set[str]] = field(default_factory=dict)
    terraform_state: str | None = None  # optional tfstate / show -json path: declared edges + drift
    drift: list[dict] = field(default_factory=list)
    _seen_drift: set[str] = field(default_factory=set)
    # for multi-cloud joins: host names resources answer on, host names their env values point at that are not in
    # this account (names only; values are never kept), and declared dependencies naming no resource here
    endpoints: dict[str, str] = field(default_factory=dict)
    external_hosts: dict[str, set[str]] = field(default_factory=dict)
    unresolved: list[tuple[str, str, str]] = field(default_factory=list)

    # ------------------------------------------------------------------ discovery
    def discover(self) -> dict:
        res: dict[str, _Res] = {}
        id_to_key: dict[str, str] = {}

        def add(r: _Res):
            if r.tags.get("cloudragx:ignore") == "true":
                return
            if r.tags.get("cloudragx:kind") in KNOWN_KINDS:
                r.kind = r.tags["cloudragx:kind"]
            res[r.key] = r

        asgs = self.source.auto_scaling_groups()
        in_asg = {}
        for g in asgs:
            tags = _tags(g.get("Tags"))
            ids = [x["InstanceId"] for x in g.get("Instances", [])]
            for x in ids:
                in_asg[x] = g["AutoScalingGroupName"]
            lt = g.get("LaunchTemplate") or (g.get("MixedInstancesPolicy") or {}).get("LaunchTemplate", {}).get(
                "LaunchTemplateSpecification", {})
            version = f"{lt.get('LaunchTemplateName', lt.get('LaunchTemplateId', 'lc'))}:{lt.get('Version', '$Default')}" if lt else \
                g.get("LaunchConfigurationName", "")
            in_service = sum(1 for x in g.get("Instances", []) if x.get("LifecycleState") == "InService")
            add(_Res(g["AutoScalingGroupName"], "service", "asg", {"name": g["AutoScalingGroupName"], "instances": ids,
                                                                    "tgs": g.get("TargetGroupARNs", [])},
                     {"replicas": g.get("DesiredCapacity", 0), "in_service": in_service, "version": version,
                      "config": {"min": g.get("MinSize"), "max": g.get("MaxSize")}, "aws_type": "autoscaling_group"}, tags))
            id_to_key[g["AutoScalingGroupARN"]] = id_to_key[g["AutoScalingGroupName"]] = g["AutoScalingGroupName"]
        for inst in self.source.instances():
            if inst.get("State", {}).get("Name") in ("terminated", "shutting-down"):
                continue
            iid = inst["InstanceId"]
            sgs = {s["GroupId"] for s in inst.get("SecurityGroups", [])}
            if iid in in_asg:
                key = in_asg[iid]
                if key in res:
                    res[key].sgs |= sgs
                id_to_key[iid] = key
                continue
            tags = _tags(inst.get("Tags"))
            key = tags.get("Name") or iid
            add(_Res(key, "service", "ec2", {"id": iid}, {"replicas": 1, "version": inst.get("ImageId", ""),
                                                           "config": {"instance_type": inst.get("InstanceType")},
                                                           "aws_type": "ec2_instance", "state": inst["State"]["Name"]},
                     tags, sgs))
            id_to_key[iid] = key
        for f in self.source.functions():
            tags = _tags(f.get("Tags"))
            vpc = f.get("VpcConfig") or {}
            add(_Res(f["FunctionName"], "service", "lambda", {"name": f["FunctionName"], "arn": f["FunctionArn"],
                                                               "env": (f.get("Environment") or {}).get("Variables", {})},
                     {"version": (f.get("CodeSha256") or "")[:12], "runtime": f.get("Runtime"),
                      "config": {"memory_mb": f.get("MemorySize"), "timeout_s": f.get("Timeout"),
                                 "env_vars": sorted(((f.get("Environment") or {}).get("Variables") or {}).keys())},
                      "aws_type": "lambda_function"}, tags, set(vpc.get("SecurityGroupIds", []))))
            id_to_key[f["FunctionArn"]] = id_to_key[f["FunctionName"]] = f["FunctionName"]
        endpoints: dict[str, str] = {}
        for d in self.source.db_instances():
            tags = _tags(d.get("TagList"))
            key = d["DBInstanceIdentifier"]
            add(_Res(key, "database", "rds", {"id": key}, {
                "version": f"{d.get('Engine')} {d.get('EngineVersion')}", "replicas": 1,
                "config": {"instance_class": d.get("DBInstanceClass"), "allocated_gb": d.get("AllocatedStorage"),
                           "multi_az": d.get("MultiAZ"), "parameter_groups": [p.get("DBParameterGroupName") for p in d.get("DBParameterGroups", [])]},
                "aws_type": "rds_instance", "status": d.get("DBInstanceStatus")}, tags,
                {s["VpcSecurityGroupId"] for s in d.get("VpcSecurityGroups", [])}))
            if (d.get("Endpoint") or {}).get("Address"):
                endpoints[d["Endpoint"]["Address"]] = key
            id_to_key[d.get("DBInstanceArn", key)] = key
        for c in self.source.cache_clusters():
            key = c["CacheClusterId"]
            add(_Res(key, "cache", "cache", {"id": key, "engine": c.get("Engine")}, {
                "version": f"{c.get('Engine')} {c.get('EngineVersion')}", "replicas": c.get("NumCacheNodes", 1),
                "config": {"node_type": c.get("CacheNodeType")}, "aws_type": "elasticache_cluster"}, {},
                {s["SecurityGroupId"] for s in c.get("SecurityGroups", [])}))
            for n in c.get("CacheNodes", []):
                if (n.get("Endpoint") or {}).get("Address"):
                    endpoints[n["Endpoint"]["Address"]] = key
            if (c.get("ConfigurationEndpoint") or {}).get("Address"):
                endpoints[c["ConfigurationEndpoint"]["Address"]] = key
        for q in self.source.queues():
            name = q["QueueUrl"].rstrip("/").rsplit("/", 1)[-1]
            add(_Res(name, "message_queue", "sqs", {"name": name, "url": q["QueueUrl"], "arn": q.get("QueueArn", "")},
                     {"aws_type": "sqs_queue", "config": {"fifo": name.endswith(".fifo")}}, _tags(q.get("Tags"))))
            endpoints[q["QueueUrl"]] = name
            if q.get("QueueArn"):
                id_to_key[q["QueueArn"]] = name
        ecs_tgs: dict[str, str] = {}
        names = {g["AutoScalingGroupName"] for g in asgs}
        for svc in getattr(self.source, "ecs_services", list)():
            if svc.get("status", "ACTIVE") != "ACTIVE":
                continue
            cluster = svc.get("clusterName") or svc.get("clusterArn", "").rsplit("/", 1)[-1]
            name = svc["serviceName"]
            key = name if name not in res and name not in names else f"{cluster}/{name}"
            td = svc.get("taskDefinitionDetail") or {}
            containers = td.get("containerDefinitions", [])
            env = {f"{c.get('name')}.{e['name']}": e.get("value", "") for c in containers for e in c.get("environment", [])}
            net = (svc.get("networkConfiguration") or {}).get("awsvpcConfiguration") or {}
            add(_Res(key, "service", "ecs", {"name": name, "cluster": cluster, "arn": svc.get("serviceArn", ""), "env": env},
                     {"replicas": svc.get("desiredCount", 0), "running": svc.get("runningCount", 0),
                      "version": ",".join(sorted(c.get("image", "") for c in containers)) or
                      svc.get("taskDefinition", "").rsplit("/", 1)[-1],
                      "task_definition": svc.get("taskDefinition", "").rsplit("/", 1)[-1],
                      "config": {"cpu": td.get("cpu"), "memory": td.get("memory"),
                                 "env": {k: _env_hash(v) for k, v in sorted(env.items())}},
                      "aws_type": "ecs_service", "launch_type": svc.get("launchType")},
                     _tags(svc.get("tags")), set(net.get("securityGroups", []))))
            if svc.get("serviceArn"):
                id_to_key[svc["serviceArn"]] = key
            for lbref in svc.get("loadBalancers", []):
                if lbref.get("targetGroupArn"):
                    ecs_tgs[lbref["targetGroupArn"]] = key
        table_names: dict[str, str] = {}
        for t in getattr(self.source, "dynamodb_tables", list)():
            key = t["TableName"]
            prov = t.get("ProvisionedThroughput") or {}
            mode = (t.get("BillingModeSummary") or {}).get("BillingMode", "PROVISIONED" if prov.get("ReadCapacityUnits") else "PAY_PER_REQUEST")
            add(_Res(key, "database", "ddb", {"name": key, "arn": t.get("TableArn", "")},
                     {"replicas": 1, "version": "dynamodb", "aws_type": "dynamodb_table", "status": t.get("TableStatus"),
                      "config": {"billing": mode, "rcu": prov.get("ReadCapacityUnits") or None,
                                 "wcu": prov.get("WriteCapacityUnits") or None,
                                 "gsi": sorted(g["IndexName"] for g in t.get("GlobalSecondaryIndexes", []))}},
                     _tags(t.get("Tags"))))
            if t.get("TableArn"):
                id_to_key[t["TableArn"]] = key
            table_names[key] = key
        apis = getattr(self.source, "api_gateways", list)()
        for a in apis:
            key = a["Name"] if a["Name"] not in res else f"{a['Name']}-{a['Id']}"
            add(_Res(key, "api_gateway", "apigw", {"id": a["Id"], "name": a["Name"], "type": a.get("Type", "REST"),
                                                    "integrations": a.get("Integrations", [])},
                     {"aws_type": f"apigateway_{a.get('Type', 'REST').lower()}_api", "version": a.get("Deployment") or "",
                      "config": {"integrations": len(a.get("Integrations", []))}}, _tags(a.get("Tags"))))
        tg_by_arn = {t["TargetGroupArn"]: t for t in self.source.target_groups()}
        for lb in self.source.load_balancers():
            arn = lb["LoadBalancerArn"]
            dim = arn.split(":loadbalancer/", 1)[-1]
            add(_Res(lb["LoadBalancerName"], "api_gateway", "lb", {"arn": arn, "dim": dim, "type": lb.get("Type", "application")},
                     {"aws_type": f"{lb.get('Type', 'application')}_load_balancer", "scheme": lb.get("Scheme"),
                      "config": {"dns": lb.get("DNSName")}}, {}, set(lb.get("SecurityGroups", []))))
            id_to_key[arn] = lb["LoadBalancerName"]
            if lb.get("DNSName"):
                endpoints[lb["DNSName"]] = lb["LoadBalancerName"]

        edges: dict[tuple, dict] = {}

        def edge(a, b, kind, **attrs):
            if a in res and b in res and a != b:
                edges[(a, b, kind)] = {"src": a, "dst": b, "kind": kind, "attrs": {"fanout": 1.0, **attrs}}

        # load balancer -> targets (via target groups; ASG attachments win over individual instances)
        asg_by_tg = {tg: k for k, r in res.items() if r.rtype == "asg" for tg in r.ident["tgs"]}
        for tg_arn, tg in tg_by_arn.items():
            for lb_arn in tg.get("LoadBalancerArns", []):
                lbk = id_to_key.get(lb_arn)
                if not lbk:
                    continue
                # ECS tasks register by IP; the service says which target group it uses
                svc = asg_by_tg.get(tg_arn) or ecs_tgs.get(tg_arn)
                if svc:
                    edge(lbk, svc, "calls", source="target_group")
                    if res[lbk].ident.get("type") == "application" and svc in res:
                        res[svc].ident.setdefault("lb_tg", (res[lbk].ident["dim"], tg_arn.rsplit(":", 1)[-1]))
                    continue
                for th in self.source.target_health(tg_arn):
                    tid = (th.get("Target") or {}).get("Id", "")
                    if id_to_key.get(tid):
                        edge(lbk, id_to_key[tid], "calls", source="target_group")
        # Lambda event sources: function consumes from queue
        for m in self.source.event_source_mappings():
            fk, qk = id_to_key.get(m.get("FunctionArn", "")), id_to_key.get(m.get("EventSourceArn", ""))
            if fk and qk:
                edge(fk, qk, "consumes_from", source="event_source_mapping")
                res[fk].kind = res[fk].tags.get("cloudragx:kind") or "worker"
                # a disabled consumer is a config change on the function (queue backlog's usual cause)
                state = "enabled" if m.get("State", "Enabled") in ("Enabled", "Enabling", "Updating", "Creating") else "disabled"
                res[fk].attrs.setdefault("config", {}).setdefault("event_sources", {})[qk] = state
        # API Gateway integrations: Lambda ARNs inside the integration URI, load-balancer listeners, URLs
        lb_dims = {r.ident["dim"]: k for k, r in res.items() if r.rtype == "lb"}
        for k, r in res.items():
            if r.rtype != "apigw":
                continue
            for uri in r.ident.get("integrations", []):
                uri = str(uri or "")
                for arn, dst in id_to_key.items():
                    if arn.startswith("arn:aws:lambda:") and arn in uri:
                        edge(k, dst, "calls", source="integration")
                for dim, dst in lb_dims.items():  # listener ARN: ...:listener/app/<name>/<id>/<listener-id>
                    if f"listener/{dim}/" in uri:
                        edge(k, dst, "calls", source="integration")
                for ep, dst in endpoints.items():
                    if ep and ep in uri:
                        edge(k, dst, "calls", source="integration")
        # Lambda / ECS env values naming another resource (values are scanned here and dropped)
        from cloudragx.connectors.cloud_common import hostnames

        self.external_hosts = {}
        for k, r in res.items():
            if r.rtype not in ("lambda", "ecs"):
                continue
            for v in r.ident.pop("env", {}).values():
                v = str(v or "")
                hosts = {h for h in hostnames(v) if not h.endswith(".amazonaws.com")
                         and not any(ep and (h == ep or h in ep) for ep in endpoints)}
                if hosts:
                    self.external_hosts.setdefault(k, set()).update(hosts)
                hits = {dst for ep, dst in endpoints.items() if ep and ep in v}
                hits |= {dst for arn, dst in id_to_key.items() if arn.startswith("arn:") and arn in v}
                if v in table_names:  # DynamoDB tables are usually passed by name
                    hits.add(table_names[v])
                for dst in hits:
                    edge(k, dst, "publishes_to" if res[dst].rtype == "sqs" else "calls", inferred="env")
        # security groups: a compute resource admitted into a data store
        self.sg_members = {}
        for k, r in res.items():
            for sg in r.sgs:
                self.sg_members.setdefault(sg, set()).add(k)
        for sg in self.source.security_groups():
            stores = [k for k in self.sg_members.get(sg["GroupId"], ()) if res[k].rtype in ("rds", "cache")]
            if not stores:
                continue
            for perm in sg.get("IpPermissions", []):
                for pair in perm.get("UserIdGroupPairs", []):
                    for src in self.sg_members.get(pair.get("GroupId"), ()):
                        if res[src].rtype in ("asg", "ec2", "lambda", "ecs"):
                            for st in stores:
                                edge(src, st, "calls", inferred="security_group")
        # declared
        self.unresolved = []
        for k, r in res.items():
            for item in (r.tags.get("cloudragx:depends-on") or "").replace(" ", "").split(","):
                if item:
                    dst, _, ek = item.partition(":")
                    if dst in res:
                        edge(k, dst, ek or "calls", declared=True)
                    else:
                        self.unresolved.append((k, dst, ek or "calls"))
        self.endpoints = {ep.lower(): k for ep, k in endpoints.items() if "/" not in ep}

        declared = None
        if self.terraform_state:
            from cloudragx.connectors import terraform as tfm

            declared = tfm.inventory(tfm.load_state(self.terraform_state))
            for e in declared["edges"]:
                edge(e["src"], e["dst"], e["kind"], declared="terraform", via=e["attrs"]["via"])
            for n in declared["nodes"]:
                if n["key"] in res:
                    res[n["key"]].attrs["tf_address"] = n["attrs"]["tf_address"]

        self.resources = res
        self.workloads_by_key = {k: {"rtype": r.rtype} for k, r in res.items()}
        nodes = [{"key": k, "kind": r.kind, "name": k, "origin": "observed",
                  "attrs": {**r.attrs, "cloud": "aws", "region": self.region, "criticality": float(r.tags.get("cloudragx:criticality", 0.5))}}
                 for k, r in res.items()]
        if declared is not None:
            self.drift = tfm.drift(declared, nodes, {k: r.rtype for k, r in res.items()})
        return {"nodes": nodes, "edges": list(edges.values())}

    # ------------------------------------------------------------------ cost
    def metric_queries(self) -> list[tuple[str, str, dict]]:
        out = []
        for k, r in self.resources.items():
            for ns, name, dims, stat, ours in _plan(r):
                out.append((k, ours, {"Namespace": ns, "MetricName": name, "Dimensions": dims, "Stat": stat}))
        return out[: self.max_metrics]

    def monthly_cost_estimate(self, interval_s: float) -> dict:
        n = len(self.metric_queries())
        polls = 30 * 24 * 3600 / interval_s
        return {"metrics_per_poll": n, "polls_per_month": int(polls),
                "usd_per_month": round(n * polls / 1000 * PRICE_PER_1000_METRICS, 2),
                "note": "GetMetricData list price; other API calls used are free or within free tiers"}

    # ------------------------------------------------------------------ signals
    def collect(self, now: datetime | None = None) -> tuple[list[MetricPoint], list[LogRecord], list[ChangeEvent]]:
        now = now or datetime.now(UTC)
        first = self._last_collect is None
        start = now - BACKFILL if first else min(self._last_collect - timedelta(minutes=5), now - timedelta(minutes=5))
        queries = self.metric_queries()
        metrics = self._metrics(queries, start, now)
        for k, r in self.resources.items():  # instant signals from discovery
            if r.rtype == "asg":
                metrics.append(MetricPoint(now, k, "replicas", float(r.attrs.get("in_service", 0))))
            elif r.rtype == "ecs":
                metrics.append(MetricPoint(now, k, "replicas", float(r.attrs.get("running", 0))))
        changes = self._diff_changes(now) + self._trail(start if not first else now - timedelta(minutes=30), now)
        logs = self._alarms(now, first) + self._drift_logs(now, first)
        self._last_collect = now
        return metrics, logs, changes

    def _metrics(self, queries, start, end) -> list[MetricPoint]:
        if not queries:
            return []
        batch = [{"Id": f"m{i}", "MetricStat": {"Metric": {k: v for k, v in q.items() if k != "Stat"},
                                                   "Period": PERIOD, "Stat": q["Stat"]}, "ReturnData": True}
                 for i, (_, _, q) in enumerate(queries)]
        raw: dict[str, dict[datetime, float]] = {}
        for r in self.source.metric_data(batch, start, end):
            raw[r["Id"]] = dict(zip(r.get("Timestamps", []), r.get("Values", []), strict=False))
        series: dict[tuple[str, str], dict[datetime, float]] = {}
        for i, (key, ours, _) in enumerate(queries):
            series[(key, ours)] = raw.get(f"m{i}", {})
        out: list[MetricPoint] = []
        keys = {k for k, _ in series}
        for key in keys:
            r = self.resources.get(key)
            get = lambda m, key=key: series.get((key, m), {})  # noqa: E731
            if r and r.rtype in ("lb", "lambda", "apigw", "asg", "ecs") and get("_requests"):
                req, err, err2 = get("_requests"), get("_errors"), get("_errors2")
                for ts, n in req.items():
                    e = err.get(ts, 0.0) + err2.get(ts, 0.0)
                    out.append(MetricPoint(ts, key, "rps", n / PERIOD))
                    out.append(MetricPoint(ts, key, "error_rate", (e / n) if n else 0.0))
            for ts, v in get("p95_ms").items():
                out.append(MetricPoint(ts, key, "p95_ms", v * 1000 if r and r.rtype in ("lb", "asg", "ecs") else v))
            for m in ("cpu", "memory", "db_connections", "queue_depth", "rps"):
                if not (r and r.rtype in ("lb", "lambda", "apigw", "asg", "ecs") and m == "rps" and get("_requests")):
                    out += [MetricPoint(ts, key, m, v) for ts, v in get(m).items()]
            if r and r.rtype == "ddb":  # capacity units/s as load; throttled share as errors; use of provisioned
                rcu, wcu, th, th2 = get("_rcu"), get("_wcu"), get("_throttles"), get("_throttles2")
                cfg = r.attrs.get("config", {}) or {}
                prov = (cfg.get("rcu") or 0) + (cfg.get("wcu") or 0)
                for ts in sorted(set(rcu) | set(wcu)):
                    units = rcu.get(ts, 0.0) + wcu.get(ts, 0.0)
                    thr = th.get(ts, 0.0) + th2.get(ts, 0.0)
                    out.append(MetricPoint(ts, key, "rps", units / PERIOD))
                    out.append(MetricPoint(ts, key, "error_rate", thr / (units + thr) if units + thr else 0.0))
                    if prov:
                        out.append(MetricPoint(ts, key, "saturation", units / PERIOD / prov))
            for ts, v in get("_hit_pct").items():
                out.append(MetricPoint(ts, key, "hit_rate", v / 100))
            alloc = (r.attrs.get("config", {}) or {}).get("allocated_gb") if r else None
            for ts, v in get("_free_storage").items():
                if alloc:
                    out.append(MetricPoint(ts, key, "disk", 100 * (1 - v / (alloc * 2**30))))
        # only points newer than what was already written (backfill windows overlap)
        fresh = []
        for p in sorted(out, key=lambda p: p.ts):
            ts = p.ts if p.ts.tzinfo else p.ts.replace(tzinfo=UTC)
            k = (p.service, p.metric)
            if k in self._last_ts and ts <= self._last_ts[k]:
                continue
            self._last_ts[k] = ts
            fresh.append(MetricPoint(ts, p.service, p.metric, round(float(p.value), 5)))
        return fresh

    def _diff_changes(self, now: datetime) -> list[ChangeEvent]:
        out = []
        for k, r in self.resources.items():
            cur = {"version": r.attrs.get("version"), "config": r.attrs.get("config"), "replicas": r.attrs.get("replicas")}
            prev = self._prev.get(k)
            self._prev[k] = cur
            if prev is None:
                continue
            if prev["version"] != cur["version"]:
                out.append(ChangeEvent(now, k, "deploy", f"deploy {k} {prev['version']} -> {cur['version']}",
                                       {"version": prev["version"]}, {"version": cur["version"]}, "aws"))
            if prev["config"] != cur["config"]:
                diff = {x for x in set(prev["config"] or {}) | set(cur["config"] or {})
                        if (prev["config"] or {}).get(x) != (cur["config"] or {}).get(x)}
                b = {x: (prev["config"] or {}).get(x) for x in diff}
                a = {x: (cur["config"] or {}).get(x) for x in diff}
                out.append(ChangeEvent(now, k, "config", f"config {k}: " + ", ".join(f"{x}: {b[x]} -> {a[x]}" for x in sorted(diff)),
                                       b, a, "aws"))
            if prev["replicas"] != cur["replicas"] and r.rtype in ("asg", "ecs"):
                out.append(ChangeEvent(now, k, "scale", f"scale {k} {prev['replicas']} -> {cur['replicas']}",
                                       {"replicas": prev["replicas"]}, {"replicas": cur["replicas"]}, "aws"))
        return out

    def _trail(self, start: datetime, end: datetime) -> list[ChangeEvent]:
        out = []
        for e in self.source.trail_events(start, end):
            name = e.get("EventName", "")
            if name not in TRAIL_KINDS or e.get("EventId") in self._seen_trail:
                continue
            self._seen_trail.add(e.get("EventId"))
            try:
                detail = json.loads(e.get("CloudTrailEvent") or "{}")
            except ValueError:
                detail = {}
            params = detail.get("requestParameters") or {}
            targets = set()
            for rid in [r.get("ResourceName", "") for r in e.get("Resources", [])] + [
                    str(params.get(x, "")) for x in ("groupId", "dBInstanceIdentifier", "cacheClusterId", "functionName",
                                                     "queueUrl", "listenerArn", "targetGroupArn", "tableName",
                                                     "restApiId", "apiId")]:
                if rid in self.sg_members:
                    targets |= self.sg_members[rid]  # a security-group change touches everything using it
                for k, r in self.resources.items():
                    if rid and (rid == k or rid in json.dumps(r.ident)):
                        targets.add(k)
            ts = e.get("EventTime") or end
            ts = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts))
            actor = e.get("Username") or (detail.get("userIdentity") or {}).get("arn", "unknown")
            for k in sorted(targets):
                out.append(ChangeEvent(ts if ts.tzinfo else ts.replace(tzinfo=UTC), k, TRAIL_KINDS[name],
                                       f"{name} on {k} (CloudTrail)", {}, {"event": name}, str(actor)[:120]))
        return out

    def _drift_logs(self, now: datetime, first: bool) -> list[LogRecord]:
        out = []
        for d in self.drift:
            stamp = json.dumps(d, sort_keys=True, default=str)
            if stamp in self._seen_drift or d["key"] not in self.resources and d["type"] != "missing":
                continue
            self._seen_drift.add(stamp)
            # drift present at connect time is context (INFO); drift that appears later is a signal (WARN)
            out.append(LogRecord(now, d["key"], "INFO" if first else "WARN", f"Terraform drift: {d['message']}"[:500],
                                 "Terraform drift: <*>", attrs={"drift": d["type"]}))
        return out

    def _alarms(self, now: datetime, first: bool) -> list[LogRecord]:
        out = []
        for a in self.source.alarms_in_alarm():
            stamp = f"{a.get('AlarmArn')}/{a.get('StateUpdatedTimestamp')}"
            if stamp in self._seen_alarms:
                continue
            self._seen_alarms.add(stamp)
            if first:
                continue  # alarms already firing at connect time are context, not new signals
            dims = {d["Name"]: d["Value"] for d in a.get("Dimensions", [])}
            key = next((k for k, r in self.resources.items() if set(dims.values()) & {json.dumps(r.ident), k,
                        *[str(v) for v in r.ident.values() if isinstance(v, str)]}), None)
            if key:
                ts = a.get("StateUpdatedTimestamp") or now
                out.append(LogRecord(ts if ts.tzinfo else ts.replace(tzinfo=UTC), key, "WARN",
                                     f"CloudWatch alarm {a.get('AlarmName')}: {a.get('StateReason', '')}"[:500],
                                     "CloudWatch alarm <*>: <*>"))
        return out


# ---------------------------------------------------------------------------------------------- live source
class LiveAwsSource:  # pragma: no cover - exercised with moto in tests, against real AWS only with consent
    """boto3, read-only calls only. Credentials from the standard chain; ``profile`` selects a named profile."""

    def __init__(self, region: str, profile: str | None = None):
        import boto3

        self.s = boto3.Session(profile_name=profile, region_name=region)
        self._c = {}

    def c(self, name):
        if name not in self._c:
            self._c[name] = self.s.client(name)
        return self._c[name]

    def _pages(self, client, op, key, **kw):
        out = []
        for page in self.c(client).get_paginator(op).paginate(**kw):
            out += page.get(key, [])
        return out

    def instances(self):
        return [i for r in self._pages("ec2", "describe_instances", "Reservations") for i in r.get("Instances", [])]

    def auto_scaling_groups(self):
        return self._pages("autoscaling", "describe_auto_scaling_groups", "AutoScalingGroups")

    def load_balancers(self):
        return self._pages("elbv2", "describe_load_balancers", "LoadBalancers")

    def target_groups(self):
        return self._pages("elbv2", "describe_target_groups", "TargetGroups")

    def target_health(self, tg_arn):
        return self.c("elbv2").describe_target_health(TargetGroupArn=tg_arn).get("TargetHealthDescriptions", [])

    def db_instances(self):
        return self._pages("rds", "describe_db_instances", "DBInstances")

    def cache_clusters(self):
        return self._pages("elasticache", "describe_cache_clusters", "CacheClusters", ShowCacheNodeInfo=True)

    def functions(self):
        fns = self._pages("lambda", "list_functions", "Functions")
        for f in fns:  # list_functions omits tags
            try:
                f["Tags"] = self.c("lambda").list_tags(Resource=f["FunctionArn"]).get("Tags", {})
            except Exception:
                f["Tags"] = {}
        return fns

    def event_source_mappings(self):
        return self._pages("lambda", "list_event_source_mappings", "EventSourceMappings")

    def queues(self):
        out = []
        for url in self._pages("sqs", "list_queues", "QueueUrls"):
            attrs = self.c("sqs").get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"]).get("Attributes", {})
            tags = self.c("sqs").list_queue_tags(QueueUrl=url).get("Tags", {})
            out.append({"QueueUrl": url, "QueueArn": attrs.get("QueueArn", ""), "Tags": tags})
        return out

    def security_groups(self):
        return self._pages("ec2", "describe_security_groups", "SecurityGroups")

    def metric_data(self, queries, start, end):
        out = []
        for i in range(0, len(queries), 500):
            kw = {"MetricDataQueries": queries[i:i + 500], "StartTime": start, "EndTime": end, "ScanBy": "TimestampAscending"}
            while True:
                r = self.c("cloudwatch").get_metric_data(**kw)
                out += r.get("MetricDataResults", [])
                if not r.get("NextToken"):
                    break
                kw["NextToken"] = r["NextToken"]
        merged: dict[str, dict] = {}
        for r in out:  # pages split one query's points across results
            m = merged.setdefault(r["Id"], {"Id": r["Id"], "Timestamps": [], "Values": []})
            m["Timestamps"] += r.get("Timestamps", [])
            m["Values"] += r.get("Values", [])
        return list(merged.values())

    def trail_events(self, start, end):
        try:
            return self._pages("cloudtrail", "lookup_events", "Events", StartTime=start, EndTime=end,
                               LookupAttributes=[{"AttributeKey": "ReadOnly", "AttributeValue": "false"}])
        except Exception:
            return []  # CloudTrail lookups are optional (missing permission or throttled)

    def alarms_in_alarm(self):
        return self._pages("cloudwatch", "describe_alarms", "MetricAlarms", StateValue="ALARM")

    def ecs_services(self):
        ecs, out, tds = self.c("ecs"), [], {}
        for cluster in self._pages("ecs", "list_clusters", "clusterArns"):
            arns = self._pages("ecs", "list_services", "serviceArns", cluster=cluster)
            for i in range(0, len(arns), 10):  # DescribeServices takes at most 10
                for svc in ecs.describe_services(cluster=cluster, services=arns[i:i + 10], include=["TAGS"]).get("services", []):
                    td = svc.get("taskDefinition", "")
                    if td and td not in tds:
                        tds[td] = ecs.describe_task_definition(taskDefinition=td).get("taskDefinition", {})
                    out.append({**svc, "clusterName": cluster.rsplit("/", 1)[-1], "taskDefinitionDetail": tds.get(td, {})})
        return out

    def dynamodb_tables(self):
        ddb, out = self.c("dynamodb"), []
        for name in self._pages("dynamodb", "list_tables", "TableNames"):
            t = ddb.describe_table(TableName=name)["Table"]
            try:
                t["Tags"] = ddb.list_tags_of_resource(ResourceArn=t["TableArn"]).get("Tags", [])
            except Exception:
                t["Tags"] = []
            out.append(t)
        return out

    def api_gateways(self):
        out = []
        rest, v2 = self.c("apigateway"), self.c("apigatewayv2")
        for a in self._pages("apigateway", "get_rest_apis", "items"):
            uris = []
            for res in self._pages("apigateway", "get_resources", "items", restApiId=a["id"], embed=["methods"]):
                for m in (res.get("resourceMethods") or {}).values():
                    uri = (m.get("methodIntegration") or {}).get("uri")
                    if uri:
                        uris.append(uri)
            stages = rest.get_stages(restApiId=a["id"]).get("item", [])
            out.append({"Id": a["id"], "Name": a["name"], "Type": "REST", "Integrations": uris, "Tags": a.get("tags", {}),
                        "Deployment": ",".join(sorted(f"{s['stageName']}:{s.get('deploymentId', '')}" for s in stages))})
        for a in v2.get_apis().get("Items", []):  # HTTP and WebSocket APIs
            ints = v2.get_integrations(ApiId=a["ApiId"]).get("Items", [])
            stages = v2.get_stages(ApiId=a["ApiId"]).get("Items", [])
            out.append({"Id": a["ApiId"], "Name": a["Name"], "Type": a.get("ProtocolType", "HTTP"),
                        "Integrations": [i.get("IntegrationUri", "") for i in ints], "Tags": a.get("Tags", {}),
                        "Deployment": ",".join(sorted(f"{s['StageName']}:{s.get('DeploymentId', '')}" for s in stages))})
        return out
