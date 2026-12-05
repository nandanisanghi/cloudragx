"""AWS connector against moto (mocked AWS APIs, no account, no network)."""

import io
import json
import zipfile
from datetime import UTC, datetime, timedelta

import pytest

boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")

from cloudragx.connectors.aws import AwsConnector, LiveAwsSource  # noqa: E402

REGION = "us-east-1"


def _zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("handler.py", "def handler(e, c):\n    return 1\n")
    return buf.getvalue()


@pytest.fixture
def account(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with moto.mock_aws():
        ec2 = boto3.client("ec2", REGION)
        vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
        sub1 = ec2.create_subnet(VpcId=vpc, CidrBlock="10.0.1.0/24", AvailabilityZone="us-east-1a")["Subnet"]["SubnetId"]
        sub2 = ec2.create_subnet(VpcId=vpc, CidrBlock="10.0.2.0/24", AvailabilityZone="us-east-1b")["Subnet"]["SubnetId"]
        app_sg = ec2.create_security_group(GroupName="app", Description="app", VpcId=vpc)["GroupId"]
        db_sg = ec2.create_security_group(GroupName="db", Description="db", VpcId=vpc)["GroupId"]
        ec2.authorize_security_group_ingress(GroupId=db_sg, IpPermissions=[
            {"IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432, "UserIdGroupPairs": [{"GroupId": app_sg}]}])
        ec2.create_launch_template(LaunchTemplateName="web-lt", LaunchTemplateData={
            "ImageId": "ami-12c6146b", "InstanceType": "t3.micro", "SecurityGroupIds": [app_sg]})
        elb = boto3.client("elbv2", REGION)
        lb = elb.create_load_balancer(Name="shop-alb", Subnets=[sub1, sub2], SecurityGroups=[app_sg])["LoadBalancers"][0]
        tg = elb.create_target_group(Name="web-tg", Protocol="HTTP", Port=80, VpcId=vpc)["TargetGroups"][0]
        elb.create_listener(LoadBalancerArn=lb["LoadBalancerArn"], Protocol="HTTP", Port=80,
                            DefaultActions=[{"Type": "forward", "TargetGroupArn": tg["TargetGroupArn"]}])
        asg = boto3.client("autoscaling", REGION)
        asg.create_auto_scaling_group(AutoScalingGroupName="web", MinSize=2, MaxSize=4, DesiredCapacity=2,
                                      LaunchTemplate={"LaunchTemplateName": "web-lt", "Version": "1"},
                                      VPCZoneIdentifier=f"{sub1},{sub2}", TargetGroupARNs=[tg["TargetGroupArn"]],
                                      Tags=[{"Key": "cloudragx:kind", "Value": "service", "PropagateAtLaunch": True}])
        rds = boto3.client("rds", REGION)
        db = rds.create_db_instance(DBInstanceIdentifier="orders-db", Engine="postgres", DBInstanceClass="db.t3.micro",
                                    AllocatedStorage=100, MasterUsername="u", MasterUserPassword="password123",
                                    VpcSecurityGroupIds=[db_sg])["DBInstance"]
        sqs = boto3.client("sqs", REGION)
        jobs = sqs.create_queue(QueueName="jobs")["QueueUrl"]
        events = sqs.create_queue(QueueName="events")["QueueUrl"]
        jobs_arn = sqs.get_queue_attributes(QueueUrl=jobs, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        iam = boto3.client("iam", REGION)
        role = iam.create_role(RoleName="fn", AssumeRolePolicyDocument="{}")["Role"]["Arn"]
        lam = boto3.client("lambda", REGION)
        lam.create_function(FunctionName="worker", Runtime="python3.12", Role=role, Handler="handler.handler",
                            Code={"ZipFile": _zip()}, Environment={"Variables": {
                                "OUT_QUEUE": events, "DB_HOST": db["Endpoint"]["Address"] if db.get("Endpoint") else "x",
                                "API_TOKEN": "secret-value-never-stored"}})
        lam.create_event_source_mapping(EventSourceArn=jobs_arn, FunctionName="worker")
        yield {"lb": lb, "db_host": (db.get("Endpoint") or {}).get("Address"), "events": events}


def test_discovery_maps_resources_and_dependencies(account):
    c = AwsConnector(LiveAwsSource(REGION), REGION)
    inv = c.discover()
    kinds = {n["key"]: n["kind"] for n in inv["nodes"]}
    assert kinds["shop-alb"] == "api_gateway" and kinds["web"] == "service" and kinds["orders-db"] == "database"
    assert kinds["jobs"] == "message_queue" and kinds["worker"] == "worker"
    assert not any(k.startswith("i-") for k in kinds)  # ASG instances are collapsed into the group
    edges = {(e["src"], e["dst"], e["kind"]): e["attrs"] for e in inv["edges"]}
    assert ("shop-alb", "web", "calls") in edges  # ALB -> target group -> ASG
    assert edges[("web", "orders-db", "calls")]["inferred"] == "security_group"
    assert ("worker", "jobs", "consumes_from") in edges
    assert edges[("worker", "events", "publishes_to")]["inferred"] == "env"
    worker = next(n for n in inv["nodes"] if n["key"] == "worker")
    assert "secret-value-never-stored" not in str(inv) and "API_TOKEN" in worker["attrs"]["config"]["env_vars"]
    web = next(n for n in inv["nodes"] if n["key"] == "web")
    assert web["attrs"]["replicas"] == 2 and web["attrs"]["version"] == "web-lt:1"


def test_metrics_backfill_then_incremental(account):
    cw = boto3.client("cloudwatch", REGION)
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    for i in range(10):
        ts = now - timedelta(minutes=10 - i)
        cw.put_metric_data(Namespace="AWS/RDS", MetricData=[
            {"MetricName": "CPUUtilization", "Dimensions": [{"Name": "DBInstanceIdentifier", "Value": "orders-db"}],
             "Timestamp": ts, "Value": 20.0 + i},
            {"MetricName": "FreeStorageSpace", "Dimensions": [{"Name": "DBInstanceIdentifier", "Value": "orders-db"}],
             "Timestamp": ts, "Value": 75 * 2**30}])
        cw.put_metric_data(Namespace="AWS/SQS", MetricData=[
            {"MetricName": "ApproximateNumberOfMessagesVisible", "Dimensions": [{"Name": "QueueName", "Value": "jobs"}],
             "Timestamp": ts, "Value": float(i * 10)}])
    c = AwsConnector(LiveAwsSource(REGION), REGION)
    c.discover()
    m, logs, ch = c.collect(now + timedelta(seconds=30))
    by = {}
    for p in m:
        by.setdefault((p.service, p.metric), []).append(p.value)
    assert len(by[("orders-db", "cpu")]) == 10 and by[("orders-db", "cpu")][-1] == 29.0  # 3 h backfill
    assert by[("orders-db", "disk")][-1] == pytest.approx(25.0)  # 75 of 100 GiB free
    assert by[("jobs", "queue_depth")][-1] == 90.0
    assert by[("web", "replicas")] == [2.0]
    m2, _, _ = c.collect(now + timedelta(seconds=90))
    assert not [p for p in m2 if p.metric == "cpu"]  # nothing re-emitted


def test_changes_from_discovery_diffs(account):
    c = AwsConnector(LiveAwsSource(REGION), REGION)
    c.discover()
    c.collect()
    boto3.client("autoscaling", REGION).update_auto_scaling_group(AutoScalingGroupName="web", DesiredCapacity=3)
    boto3.client("lambda", REGION).update_function_configuration(FunctionName="worker", MemorySize=256)
    c.discover()
    _, _, ch = c.collect()
    kinds = sorted((x.service, x.kind) for x in ch)
    assert ("web", "scale") in kinds and ("worker", "config") in kinds


def test_cost_estimate_and_cap(account):
    c = AwsConnector(LiveAwsSource(REGION), REGION, max_metrics=3)
    c.discover()
    est = c.monthly_cost_estimate(60)
    assert est["metrics_per_poll"] == 3 and est["usd_per_month"] == round(3 * 43200 / 1000 * 0.01, 2)


def test_api_creates_aws_environment(account, tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDRAGX_DATABASE_URL", f"sqlite:///{tmp_path}/t.db")
    from fastapi.testclient import TestClient

    from cloudragx.api.app import create_app
    from cloudragx.core.config import Settings

    app = create_app(Settings())
    with TestClient(app) as c:
        tok = c.post("/api/v1/auth/login", json={"email": "admin@cloudragx.local", "password": "admin12345"}).json()["access_token"]
        h = {"authorization": f"Bearer {tok}"}
        bad = c.post("/api/v1/environments", json={"name": "a", "mode": "observed", "aws": {"region": "nowhere"}}, headers=h)
        assert bad.status_code == 422
        r = c.post("/api/v1/environments", json={"name": "aws", "mode": "observed", "start": False,
                                                 "aws": {"region": REGION, "interval_s": 60}}, headers=h)
        assert r.status_code == 201, r.text
        env = r.json()
        assert env["mutability"] == "read_only" and env["aws_cost_estimate"]["metrics_per_poll"] > 0
        app.state.runtimes.get(env["id"]).step()
        g = c.get(f"/api/v1/digital-twin/{env['id']}/graph", headers=h).json()
        assert {"shop-alb", "web", "orders-db", "worker", "jobs"} <= {n["key"] for n in g["nodes"]}
        assert c.post(f"/api/v1/environments/{env['id']}/jump", headers=h).status_code == 409


def test_observed_aws_incident_from_lambda_deploy(account):
    """CloudWatch baseline -> the worker function gets new code and starts failing -> incident: root worker,
    bad deployment, recommendation (roll back) not executed."""
    from sqlalchemy import select

    from cloudragx.analyzers.base import PipelineConfig
    from cloudragx.core.bootstrap import ensure_org, seed_knowledge
    from cloudragx.db.base import Database
    from cloudragx.db.models import Environment, Execution, Incident
    from cloudragx.incidents.engine import EngineOptions
    from cloudragx.runtime.observed_runtime import ObservedRuntime
    from cloudragx.telemetry.store import MemoryStore

    cw = boto3.client("cloudwatch", REGION)
    base = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=90)
    rnd = __import__("random").Random(4)
    dims = [{"Name": "FunctionName", "Value": "worker"}]
    for i in range(85):
        ts = base + timedelta(minutes=i)
        n = 600 + rnd.randint(-30, 30)
        err = rnd.randint(0, 2) if i < 70 else int(n * 0.35)
        cw.put_metric_data(Namespace="AWS/Lambda", MetricData=[
            {"MetricName": "Invocations", "Dimensions": dims, "Timestamp": ts, "Value": n},
            {"MetricName": "Errors", "Dimensions": dims, "Timestamp": ts, "Value": err}])
    db = Database("sqlite://")
    db.create_all()
    with db.session() as s:
        org = ensure_org(s)
        seed_knowledge(s, org)
        env = Environment(org_id=org.id, name="aws", mode="observed", mutability="read_only")
        s.add(env)
        s.flush()
        org_id, env_id = org.id, env.id
    rt = ObservedRuntime(db, MemoryStore(), org_id, env_id, AwsConnector(LiveAwsSource(REGION), REGION),
                         PipelineConfig("live"), EngineOptions(seed=1, detect_every=1), interval_s=60)
    for i in range(60, 84):
        if i == 69:
            boto3.client("lambda", REGION).update_function_code(FunctionName="worker", ZipFile=_zip() + b"\x00")
        rt.step(base + timedelta(minutes=i, seconds=30))
    with db.session() as s:
        incs = list(s.scalars(select(Incident).where(Incident.env_id == env_id)))
        assert len(incs) == 1, [i.title for i in incs]
        inc = incs[0]
        assert inc.root_node_key == "worker" and inc.fault_class == "bad_deployment", inc.title
        assert inc.status == "ESCALATED" and inc.details["recommendation"]["id"] == "rollback_deployment"
        assert s.scalar(select(Execution.id).where(Execution.incident_id == inc.id)) is None


def _more_services(acc):
    """ECS service behind the ALB (port 8080), DynamoDB table, REST API -> Lambda, HTTP API -> ALB listener."""
    ec2, elb = boto3.client("ec2", REGION), boto3.client("elbv2", REGION)
    lb = acc["lb"]
    vpc = lb["VpcId"]
    tg = elb.create_target_group(Name="api-tg", Protocol="HTTP", Port=8080, VpcId=vpc, TargetType="ip")["TargetGroups"][0]
    listener = elb.create_listener(LoadBalancerArn=lb["LoadBalancerArn"], Protocol="HTTP", Port=8080,
                                   DefaultActions=[{"Type": "forward", "TargetGroupArn": tg["TargetGroupArn"]}])["Listeners"][0]
    sg = ec2.create_security_group(GroupName="api", Description="api", VpcId=vpc)["GroupId"]
    ddb = boto3.client("dynamodb", REGION)
    table = ddb.create_table(TableName="orders", BillingMode="PROVISIONED",
                             ProvisionedThroughput={"ReadCapacityUnits": 50, "WriteCapacityUnits": 50},
                             AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                             KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}])["TableDescription"]
    ecs = boto3.client("ecs", REGION)
    ecs.create_cluster(clusterName="prod")
    td = ecs.register_task_definition(family="api", cpu="256", memory="512", networkMode="awsvpc",
                                      containerDefinitions=[{"name": "app", "image": "shop/api:1.0", "essential": True,
                                                             "environment": [{"name": "TABLE", "value": "orders"},
                                                                             {"name": "OUT_QUEUE", "value": acc["events"]},
                                                                             {"name": "DB_PASSWORD", "value": "hunter2-never-stored"}]}])
    subnets = [s["SubnetId"] for s in ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc]}])["Subnets"]]
    ecs.create_service(cluster="prod", serviceName="api", taskDefinition=td["taskDefinition"]["taskDefinitionArn"],
                       desiredCount=3, launchType="FARGATE",
                       loadBalancers=[{"targetGroupArn": tg["TargetGroupArn"], "containerName": "app", "containerPort": 8080}],
                       networkConfiguration={"awsvpcConfiguration": {"subnets": subnets, "securityGroups": [sg]}})
    fn_arn = boto3.client("lambda", REGION).get_function(FunctionName="worker")["Configuration"]["FunctionArn"]
    gw = boto3.client("apigateway", REGION)
    api = gw.create_rest_api(name="public-api")
    root = gw.get_resources(restApiId=api["id"])["items"][0]["id"]
    gw.put_method(restApiId=api["id"], resourceId=root, httpMethod="POST", authorizationType="NONE")
    gw.put_integration(restApiId=api["id"], resourceId=root, httpMethod="POST", type="AWS_PROXY", integrationHttpMethod="POST",
                       uri=f"arn:aws:apigateway:{REGION}:lambda:path/2015-03-31/functions/{fn_arn}/invocations")
    v2 = boto3.client("apigatewayv2", REGION)
    http = v2.create_api(Name="mobile-api", ProtocolType="HTTP")
    v2.create_integration(ApiId=http["ApiId"], IntegrationType="HTTP_PROXY", IntegrationMethod="ANY",
                          IntegrationUri=listener["ListenerArn"], ConnectionType="VPC_LINK", ConnectionId="vl-1",
                          PayloadFormatVersion="1.0")
    return {"table": table, "http_api": http["ApiId"]}


def test_ecs_dynamodb_api_gateway_discovery(account):
    _more_services(account)
    c = AwsConnector(LiveAwsSource(REGION), REGION)
    inv = c.discover()
    nodes = {n["key"]: n for n in inv["nodes"]}
    assert nodes["api"]["kind"] == "service" and nodes["api"]["attrs"]["replicas"] == 3
    assert nodes["api"]["attrs"]["version"] == "shop/api:1.0"
    assert nodes["orders"]["kind"] == "database" and nodes["orders"]["attrs"]["config"]["billing"] == "PROVISIONED"
    assert nodes["public-api"]["kind"] == "api_gateway" and nodes["mobile-api"]["kind"] == "api_gateway"
    edges = {(e["src"], e["dst"], e["kind"]) for e in inv["edges"]}
    assert ("shop-alb", "api", "calls") in edges  # ALB -> ip target group -> ECS service
    assert ("api", "orders", "calls") in edges  # table name in the task's env
    assert ("api", "events", "publishes_to") in edges
    assert ("public-api", "worker", "calls") in edges  # REST Lambda proxy integration
    assert ("mobile-api", "shop-alb", "calls") in edges  # HTTP API private integration to the ALB listener
    assert "hunter2-never-stored" not in json.dumps(inv)
    assert set(nodes["api"]["attrs"]["config"]["env"]) == {"app.TABLE", "app.OUT_QUEUE", "app.DB_PASSWORD"}
    plan = {(k, m) for k, m, _ in c.metric_queries()}
    assert {("api", "cpu"), ("api", "memory"), ("api", "_requests"), ("web", "_errors"), ("orders", "_rcu"),
            ("public-api", "_requests"), ("mobile-api", "p95_ms")} <= plan  # ALB target groups give per-service traffic


def test_dynamodb_and_api_gateway_metrics(account):
    acc = _more_services(account)
    cw = boto3.client("cloudwatch", REGION)
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    for i in range(5):
        ts = now - timedelta(minutes=5 - i)
        t = [{"Name": "TableName", "Value": "orders"}]
        cw.put_metric_data(Namespace="AWS/DynamoDB", MetricData=[
            {"MetricName": "ConsumedReadCapacityUnits", "Dimensions": t, "Timestamp": ts, "Value": 2400.0},
            {"MetricName": "ConsumedWriteCapacityUnits", "Dimensions": t, "Timestamp": ts, "Value": 600.0},
            {"MetricName": "ReadThrottleEvents", "Dimensions": t, "Timestamp": ts, "Value": 30.0 if i == 4 else 0.0}])
        a = [{"Name": "ApiId", "Value": acc["http_api"]}]
        cw.put_metric_data(Namespace="AWS/ApiGateway", MetricData=[
            {"MetricName": "Count", "Dimensions": a, "Timestamp": ts, "Value": 1200.0},
            {"MetricName": "5xx", "Dimensions": a, "Timestamp": ts, "Value": 12.0}])
        e = [{"Name": "ClusterName", "Value": "prod"}, {"Name": "ServiceName", "Value": "api"}]
        cw.put_metric_data(Namespace="AWS/ECS", MetricData=[
            {"MetricName": "MemoryUtilization", "Dimensions": e, "Timestamp": ts, "Value": 40.0 + i}])
    c = AwsConnector(LiveAwsSource(REGION), REGION)
    c.discover()
    m, _, _ = c.collect(now + timedelta(seconds=30))
    by = {}
    for p in m:
        by.setdefault((p.service, p.metric), []).append(p.value)
    assert by[("orders", "rps")][0] == 50.0  # 3000 capacity units per minute
    assert by[("orders", "saturation")][0] == 0.5  # of 100 provisioned units/s
    assert by[("orders", "error_rate")][-1] == pytest.approx(30 / 3030, rel=1e-3)
    assert by[("mobile-api", "rps")][0] == 20.0 and by[("mobile-api", "error_rate")][0] == 0.01
    assert by[("api", "memory")][-1] == 44.0 and by[("api", "replicas")] == [0.0]  # moto runs no tasks


def test_observed_aws_incident_from_ecs_image_deploy(account):
    """ECS service behind the ALB: a new task-definition revision with a new image -> the ALB's 5xx rise ->
    incident rooted at the ECS service (bad deployment), rollback recommended, not executed."""
    from sqlalchemy import select

    from cloudragx.analyzers.base import PipelineConfig
    from cloudragx.core.bootstrap import ensure_org, seed_knowledge
    from cloudragx.db.base import Database
    from cloudragx.db.models import Environment, Execution, Incident
    from cloudragx.incidents.engine import EngineOptions
    from cloudragx.runtime.observed_runtime import ObservedRuntime
    from cloudragx.telemetry.store import MemoryStore

    _more_services(account)
    ecs = boto3.client("ecs", REGION)
    cw = boto3.client("cloudwatch", REGION)
    base = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=90)
    rnd = __import__("random").Random(5)
    lb_dim = account["lb"]["LoadBalancerArn"].split(":loadbalancer/", 1)[-1]
    tg_arn = boto3.client("elbv2", REGION).describe_target_groups(Names=["api-tg"])["TargetGroups"][0]["TargetGroupArn"]
    lbd = [{"Name": "LoadBalancer", "Value": lb_dim}]
    tgd = [{"Name": "TargetGroup", "Value": tg_arn.rsplit(":", 1)[-1]}, *lbd]
    for i in range(85):
        ts = base + timedelta(minutes=i)
        n = 3000 + rnd.randint(-100, 100)
        err = rnd.randint(0, 3) if i < 70 else int(n * 0.3)
        for d, k in ((lbd, 1.6), (tgd, 1.0)):  # the ALB also serves the healthy web group
            cw.put_metric_data(Namespace="AWS/ApplicationELB", MetricData=[
                {"MetricName": "RequestCount", "Dimensions": d, "Timestamp": ts, "Value": n * k},
                {"MetricName": "HTTPCode_Target_5XX_Count", "Dimensions": d, "Timestamp": ts, "Value": err}])
    db = Database("sqlite://")
    db.create_all()
    with db.session() as s:
        org = ensure_org(s)
        seed_knowledge(s, org)
        env = Environment(org_id=org.id, name="aws", mode="observed", mutability="read_only")
        s.add(env)
        s.flush()
        org_id, env_id = org.id, env.id
    rt = ObservedRuntime(db, MemoryStore(), org_id, env_id, AwsConnector(LiveAwsSource(REGION), REGION),
                         PipelineConfig("live"), EngineOptions(seed=1, detect_every=1), interval_s=60)
    for i in range(60, 84):
        if i == 69:
            td = ecs.register_task_definition(family="api", cpu="256", memory="512", networkMode="awsvpc",
                                              containerDefinitions=[{"name": "app", "image": "shop/api:1.1", "essential": True,
                                                                     "environment": [{"name": "TABLE", "value": "orders"}]}])
            ecs.update_service(cluster="prod", service="api", taskDefinition=td["taskDefinition"]["taskDefinitionArn"])
        rt.step(base + timedelta(minutes=i, seconds=30))
    with db.session() as s:
        incs = list(s.scalars(select(Incident).where(Incident.env_id == env_id)))
        assert len(incs) == 1, [i.title for i in incs]
        inc = incs[0]
        assert inc.root_node_key == "api" and inc.fault_class == "bad_deployment", inc.title
        assert inc.status == "ESCALATED" and inc.details["recommendation"]["id"] == "rollback_deployment"
        assert s.scalar(select(Execution.id).where(Execution.incident_id == inc.id)) is None
