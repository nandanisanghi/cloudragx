"""Live AWS test kit for CloudRAG X's read-only AWS connector.

Deploys a small, cheap test application into a **sandbox** AWS account, drives traffic at it, injects known faults,
and records ground truth (what was broken, where, when, and which fix is right). CloudRAG X watches the account
with its own read-only identity; ``score_live.py`` then compares its incidents with the ground truth.

    HTTP API  ->  <prefix>-api (Lambda)  ->  <prefix>-orders (DynamoDB)
                         |
                         v
                  <prefix>-events (SQS)  ->  <prefix>-worker (Lambda)  ->  <prefix>-orders

Every command that changes AWS needs ``--yes`` and prints the account and region first. Faults only touch the
resources this stack created (looked up from its CloudFormation outputs). Use an admin/deploy profile here, never the
read-only profile CloudRAG X uses. See README.md for the full protocol, cost and cleanup.
"""

from __future__ import annotations

import argparse
import io
import json
import random
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE / "app"
DEFAULT_PREFIX = "crx-live"
DEFAULT_GT = Path("ground_truth.jsonl")


# ----------------------------------------------------------------------------------------------------- template
def build_template(prefix: str = DEFAULT_PREFIX) -> dict:
    api_code = (APP / "api.py").read_text()
    worker_code = (APP / "worker.py").read_text()
    # cloudragx:remediate=true opts a resource in to approved fixes (the AWS actuator refuses untagged resources)
    tag = lambda crit: [{"Key": "cloudragx:criticality", "Value": crit}, {"Key": "cloudragx-live-kit", "Value": prefix},  # noqa: E731
                        {"Key": "cloudragx:remediate", "Value": "true"}]

    def fn(name: str, code: str, env: dict, crit: str, log_group: str) -> dict:
        return {"Type": "AWS::Lambda::Function", "DependsOn": [log_group], "Properties": {
            "FunctionName": f"{prefix}-{name}", "Runtime": "python3.12", "Handler": "index.handler",
            "Role": {"Fn::GetAtt": ["LambdaRole", "Arn"]}, "Timeout": 10, "MemorySize": 128,
            "Code": {"ZipFile": code}, "Environment": {"Variables": env}, "Tags": tag(crit)}}

    def logs(name: str) -> dict:  # explicit log groups so Lambda logs expire after a day
        return {"Type": "AWS::Logs::LogGroup",
                "Properties": {"LogGroupName": f"/aws/lambda/{prefix}-{name}", "RetentionInDays": 1}}

    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": "CloudRAG X live AWS test application (sandbox only; delete with kit.py teardown)",
        "Resources": {
            "OrdersTable": {"Type": "AWS::DynamoDB::Table", "Properties": {
                "TableName": f"{prefix}-orders", "BillingMode": "PROVISIONED",
                "AttributeDefinitions": [{"AttributeName": "order_id", "AttributeType": "S"}],
                "KeySchema": [{"AttributeName": "order_id", "KeyType": "HASH"}],
                "ProvisionedThroughput": {"ReadCapacityUnits": 5, "WriteCapacityUnits": 10}, "Tags": tag("0.9")}},
            "EventsQueue": {"Type": "AWS::SQS::Queue", "Properties": {
                "QueueName": f"{prefix}-events", "VisibilityTimeout": 60, "MessageRetentionPeriod": 86400,
                "Tags": tag("0.6")}},
            "LambdaRole": {"Type": "AWS::IAM::Role", "Properties": {
                "AssumeRolePolicyDocument": {"Version": "2012-10-17", "Statement": [{
                    "Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]},
                "ManagedPolicyArns": ["arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"],
                "Policies": [{"PolicyName": "app", "PolicyDocument": {"Version": "2012-10-17", "Statement": [
                    {"Effect": "Allow", "Action": ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:GetItem"],
                     "Resource": {"Fn::GetAtt": ["OrdersTable", "Arn"]}},
                    {"Effect": "Allow", "Action": ["sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage",
                                                   "sqs:GetQueueAttributes"],
                     "Resource": {"Fn::GetAtt": ["EventsQueue", "Arn"]}}]}}]}},
            "ApiLogs": logs("api"),
            "WorkerLogs": logs("worker"),
            "ApiFunction": fn("api", api_code, {"TABLE_NAME": {"Ref": "OrdersTable"}, "QUEUE_URL": {"Ref": "EventsQueue"}},
                              "0.9", "ApiLogs"),
            "WorkerFunction": fn("worker", worker_code, {"TABLE_NAME": {"Ref": "OrdersTable"}}, "0.6", "WorkerLogs"),
            "WorkerMapping": {"Type": "AWS::Lambda::EventSourceMapping", "Properties": {
                "EventSourceArn": {"Fn::GetAtt": ["EventsQueue", "Arn"]}, "FunctionName": {"Ref": "WorkerFunction"},
                "BatchSize": 10, "Enabled": True}},
            "HttpApi": {"Type": "AWS::ApiGatewayV2::Api", "Properties": {
                "Name": f"{prefix}-http", "ProtocolType": "HTTP", "Tags": {"cloudragx-live-kit": prefix}}},
            "ApiIntegration": {"Type": "AWS::ApiGatewayV2::Integration", "Properties": {
                "ApiId": {"Ref": "HttpApi"}, "IntegrationType": "AWS_PROXY",
                "IntegrationUri": {"Fn::GetAtt": ["ApiFunction", "Arn"]}, "PayloadFormatVersion": "2.0"}},
            "OrdersRoute": {"Type": "AWS::ApiGatewayV2::Route", "Properties": {
                "ApiId": {"Ref": "HttpApi"}, "RouteKey": "POST /orders",
                "Target": {"Fn::Join": ["/", ["integrations", {"Ref": "ApiIntegration"}]]}}},
            "DefaultStage": {"Type": "AWS::ApiGatewayV2::Stage", "Properties": {
                "ApiId": {"Ref": "HttpApi"}, "StageName": "$default", "AutoDeploy": True}},
            "ApiInvokePermission": {"Type": "AWS::Lambda::Permission", "Properties": {
                "Action": "lambda:InvokeFunction", "FunctionName": {"Ref": "ApiFunction"},
                "Principal": "apigateway.amazonaws.com",
                "SourceArn": {"Fn::Sub": "arn:${AWS::Partition}:execute-api:${AWS::Region}:${AWS::AccountId}:${HttpApi}/*"}}},
        },
        "Outputs": {
            "ApiUrl": {"Value": {"Fn::Sub": "https://${HttpApi}.execute-api.${AWS::Region}.${AWS::URLSuffix}/orders"}},
            "HttpApiName": {"Value": f"{prefix}-http"},
            "ApiFunctionName": {"Value": {"Ref": "ApiFunction"}},
            "WorkerFunctionName": {"Value": {"Ref": "WorkerFunction"}},
            "TableName": {"Value": {"Ref": "OrdersTable"}},
            "QueueUrl": {"Value": {"Ref": "EventsQueue"}},
            "QueueName": {"Value": {"Fn::GetAtt": ["EventsQueue", "QueueName"]}},
            "MappingId": {"Value": {"Ref": "WorkerMapping"}},
        },
    }


def stack_name(prefix: str) -> str:
    return f"{prefix}-app"


# ----------------------------------------------------------------------------------------------------- AWS helpers
def session(profile: str | None, region: str):
    import boto3

    return boto3.Session(profile_name=profile, region_name=region)


def who(sess) -> str:
    ident = sess.client("sts").get_caller_identity()
    return f"account {ident['Account']} as {ident['Arn']} in {sess.region_name}"


def outputs(sess, prefix: str) -> dict:
    st = sess.client("cloudformation").describe_stacks(StackName=stack_name(prefix))["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in st.get("Outputs", [])}


def code_zip(source: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("index.py", source.read_text())
    return buf.getvalue()


def _wait_lambda(lam, name: str) -> None:
    lam.get_waiter("function_updated_v2").wait(FunctionName=name)


def _set_env(lam, name: str, add: dict | None = None, remove: tuple[str, ...] = ()) -> None:
    env = (lam.get_function_configuration(FunctionName=name).get("Environment") or {}).get("Variables", {})
    env = {k: v for k, v in env.items() if k not in remove}
    env.update(add or {})
    lam.update_function_configuration(FunctionName=name, Environment={"Variables": env})
    _wait_lambda(lam, name)


def publish_baseline(sess, prefix: str) -> dict:
    """Publish the known-good code+config of both functions as a version: the AWS actuator rolls back to it."""
    o, lam = outputs(sess, prefix), sess.client("lambda")
    return {o[k]: lam.publish_version(FunctionName=o[k], Description="known-good baseline (kit deploy)")["Version"]
            for k in ("ApiFunctionName", "WorkerFunctionName")}


# ----------------------------------------------------------------------------------------------------- faults
# Each fault: which CloudRAG X node is the root (its node key = the AWS resource name), the fault class a perfect
# diagnosis would name, the catalog actions that are a correct fix, and how to inject / restore it.
def _bad_deploy(sess, o, on):
    lam = sess.client("lambda")
    lam.update_function_code(FunctionName=o["ApiFunctionName"], ZipFile=code_zip(APP / ("api_bad.py" if on else "api.py")))
    _wait_lambda(lam, o["ApiFunctionName"])


def _slow_config(sess, o, on):
    lam = sess.client("lambda")
    if on:  # a *new* variable, so discovery sees a config change (it tracks variable names, never values)
        _set_env(lam, o["ApiFunctionName"], add={"SLOW_MS": "2500"})
    else:
        _set_env(lam, o["ApiFunctionName"], remove=("SLOW_MS",))


def _ddb_throttle(sess, o, on):
    ddb = sess.client("dynamodb")
    ddb.update_table(TableName=o["TableName"], ProvisionedThroughput={
        "ReadCapacityUnits": 5, "WriteCapacityUnits": 1 if on else 10})
    ddb.get_waiter("table_exists").wait(TableName=o["TableName"])
    for _ in range(60):  # table_exists returns while the update is still in progress
        if ddb.describe_table(TableName=o["TableName"])["Table"]["TableStatus"] == "ACTIVE":
            return
        time.sleep(5)


def _consumer_stop(sess, o, on):
    lam = sess.client("lambda")
    lam.update_event_source_mapping(UUID=o["MappingId"], Enabled=not on)


FAULTS = {
    "bad-deploy": {"root": "ApiFunctionName", "expected_class": "bad_deployment",
                   "valid_fixes": ["rollback_deployment"], "apply": _bad_deploy,
                   "what": "deploy a release of the API function that fails ~40 % of requests"},
    "slow-config": {"root": "ApiFunctionName", "expected_class": "latency_regression",
                    "valid_fixes": ["rollback_config"], "apply": _slow_config,
                    "what": "add SLOW_MS=2500 to the API function's configuration (2.5 s per request)"},
    "ddb-throttle": {"root": "TableName", "expected_class": "connection_exhaustion",
                     "valid_fixes": ["rollback_config", "scale_service"], "apply": _ddb_throttle,
                     "what": "cut the orders table's write capacity from 10 to 1 (writes throttle)"},
    "consumer-stop": {"root": "WorkerFunctionName", "expected_class": "queue_backlog",
                      "valid_fixes": ["rollback_config"], "apply": _consumer_stop,
                      "what": "disable the worker's SQS event source mapping (backlog grows); the AWS actuator's "
                              "rollback_config re-enables it"},
}


def record(gt: Path, rec: dict) -> None:
    gt.parent.mkdir(parents=True, exist_ok=True)
    with open(gt, "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def inject(sess, prefix: str, fault: str, gt: Path, log=print) -> str:
    o = outputs(sess, prefix)
    f = FAULTS[fault]
    fid = uuid.uuid4().hex[:12]
    t = now_iso()
    f["apply"](sess, o, True)
    record(gt, {"event": "inject", "fault_id": fid, "fault": fault, "root": o[f["root"]],
                "expected_class": f["expected_class"], "valid_fixes": f["valid_fixes"], "injected_at": t,
                "applied_at": now_iso()})
    log(f"{t} injected {fault} ({f['what']}) at {o[f['root']]}  id={fid}")
    return fid


def restore(sess, prefix: str, fault: str, gt: Path, fault_id: str | None = None, log=print) -> None:
    o = outputs(sess, prefix)
    FAULTS[fault]["apply"](sess, o, False)
    t = now_iso()
    record(gt, {"event": "restore", "fault_id": fault_id, "fault": fault, "restored_at": t})
    log(f"{t} restored {fault}")


def schedule(reps: int, seed: int) -> list[str]:
    order = [f for f in FAULTS for _ in range(reps)]
    random.Random(seed).shuffle(order)
    return order


# ----------------------------------------------------------------------------------------------------- traffic
def traffic(url: str, rps: float, minutes: float, log_path: Path | None = None, stop: threading.Event | None = None):
    """POST /orders at a steady rate. Logs ts,status,latency_ms. Needs no AWS credentials."""
    stop = stop or threading.Event()
    lock = threading.Lock()
    fh = open(log_path, "a") if log_path else None
    counts = {"ok": 0, "err": 0}

    def one():
        t0 = time.time()
        try:
            req = urllib.request.Request(url, data=b"{}", method="POST", headers={"content-type": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                status = r.status
        except urllib.error.HTTPError as e:
            status = e.code
        except Exception:  # timeouts / connection errors count as failures
            status = 0
        ms = (time.time() - t0) * 1000
        with lock:
            counts["ok" if 200 <= status < 300 else "err"] += 1
            if fh:
                fh.write(f"{datetime.now(UTC).isoformat(timespec='milliseconds')},{status},{ms:.1f}\n")

    end = time.time() + minutes * 60
    nxt = time.time()
    last = time.time()
    while time.time() < end and not stop.is_set():
        threading.Thread(target=one, daemon=True).start()
        nxt += 1.0 / rps
        time.sleep(max(0.0, nxt - time.time()))
        if time.time() - last >= 60:
            last = time.time()
            print(f"{now_iso()} traffic ok={counts['ok']} err={counts['err']}", flush=True)
    if fh:
        fh.close()
    return counts


# ----------------------------------------------------------------------------------------------------- CLI
def _guard(args, sess, action: str) -> None:
    print(f"About to {action} in {who(sess)}.")
    if not args.yes:
        sys.exit("Refusing without --yes. This changes AWS resources and can cost money; use a sandbox account.")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="kit.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--profile", help="AWS profile with deploy rights (not CloudRAG X's read-only one)")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--prefix", default=DEFAULT_PREFIX)
    ap.add_argument("--ground-truth", type=Path, default=DEFAULT_GT)
    ap.add_argument("--yes", action="store_true", help="confirm commands that change AWS")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("render", help="print the CloudFormation template")
    sub.add_parser("validate", help="ask CloudFormation to validate the template (read-only, free)")
    sub.add_parser("deploy", help="create the test stack")
    sub.add_parser("info", help="show stack outputs")
    tr = sub.add_parser("traffic", help="send steady traffic to the API")
    tr.add_argument("--rps", type=float, default=2.0)
    tr.add_argument("--minutes", type=float, default=60)
    tr.add_argument("--log", type=Path, default=Path("traffic.csv"))
    for name in ("inject", "restore"):
        p = sub.add_parser(name, help=f"{name} one fault")
        p.add_argument("fault", choices=sorted(FAULTS))
        p.add_argument("--fault-id")
    pr = sub.add_parser("protocol", help="control window, then each fault on/off in a seeded random order")
    pr.add_argument("--reps", type=int, default=2)
    pr.add_argument("--seed", type=int, default=1)
    pr.add_argument("--control-min", type=float, default=30, help="fault-free window first (false-alarm check)")
    pr.add_argument("--on-min", type=float, default=15)
    pr.add_argument("--gap-min", type=float, default=30, help="recovery time between faults")
    pr.add_argument("--dry-run", action="store_true", help="print the schedule only")
    sub.add_parser("teardown", help="delete the test stack")
    args = ap.parse_args(argv)

    if args.cmd == "render":
        print(json.dumps(build_template(args.prefix), indent=2))
        return
    if args.cmd == "traffic":
        sess = session(args.profile, args.region)
        url = outputs(sess, args.prefix)["ApiUrl"]
        print(f"traffic -> {url} at {args.rps}/s for {args.minutes} min, logging to {args.log}")
        print(traffic(url, args.rps, args.minutes, args.log))
        return
    if args.cmd == "protocol" and args.dry_run:
        print(json.dumps(schedule(args.reps, args.seed)))
        return

    sess = session(args.profile, args.region)
    if args.cmd == "validate":
        r = sess.client("cloudformation").validate_template(TemplateBody=json.dumps(build_template(args.prefix)))
        print(f"template valid ({who(sess)}); capabilities needed: {r.get('Capabilities', [])}")
    elif args.cmd == "info":
        print(json.dumps(outputs(sess, args.prefix), indent=2))
    elif args.cmd == "deploy":
        _guard(args, sess, f"create CloudFormation stack {stack_name(args.prefix)}")
        cf = sess.client("cloudformation")
        cf.create_stack(StackName=stack_name(args.prefix), TemplateBody=json.dumps(build_template(args.prefix)),
                        Capabilities=["CAPABILITY_IAM"], Tags=[{"Key": "cloudragx-live-kit", "Value": args.prefix}])
        print("creating stack (about 2 minutes)...")
        cf.get_waiter("stack_create_complete").wait(StackName=stack_name(args.prefix))
        print(f"published baseline versions: {publish_baseline(sess, args.prefix)}")
        print(json.dumps(outputs(sess, args.prefix), indent=2))
    elif args.cmd == "inject":
        _guard(args, sess, f"inject {args.fault}: {FAULTS[args.fault]['what']}")
        inject(sess, args.prefix, args.fault, args.ground_truth)
    elif args.cmd == "restore":
        _guard(args, sess, f"restore {args.fault}")
        restore(sess, args.prefix, args.fault, args.ground_truth, args.fault_id)
    elif args.cmd == "protocol":
        order = schedule(args.reps, args.seed)
        total = args.control_min + len(order) * (args.on_min + args.gap_min)
        _guard(args, sess, f"run {len(order)} faults over about {total / 60:.1f} h: {order}")
        t0 = now_iso()
        time.sleep(args.control_min * 60)
        record(args.ground_truth, {"event": "control", "start": t0, "end": now_iso()})
        for fault in order:
            fid = inject(sess, args.prefix, fault, args.ground_truth)
            try:
                time.sleep(args.on_min * 60)
            finally:  # never leave a fault in place, even on Ctrl-C
                restore(sess, args.prefix, fault, args.ground_truth, fid)
            time.sleep(args.gap_min * 60)
    elif args.cmd == "teardown":
        _guard(args, sess, f"delete CloudFormation stack {stack_name(args.prefix)}")
        cf = sess.client("cloudformation")
        cf.delete_stack(StackName=stack_name(args.prefix))
        cf.get_waiter("stack_delete_complete").wait(StackName=stack_name(args.prefix))
        print("stack deleted")


if __name__ == "__main__":
    main()
