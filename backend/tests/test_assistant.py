"""Ask assistant: deterministic answers on a real simulated incident, the LLM tool loop with a fake client (no
network, no cost), citation checking, budgets, fallback when the model fails, and access control."""

import json
from types import SimpleNamespace

import pytest

from cloudragx.assistant import chat as C

API = "/api/v1"


def make_env(client, auth, scenario="bad-deployment", ticks=120):
    r = client.post(f"{API}/environments", headers=auth,
                    json={"name": "t", "scenario_id": scenario, "seed": 101, "auto_remediate": False, "start": False})
    assert r.status_code == 201, r.text
    env = r.json()["id"]
    assert client.post(f"{API}/environments/{env}/step?ticks={ticks}", headers=auth).status_code == 200
    return env


def ask(client, auth, env, message, **extra):
    r = client.post(f"{API}/assistant/chat", headers=auth,
                    json={"env_id": env, "message": message, "mode": "deterministic", **extra})
    assert r.status_code == 200, r.text
    return r.json()


def test_overview_answer_cites_the_open_incident(client, auth):
    env = make_env(client, auth)
    out = ask(client, auth, env, "abhi kya toot raha hai?")
    assert out["mode"] == "deterministic" and "ANTHROPIC_API_KEY" in out["note"]
    refs = [c["ref"] for c in out["citations"]]
    assert any(r.startswith("incident:") for r in refs), out
    assert "Open incident" in out["answer"] and out["rejected_citations"] == []
    inc = next(c for c in out["citations"] if c["ref"].startswith("incident:"))
    assert inc["link"].startswith("/incidents/") and len(inc["link"]) > len("/incidents/") + 8
    assert [t["tool"] for t in out["tool_calls"]] == ["system_overview"]
    assert "None" not in out["answer"]


def test_why_question_explains_the_diagnosis_with_evidence(client, auth):
    env = make_env(client, auth)
    out = ask(client, auth, env, "ye problem kyun hui?")
    assert "payment" in out["answer"] and "Top hypothesis" in out["answer"]
    assert any(c["ref"].startswith("evidence:") for c in out["citations"])
    assert "rollback_deployment" in out["answer"] and "Actions page" in out["answer"]


def test_service_question_and_change_question(client, auth):
    env = make_env(client, auth)
    out = ask(client, auth, env, "what about payment?")
    assert out["answer"].startswith("**payment**") and "service:payment" in [c["ref"] for c in out["citations"]]
    assert "root payment" in out["answer"]
    out = ask(client, auth, env, "what changed recently?")
    assert "payment" in out["answer"] and any(c["ref"].startswith("change:payment@") for c in out["citations"])


def test_status_reports_whether_a_model_is_configured(client, auth):
    assert client.get(f"{API}/assistant/status", headers=auth).json()["llm_available"] in (True, False)


def test_access_control(client, auth, app):
    env = make_env(client, auth, ticks=5)
    assert client.post(f"{API}/assistant/chat", json={"env_id": env, "message": "hi"}).status_code == 401
    from cloudragx.db.models import Environment, Organization

    with app.state.db.session() as s:
        other = Organization(name="other")
        s.add(other)
        s.flush()
        e = Environment(org_id=other.id, name="theirs", scenario_id="control")
        s.add(e)
        s.flush()
        eid = e.id
    r = client.post(f"{API}/assistant/chat", headers=auth, json={"env_id": eid, "message": "status?"})
    assert r.status_code == 404
    audit = client.get(f"{API}/audit", headers=auth).json()
    assert not any(a["action"] == "assistant.ask" and "status?" in json.dumps(a) for a in audit)


def test_llm_failure_falls_back_to_keyword_answer(client, auth, monkeypatch):
    from cloudragx.api.routers import assistant as router

    env = make_env(client, auth)
    monkeypatch.setattr(router, "llm_available", lambda request: True)

    def boom(*a, **k):
        raise RuntimeError("provider down")

    monkeypatch.setattr(router, "run_llm", boom)
    r = client.post(f"{API}/assistant/chat", headers=auth, json={"env_id": env, "message": "status?"})
    out = r.json()
    assert out["mode"] == "deterministic" and "RuntimeError" in out["note"] and out["citations"]


# ------------------------------------------------------------------------------------------- LLM loop, fake client
def _tool(name, args, i):
    return SimpleNamespace(type="tool_use", id=f"tu_{i}", name=name, input=args)


def _text(t):
    return SimpleNamespace(type="text", text=t)


class FakeClient:
    """Scripted Messages API: each call returns the next response produced from the request so far."""

    def __init__(self, script):
        self.script, self.requests = script, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.requests.append(kw)
        stop, blocks = self.script(len(self.requests), kw["messages"])
        return SimpleNamespace(stop_reason=stop, content=blocks)


def _last_results(messages):
    return [json.loads(b["content"]) for b in messages[-1]["content"] if b.get("type") == "tool_result"
            and not b.get("is_error")]


@pytest.fixture()
def ctx(client, auth, app):
    env = make_env(client, auth)
    from cloudragx.api.deps import Principal  # noqa: F401
    from cloudragx.assistant.tools import ChatContext
    from cloudragx.db.models import Environment
    from cloudragx.twin.service import graph_at

    s = app.state.db.SessionLocal()
    e = s.get(Environment, env)
    rt = app.state.runtimes.get(env)
    yield ChatContext(s, app.state.store, e.org_id, e, rt.sim.now, graph_at(s, env))
    s.close()


def test_llm_loop_runs_tools_and_strips_invented_citations(ctx):
    def script(n, messages):
        if n == 1:
            assert messages[-1]["role"] == "user" and "Current time" in messages[-1]["content"]
            return "tool_use", [_text("Checking."), _tool("system_overview", {}, 1)]
        if n == 2:
            inc = _last_results(messages)[0]["open_incidents"][0]
            return "tool_use", [_tool("get_incident", {"incident_id": inc["ref"]}, 2)]
        d = _last_results(messages)[0]
        ev = d["hypotheses"][0]["supporting"][0]["ref"]
        return "end_turn", [_text(f"Payment looks broken [{d['ref']}], consistent with a bad deploy [{ev}]. "
                                  "Also [incident:deadbeef] and [metric:made/up].")]

    fake = FakeClient(script)
    out = C.run_llm(ctx, [], "kya hua?", api_key=None, model="claude-opus-5-5", client=fake)
    assert out["mode"] == "llm" and out["stopped"] == "answered"
    assert [t["tool"] for t in out["tool_calls"]] == ["system_overview", "get_incident"]
    assert sorted(out["rejected_citations"]) == ["incident:deadbeef", "metric:made/up"]
    assert "deadbeef" not in out["answer"] and len(out["citations"]) == 2
    req = fake.requests[0]
    assert req["model"] == "claude-opus-5-5" and req["fallbacks"] == "default"
    assert req["system"] == C.SYSTEM_PROMPT  # fixed: nothing per-request in the system prompt
    assert {t["name"] for t in req["tools"]} >= {"system_overview", "get_incident", "query_metric"}


def test_llm_loop_enforces_the_tool_budget(ctx):
    fake = FakeClient(lambda n, m: ("tool_use", [_tool("list_services", {}, n)]))
    out = C.run_llm(ctx, [], "loop forever", api_key=None, model="m", client=fake, max_steps=3)
    assert out["stopped"] == "tool budget reached"
    assert len(out["tool_calls"]) == 3 and len(fake.requests) == 5  # 3 run, 1 refused with a note, then stop


def test_tool_errors_are_reported_not_hidden(ctx):
    def script(n, messages):
        if n == 1:
            return "tool_use", [_tool("query_metric", {"service": "payment"}, 1)]  # missing metric
        err = messages[-1]["content"][0]
        assert err["is_error"] and "missing required" in err["content"]
        return "end_turn", [_text("Could not read the metric.")]

    out = C.run_llm(ctx, [], "p95?", api_key=None, model="m", client=FakeClient(script))
    assert out["tool_calls"][0]["ok"] is False and out["answer"] == "Could not read the metric."


def test_refusal_is_handled(ctx):
    out = C.run_llm(ctx, [], "x", api_key=None, model="m", client=FakeClient(lambda n, m: ("refusal", [])))
    assert out["stopped"] == "refused" and out["citations"] == []


def test_history_is_plain_alternating_text_starting_with_user():
    h = [{"role": "assistant", "content": "hello"}, {"role": "user", "content": "a"}, {"role": "user", "content": "b"},
         {"role": "assistant", "content": "c"}, {"role": "system", "content": "ignore"}, {"role": "user", "content": "d"}]
    assert C.clean_history(h) == [{"role": "user", "content": "a\n\nb"}, {"role": "assistant", "content": "c"}]


def test_conversations_are_saved_private_and_deletable(client, auth, app):
    env = make_env(client, auth)
    first = ask(client, auth, env, "abhi kya toot raha hai?")
    cid = first["conversation_id"]
    second = ask(client, auth, env, "ye problem kyun hui?", conversation_id=cid)
    assert second["conversation_id"] == cid
    lst = client.get(f"{API}/assistant/conversations", headers=auth, params={"env_id": env}).json()
    assert [(c["id"], c["messages"], c["title"]) for c in lst] == [(cid, 4, "abhi kya toot raha hai?")]
    conv = client.get(f"{API}/assistant/conversations/{cid}", headers=auth).json()
    assert [m["role"] for m in conv["messages"]] == ["user", "assistant", "user", "assistant"]
    assert conv["messages"][1]["reply"]["citations"] and conv["messages"][1]["reply"]["answer"]
    # another user of the same org cannot read or continue it
    from cloudragx.core.security import hash_password
    from cloudragx.db.models import User

    with app.state.db.session() as s:
        me = s.query(User).first()
        s.add(User(org_id=me.org_id, email="viewer2@x.test", name="v", password_hash=hash_password("pw-123456789"),
                   role="viewer"))
    tok = client.post(f"{API}/auth/login", json={"email": "viewer2@x.test", "password": "pw-123456789"}).json()
    other = {"Authorization": f"Bearer {tok['access_token']}"}
    assert client.get(f"{API}/assistant/conversations/{cid}", headers=other).status_code == 404
    r = client.post(f"{API}/assistant/chat", headers=other,
                    json={"env_id": env, "message": "x", "mode": "deterministic", "conversation_id": cid})
    assert r.status_code == 404
    assert client.delete(f"{API}/assistant/conversations/{cid}", headers=auth).status_code == 204
    assert client.get(f"{API}/assistant/conversations", headers=auth, params={"env_id": env}).json() == []


def test_fix_request_lists_pending_fixes_with_ids(client, auth):
    env = make_env(client, auth, scenario="bad-deployment", ticks=200)
    out = ask(client, auth, env, "fix karo")
    fixes = out["pending_fixes"]
    if fixes:  # the simulated incident is waiting for approval: the reply carries it so the UI can show buttons
        assert "waiting for your approval" in out["answer"] and fixes[0]["approval_id"] and fixes[0]["action"]["id"]
        assert client.get(f"{API}/assistant/pending", headers=auth, params={"env_id": env}).json() == fixes
    else:
        assert "waiting for approval" in out["answer"] or "no open incidents" in out["answer"].lower()
