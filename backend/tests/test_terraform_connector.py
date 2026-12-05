"""Terraform connector: parsing tfstate v4 and `terraform show -json`, declared edges, no secret values kept, and
drift against the live-kit stack on moto."""

import json

import pytest

from cloudragx.connectors import terraform as tfm

try:  # the moto stack fixture of the live-kit tests (skipped there when boto3/moto are missing)
    from test_aws_live_kit import REGION, kit, stack
except pytest.skip.Exception:
    REGION = kit = stack = None

ACCT = "123456789012"
Q_URL = f"https://sqs.us-east-1.amazonaws.com/{ACCT}/crx-live-events"
Q_ARN = f"arn:aws:sqs:us-east-1:{ACCT}:crx-live-events"
T_ARN = f"arn:aws:dynamodb:us-east-1:{ACCT}:table/crx-live-orders"
API_ARN = f"arn:aws:lambda:us-east-1:{ACCT}:function:crx-live-api"
WORKER_ARN = f"arn:aws:lambda:us-east-1:{ACCT}:function:crx-live-worker"


def _res(type_, name, attrs, deps=(), module=None):
    r = {"mode": "managed", "type": type_, "name": name, "provider": 'provider["registry.terraform.io/hashicorp/aws"]',
         "instances": [{"schema_version": 0, "attributes": attrs, "dependencies": list(deps)}]}
    if module:
        r["module"] = module
    return r


def kit_state(wcu=10, ghost=False):
    res = [
        _res("aws_dynamodb_table", "orders", {"name": "crx-live-orders", "arn": T_ARN, "read_capacity": 5,
                                              "write_capacity": wcu, "billing_mode": "PROVISIONED"}),
        _res("aws_sqs_queue", "events", {"name": "crx-live-events", "arn": Q_ARN, "url": Q_URL, "id": Q_URL}),
        _res("aws_lambda_function", "api", {
            "function_name": "crx-live-api", "arn": API_ARN, "memory_size": 128, "timeout": 10,
            "environment": [{"variables": {"TABLE": "crx-live-orders", "QUEUE_URL": Q_URL,
                                           "API_TOKEN": "s3cret-never-kept"}}]},
             deps=["aws_dynamodb_table.orders", "aws_sqs_queue.events", "aws_iam_role.lambda"]),
        _res("aws_lambda_function", "worker", {
            "function_name": "crx-live-worker", "arn": WORKER_ARN, "memory_size": 128, "timeout": 10,
            "environment": [{"variables": {"TABLE": "crx-live-orders"}}]},
             deps=["aws_dynamodb_table.orders"]),
        _res("aws_lambda_event_source_mapping", "worker", {"function_name": WORKER_ARN, "event_source_arn": Q_ARN,
                                                           "uuid": "u-1"}),
        _res("aws_iam_role", "lambda", {"name": "crx-live-role", "arn": f"arn:aws:iam::{ACCT}:role/crx-live-role"}),
        {"mode": "data", "type": "aws_caller_identity", "name": "me", "instances": [{"attributes": {"id": ACCT}}]},
    ]
    if ghost:
        res.append(_res("aws_sqs_queue", "ghost", {"name": "crx-live-ghost", "arn": Q_ARN + "-ghost"},
                        module="module.extra"))
    return {"version": 4, "terraform_version": "1.9.0", "serial": 3, "lineage": "x", "outputs": {}, "resources": res}


def test_state_v4_becomes_declared_nodes_and_edges():
    inv = tfm.inventory(tfm.parse_state(kit_state(ghost=True)))
    kinds = {n["key"]: n["kind"] for n in inv["nodes"]}
    assert kinds == {"crx-live-orders": "database", "crx-live-events": "message_queue", "crx-live-api": "service",
                     "crx-live-worker": "worker", "crx-live-ghost": "message_queue"}
    edges = {(e["src"], e["dst"], e["kind"]): e["attrs"]["via"] for e in inv["edges"]}
    assert edges == {("crx-live-api", "crx-live-orders", "calls"): "environment",
                     ("crx-live-api", "crx-live-events", "publishes_to"): "environment",
                     ("crx-live-worker", "crx-live-orders", "calls"): "environment",
                     ("crx-live-worker", "crx-live-events", "consumes_from"): "aws_lambda_event_source_mapping"}
    ghost = next(n for n in inv["nodes"] if n["key"] == "crx-live-ghost")
    assert ghost["attrs"]["tf_address"] == "module.extra.aws_sqs_queue.ghost"
    assert "s3cret" not in json.dumps(inv)  # env values are matched, never kept


def test_depends_on_gives_an_edge_when_nothing_else_does():
    st = kit_state()
    st["resources"][3]["instances"][0]["attributes"]["environment"] = []
    edges = {(e["src"], e["dst"]): e["attrs"]["via"] for e in tfm.inventory(tfm.parse_state(st))["edges"]}
    assert edges[("crx-live-worker", "crx-live-orders")] == "depends_on"


def test_show_json_format_and_bad_version():
    show = {"format_version": "1.0", "values": {"root_module": {"resources": [
        {"address": "aws_sqs_queue.events", "mode": "managed", "type": "aws_sqs_queue", "name": "events",
         "values": {"name": "crx-live-events", "arn": Q_ARN}}],
        "child_modules": [{"resources": [{"address": "module.db.aws_dynamodb_table.t", "mode": "managed",
                                          "type": "aws_dynamodb_table", "name": "t",
                                          "values": {"name": "crx-live-orders", "write_capacity": 10}}]}]}}}
    keys = {n["key"]: n["attrs"]["tf_address"] for n in tfm.inventory(tfm.parse_state(show))["nodes"]}
    assert keys == {"crx-live-events": "aws_sqs_queue.events", "crx-live-orders": "module.db.aws_dynamodb_table.t"}
    with pytest.raises(ValueError):
        tfm.parse_state({"version": 3, "modules": []})


def test_drift_rules():
    declared = tfm.inventory(tfm.parse_state(kit_state(ghost=True)))
    observed = [{"key": "crx-live-orders", "attrs": {"config": {"rcu": 5, "wcu": 1}}},
                {"key": "crx-live-api", "attrs": {"config": {"memory_mb": 256, "timeout_s": 10}}},
                {"key": "crx-live-worker", "attrs": {"config": {"memory_mb": 128}}},
                {"key": "crx-live-events", "attrs": {}},
                {"key": "crx-live-http", "attrs": {}}, {"key": "other-queue", "attrs": {}}]
    d = tfm.drift(declared, observed, {"crx-live-http": "apigw", "other-queue": "sqs"})
    got = {(x["key"], x["type"], x.get("field")) for x in d}
    assert got == {("crx-live-orders", "config", "wcu"), ("crx-live-api", "config", "memory_mb"),
                   ("crx-live-ghost", "missing", None), ("other-queue", "unmanaged", None)}
    w = next(x for x in d if x.get("field") == "wcu")
    assert (w["terraform"], w["observed"]) == (10, 1) and "1 in AWS but 10 in Terraform" in w["message"]


@pytest.mark.skipif(stack is None, reason="boto3/moto not installed")
def test_live_kit_drift_on_moto(stack, tmp_path):  # noqa: F811
    from cloudragx.connectors.aws import AwsConnector, LiveAwsSource

    s, o = stack
    state = tmp_path / "terraform.tfstate"
    state.write_text(json.dumps(kit_state()))
    conn = AwsConnector(LiveAwsSource(REGION), REGION, terraform_state=str(state))
    conn.discover()
    _, logs, _ = conn.collect()
    assert conn.drift == []  # the API Gateway is not flagged: this state manages no API Gateway type
    assert all(x.severity == "INFO" for x in logs if x.message.startswith("Terraform drift"))  # context at connect
    assert conn.resources["crx-live-api"].attrs["tf_address"] == "aws_lambda_function.api"
    kit.inject(s, kit.DEFAULT_PREFIX, "ddb-throttle", tmp_path / "gt.jsonl", log=lambda *_: None)
    conn.discover()
    _, logs, _ = conn.collect()
    warn = [x for x in logs if x.severity == "WARN" and x.message.startswith("Terraform drift")]
    assert [x.service for x in warn] == ["crx-live-orders"] and "wcu is 1 in AWS but 10" in warn[0].message
