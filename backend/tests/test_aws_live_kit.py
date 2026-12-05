"""The live AWS test kit (deploy/aws-live) against moto: the stack it deploys, what CloudRAG X's connector sees of
it, that each fault really changes AWS and is undone, and the scorer. No account, no network.

moto's CloudFormation does not implement AWS::ApiGatewayV2::*, so the HTTP API is created with direct calls that
mirror the template; everything else comes from the template itself.
"""

import importlib.util
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")

from cloudragx.connectors.aws import AwsConnector, LiveAwsSource  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
REGION = "us-east-1"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "deploy" / "aws-live" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


kit = _load("kit")
score = _load("score_live")


def _refs(x, out):
    if isinstance(x, dict):
        for k, v in x.items():
            if k == "Ref":
                out.add(v)
            elif k == "Fn::GetAtt":
                out.add(v[0])
            elif k == "Fn::Sub":
                out.update(re.findall(r"\$\{([A-Za-z0-9]+)\}", v))
            else:
                _refs(v, out)
    elif isinstance(x, list):
        for v in x:
            _refs(v, out)
    return out


def test_template_references_resolve_and_inline_code_fits():
    t = kit.build_template("p")
    names = set(t["Resources"])
    for r in t["Resources"].values():
        for dep in r.get("DependsOn", []):
            assert dep in names
    assert _refs(t, set()) <= names  # every Ref / GetAtt / ${...} names a resource
    for r in t["Resources"].values():
        if r["Type"] == "AWS::Lambda::Function":
            assert len(r["Properties"]["Code"]["ZipFile"]) < 4096  # CloudFormation's inline limit


def test_policy_file_matches_docs():
    docs = (ROOT / "docs" / "aws.md").read_text()
    block = re.search(r"```json\n(.*?)```", docs, re.S).group(1)
    assert json.loads(block) == json.loads((ROOT / "deploy" / "aws-live" / "cloudragx-readonly-policy.json").read_text())


@pytest.fixture
def stack(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with moto.mock_aws():
        s = boto3.Session(region_name=REGION)
        s.client("cloudformation").create_stack(StackName=kit.stack_name(kit.DEFAULT_PREFIX),
                                                TemplateBody=json.dumps(kit.build_template()),
                                                Capabilities=["CAPABILITY_IAM"])
        o = kit.outputs(s, kit.DEFAULT_PREFIX)
        v2 = s.client("apigatewayv2")  # the template's HttpApi + Integration, which moto's CloudFormation skips
        api = v2.create_api(Name=o["HttpApiName"], ProtocolType="HTTP")
        arn = s.client("lambda").get_function(FunctionName=o["ApiFunctionName"])["Configuration"]["FunctionArn"]
        v2.create_integration(ApiId=api["ApiId"], IntegrationType="AWS_PROXY", IntegrationUri=arn,
                              PayloadFormatVersion="2.0")
        lam = s.client("lambda")  # moto's CloudFormation also drops Lambda tags; apply the template's
        for res in kit.build_template()["Resources"].values():
            if res["Type"] == "AWS::Lambda::Function":
                p = res["Properties"]
                fn_arn = lam.get_function(FunctionName=p["FunctionName"])["Configuration"]["FunctionArn"]
                lam.tag_resource(Resource=fn_arn, Tags={t["Key"]: t["Value"] for t in p["Tags"]})
        yield s, o


def test_connector_sees_the_intended_graph(stack):
    _, o = stack
    inv = AwsConnector(LiveAwsSource(REGION), REGION).discover()
    kinds = {n["key"]: n["kind"] for n in inv["nodes"]}
    assert kinds == {"crx-live-http": "api_gateway", "crx-live-api": "service", "crx-live-orders": "database",
                     "crx-live-events": "message_queue", "crx-live-worker": "worker"}
    edges = {(e["src"], e["dst"], e["kind"]) for e in inv["edges"]}
    assert edges == {("crx-live-http", "crx-live-api", "calls"), ("crx-live-api", "crx-live-orders", "calls"),
                     ("crx-live-api", "crx-live-events", "publishes_to"),
                     ("crx-live-worker", "crx-live-events", "consumes_from"),
                     ("crx-live-worker", "crx-live-orders", "calls")}
    # ground-truth roots are node keys CloudRAG X uses
    assert {o[f["root"]] for f in kit.FAULTS.values()} <= set(kinds)
    crit = {n["key"]: n["attrs"]["criticality"] for n in inv["nodes"]}
    assert crit["crx-live-api"] == crit["crx-live-orders"] == 0.9


def test_each_fault_changes_aws_and_restore_undoes_it(stack, tmp_path):
    s, o = stack
    gt = tmp_path / "gt.jsonl"
    lam, ddb = s.client("lambda"), s.client("dynamodb")

    def state():
        cfg = lam.get_function_configuration(FunctionName=o["ApiFunctionName"])
        return {"sha": cfg["CodeSha256"], "env": sorted(cfg["Environment"]["Variables"]),
                "wcu": ddb.describe_table(TableName=o["TableName"])["Table"]["ProvisionedThroughput"]["WriteCapacityUnits"],
                "esm": lam.get_event_source_mapping(UUID=o["MappingId"])["State"]}

    before = state()
    expect = {"bad-deploy": "sha", "slow-config": "env", "ddb-throttle": "wcu", "consumer-stop": "esm"}
    for fault, field in expect.items():
        fid = kit.inject(s, kit.DEFAULT_PREFIX, fault, gt, log=lambda *_: None)
        hit = state()
        assert hit[field] != before[field], fault
        assert {k: v for k, v in hit.items() if k != field} == {k: v for k, v in before.items() if k != field}
        kit.restore(s, kit.DEFAULT_PREFIX, fault, gt, fid, log=lambda *_: None)
        after = state()
        if field == "sha":  # restore re-uploads the good code; the hash differs from CloudFormation's inline zip
            assert after["sha"] != hit["sha"]
            before["sha"] = after["sha"]
        assert after == before, fault
    faults, _ = score.load_ground_truth(gt)
    assert [f["fault"] for f in faults] == list(expect)
    assert all(f["restored_at"] for f in faults)
    assert {f["root"] for f in faults} == {"crx-live-api", "crx-live-orders", "crx-live-worker"}


def test_deploy_and_config_faults_show_up_as_change_events(stack, tmp_path):
    s, _ = stack
    c = AwsConnector(LiveAwsSource(REGION), REGION)
    c.discover()
    c.collect()
    kit.inject(s, kit.DEFAULT_PREFIX, "bad-deploy", tmp_path / "gt.jsonl", log=lambda *_: None)
    kit.inject(s, kit.DEFAULT_PREFIX, "slow-config", tmp_path / "gt.jsonl", log=lambda *_: None)
    c.discover()
    _, _, ch = c.collect()
    assert {("crx-live-api", "deploy"), ("crx-live-api", "config")} <= {(x.service, x.kind) for x in ch}


def test_validate_command_only_validates(monkeypatch, capsys):
    # moto's validate_template needs cfn-lint, which the backend does not depend on, so a fake client records calls
    calls = []

    class Client:
        def __init__(self, svc):
            self.svc = svc

        def __getattr__(self, op):
            def call(**kw):
                calls.append((self.svc, op, kw))
                if op == "get_caller_identity":
                    return {"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/dev"}
                return {"Capabilities": ["CAPABILITY_IAM"]}
            return call

    class Sess:
        region_name = REGION

        def client(self, svc):
            return Client(svc)

    monkeypatch.setattr(kit, "session", lambda profile, region: Sess())
    kit.main(["validate"])
    assert "template valid" in capsys.readouterr().out
    assert [(svc, op) for svc, op, _ in calls] == [("cloudformation", "validate_template"), ("sts", "get_caller_identity")]
    assert json.loads(calls[0][2]["TemplateBody"]) == kit.build_template()


def test_schedule_is_seeded_and_complete():
    a, b = kit.schedule(2, seed=1), kit.schedule(2, seed=1)
    assert a == b and sorted(a) == sorted(list(kit.FAULTS) * 2)


def test_guard_refuses_without_yes(stack, capsys):
    with pytest.raises(SystemExit) as e:
        kit.main(["inject", "bad-deploy"])
    assert "Refusing without --yes" in str(e.value)


def test_scorer_matching_and_false_alarms(tmp_path):
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    iso = lambda d: d.isoformat()  # noqa: E731
    gt = tmp_path / "gt.jsonl"
    gt.write_text("\n".join(json.dumps(r) for r in [
        {"event": "control", "start": iso(t0 - timedelta(minutes=30)), "end": iso(t0)},
        {"event": "inject", "fault_id": "a", "fault": "bad-deploy", "root": "crx-live-api",
         "expected_class": "bad_deployment", "valid_fixes": ["rollback_deployment"], "injected_at": iso(t0)},
        {"event": "restore", "fault_id": "a", "fault": "bad-deploy", "restored_at": iso(t0 + timedelta(minutes=15))},
        {"event": "inject", "fault_id": "b", "fault": "consumer-stop", "root": "crx-live-worker",
         "expected_class": "queue_backlog", "valid_fixes": [], "injected_at": iso(t0 + timedelta(minutes=45))},
        {"event": "restore", "fault_id": "b", "fault": "consumer-stop",
         "restored_at": iso(t0 + timedelta(minutes=60))},
    ]))
    faults, controls = score.load_ground_truth(gt)
    incidents = [
        {"id": "i0", "detected_at": iso(t0 - timedelta(minutes=10)), "root_node_key": "crx-live-orders"},  # control
        {"id": "i1", "detected_at": iso(t0 + timedelta(minutes=5)), "root_node_key": "crx-live-api",
         "fault_class": "bad_deployment"},
        {"id": "i2", "detected_at": iso(t0 + timedelta(minutes=50)), "root_node_key": "crx-live-events",
         "fault_class": "queue_backlog"},
    ]
    details = {
        "i1": {"hypotheses": [{"rank": 1, "node_key": "crx-live-api"}],
               "options": [{"rank": 1, "action": {"id": "rollback_deployment", "params": {"service": "crx-live-api"}}}]},
        "i2": {"hypotheses": [{"rank": 1, "node_key": "crx-live-events"}, {"rank": 2, "node_key": "crx-live-worker"}],
               "options": []},
    }
    rows = score.match(faults, incidents, details)
    assert rows[0]["root_top1"] and rows[0]["fix_ok"] and rows[0]["detection_delay_s"] == 300
    assert not rows[1]["root_top1"] and rows[1]["root_top3"] and rows[1]["fix_ok"] is None
    fas = score.false_alarms(faults, controls, incidents)
    assert [f["incident_id"] for f in fas] == ["i0"] and fas[0]["in_control_window"]
    summ = score.summarise(rows, fas)
    assert summ["root_top1"] == 0.5 and summ["root_top3"] == 1.0 and summ["false_alarms_in_control"] == 1
