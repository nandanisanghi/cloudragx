"""AWS actuator against moto on the live-kit stack: each kit fault is fixed by the action CloudRAG X would recommend,
each fix's inverse undoes it, and the safety locks (opt-in tag, enabled flag, approval-only policy) hold."""

import base64
import hashlib
import io
import zipfile

import pytest

boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")

from test_aws_live_kit import REGION, kit, stack  # noqa: E402,F401  (shared moto stack fixture)

from cloudragx.actions import policy  # noqa: E402
from cloudragx.actions.aws_actuator import AwsActuator  # noqa: E402
from cloudragx.connectors.aws import AwsConnector, LiveAwsSource  # noqa: E402
from cloudragx.telemetry.store import MemoryStore  # noqa: E402


def _zip(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("index.py", text)
    return buf.getvalue()


def _sha(b: bytes) -> str:
    return base64.b64encode(hashlib.sha256(b).digest()).decode()


@pytest.fixture
def kitenv(stack, tmp_path):  # noqa: F811
    s, o = stack
    ddb = s.client("dynamodb")
    arn = ddb.describe_table(TableName=o["TableName"])["Table"]["TableArn"]
    ddb.tag_resource(ResourceArn=arn, Tags=[{"Key": "cloudragx:remediate", "Value": "true"}])
    assert kit.publish_baseline(s, kit.DEFAULT_PREFIX) == {o["ApiFunctionName"]: "1", o["WorkerFunctionName"]: "1"}
    store = MemoryStore()
    conn = AwsConnector(LiveAwsSource(REGION), REGION)
    conn.discover()
    conn.collect()
    fetched = []

    def fetch(url):
        fetched.append(url)
        return _zip("def handler(e, c):\n    return {'statusCode': 200}\n")

    act = AwsActuator(s, conn, store, "env1", enabled=True, fetch_code=fetch, wait=False)

    def inject(fault):
        kit.inject(s, kit.DEFAULT_PREFIX, fault, tmp_path / "gt.jsonl", log=lambda *_: None)
        conn.discover()
        _, _, ch = conn.collect()
        store.write_changes("env1", ch)
        return ch

    return s, o, act, inject, fetched


def test_bad_deploy_is_rolled_back_to_the_baseline_version(kitenv):
    s, o, act, inject, fetched = kitenv
    lam, fn = s.client("lambda"), o["ApiFunctionName"]
    inject("bad-deploy")
    bad = lam.get_function_configuration(FunctionName=fn)["CodeSha256"]
    out = act.apply({"id": "rollback_deployment", "params": {"service": fn}})
    assert out["ok"], out
    assert "version 1" in out["message"] and len(fetched) == 1
    assert lam.get_function_configuration(FunctionName=fn)["CodeSha256"] == _sha(
        _zip("def handler(e, c):\n    return {'statusCode': 200}\n"))
    inv = out["inverse"]
    assert inv["id"] == "redeploy" and inv["params"]["part"] == "code" and inv["params"]["version"] != "1"
    snap = lam.get_function_configuration(FunctionName=fn, Qualifier=inv["params"]["version"])
    assert snap["CodeSha256"] == bad  # the snapshot holds the bad release, so the inverse can restore it
    assert act.apply(inv)["ok"]


def test_slow_config_is_reverted_without_storing_values(kitenv):
    s, o, act, inject, _ = kitenv
    lam, fn = s.client("lambda"), o["ApiFunctionName"]
    ch = inject("slow-config")
    assert any(c.service == fn and c.kind == "config" for c in ch)
    out = act.apply({"id": "rollback_config", "params": {"service": fn}})
    assert out["ok"], out
    env = lam.get_function_configuration(FunctionName=fn)["Environment"]["Variables"]
    assert "SLOW_MS" not in env
    assert "2500" not in str(out)  # no env values in the result, pre_state or inverse
    assert act.apply(out["inverse"])["ok"]
    assert lam.get_function_configuration(FunctionName=fn)["Environment"]["Variables"]["SLOW_MS"] == "2500"


def test_stopped_consumer_is_a_config_change_and_is_re_enabled(kitenv):
    s, o, act, inject, _ = kitenv
    lam, fn = s.client("lambda"), o["WorkerFunctionName"]
    ch = inject("consumer-stop")
    cfg = next(c for c in ch if c.service == fn and c.kind == "config")
    assert cfg.after["event_sources"] == {"crx-live-events": "disabled"}
    out = act.apply({"id": "rollback_config", "params": {"service": fn}})
    assert out["ok"] and "re-enabled 1" in out["message"], out
    assert lam.get_event_source_mapping(UUID=o["MappingId"])["State"] in ("Enabled", "Enabling")
    assert act.apply(out["inverse"])["ok"]
    assert lam.get_event_source_mapping(UUID=o["MappingId"])["State"] in ("Disabled", "Disabling")


def test_throttled_table_gets_its_capacity_back(kitenv):
    s, o, act, inject, _ = kitenv
    ddb, t = s.client("dynamodb"), o["TableName"]
    inject("ddb-throttle")
    out = act.apply({"id": "rollback_config", "params": {"service": t}})
    assert out["ok"], out
    assert ddb.describe_table(TableName=t)["Table"]["ProvisionedThroughput"]["WriteCapacityUnits"] == 10
    assert out["inverse"] == {"id": "set_config", "params": {"service": t, "rcu": 5, "wcu": 1}}
    assert act.apply(out["inverse"])["ok"]
    assert ddb.describe_table(TableName=t)["Table"]["ProvisionedThroughput"]["WriteCapacityUnits"] == 1


def test_safety_locks(kitenv):
    s, o, act, _, _ = kitenv
    lam, fn = s.client("lambda"), o["ApiFunctionName"]
    arn = lam.get_function(FunctionName=fn)["Configuration"]["FunctionArn"]
    lam.untag_resource(Resource=arn, TagKeys=["cloudragx:remediate"])
    act.conn.discover()
    out = act.apply({"id": "rollback_deployment", "params": {"service": fn}})
    assert not out["ok"] and "not opted in" in out["message"]
    assert not act.apply({"id": "rm_rf", "params": {}})["ok"]
    assert "not supported" in act.apply({"id": "scale_service", "params": {"service": o["TableName"], "replicas": 3}})[
        "message"]
    with pytest.raises(PermissionError):
        AwsActuator(s, act.conn, enabled=False)


def test_real_infrastructure_always_needs_a_human():
    d = policy.evaluate({"id": "rollback_config", "params": {"service": "x"}}, risk=0.1, env_mode="observed",
                        mutability="mutable", auto_remediate=True, criticality=0.2, executions_so_far=0,
                        allow_real_actions=True)
    assert d["decision"] == "require_approval"
    d = policy.evaluate({"id": "rollback_config", "params": {"service": "x"}}, risk=0.1, env_mode="observed",
                        mutability="mutable", auto_remediate=True, criticality=0.2, executions_so_far=0,
                        allow_real_actions=False)
    assert d["decision"] == "deny"


def test_only_aws_environments_can_be_made_mutable(client, auth):
    r = client.post("/api/v1/environments", headers=auth,
                    json={"name": "sim", "scenario_id": "control", "start": False})
    env = r.json()["id"]
    r = client.patch(f"/api/v1/environments/{env}", headers=auth, json={"mutability": "mutable"})
    assert r.status_code == 409


def test_second_rollback_never_restores_a_cloudragx_snapshot(kitenv):
    s, o, act, inject, _ = kitenv
    fn = o["ApiFunctionName"]
    inject("bad-deploy")
    first = act.apply({"id": "rollback_deployment", "params": {"service": fn}})
    assert first["ok"] and "version 1" in first["message"]
    again = act.apply({"id": "rollback_deployment", "params": {"service": fn}})
    # the bad release now lives only in CloudRAG X's snapshot; a second rollback must not pick it
    assert first["inverse"]["params"]["version"] not in again["message"]
    assert (not again["ok"]) or "version 1" in again["message"]


def test_supports_matches_what_apply_can_do(kitenv):
    _, o, act, _, _ = kitenv
    assert act.supports({"id": "rollback_config", "params": {"service": o["ApiFunctionName"]}})
    assert act.supports({"id": "rollback_config", "params": {"service": o["TableName"]}})
    assert not act.supports({"id": "scale_service", "params": {"service": o["ApiFunctionName"], "replicas": 2}})
    assert not act.supports({"id": "rollback_config", "params": {"service": "crx-live-http"}})  # not opted in
