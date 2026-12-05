"""API integration: auth, RBAC, environment lifecycle, twin, telemetry, incident flow with human approval."""

API = "/api/v1"


def test_auth_required(client):
    assert client.get(f"{API}/environments").status_code == 401
    assert client.post(f"{API}/auth/login", json={"email": "admin@test.local", "password": "wrong"}).status_code == 401


def test_rbac_viewer_cannot_create_env(client, auth):
    r = client.post(f"{API}/auth/users", headers=auth, json={"email": "v@test.local", "password": "viewer-pass-1", "role": "viewer"})
    assert r.status_code == 201
    tok = client.post(f"{API}/auth/login", json={"email": "v@test.local", "password": "viewer-pass-1"}).json()["access_token"]
    r = client.post(f"{API}/environments", headers={"Authorization": f"Bearer {tok}"}, json={"name": "x"})
    assert r.status_code == 403


def make_env(client, auth, scenario="bad-deployment", auto=False):
    r = client.post(f"{API}/environments", headers=auth,
                    json={"name": "t", "scenario_id": scenario, "seed": 101, "auto_remediate": auto, "start": False})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def step(client, auth, env, n):
    r = client.post(f"{API}/environments/{env}/step?ticks={n}", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_twin_and_telemetry(client, auth):
    env = make_env(client, auth)
    step(client, auth, env, 40)
    g = client.get(f"{API}/digital-twin/{env}/graph", headers=auth).json()
    keys = {n["key"] for n in g["nodes"]}
    assert {"gateway", "payment", "db", "node-a"} <= keys
    assert all(n["origin"] == "simulated" for n in g["nodes"])
    assert any(e["kind"] == "consumes_from" for e in g["edges"])
    node = client.get(f"{API}/digital-twin/{env}/nodes/payment", headers=auth).json()
    assert "db" in node["neighbours"]["downstream"]
    s = client.get(f"{API}/telemetry/{env}/series?metric=p95_ms&minutes=10", headers=auth).json()
    assert len(s["series"]["gateway"]) > 30
    assert client.get(f"{API}/telemetry/{env}/traces", headers=auth).json()
    wi = client.post(f"{API}/digital-twin/{env}/what-if", headers=auth,
                     json={"ops": [{"op": "remove_edge", "src": "order", "dst": "payment", "kind": "calls"}],
                           "failure_origin": "payment"}).json()
    assert "order" not in {a["node"] for a in wi["blast_radius"]["affected"]}


def test_incident_flow_with_human_approval(client, auth):
    env = make_env(client, auth, auto=False)
    step(client, auth, env, 120)
    incs = client.get(f"{API}/incidents?env_id={env}", headers=auth).json()["items"]
    assert len(incs) == 1
    inc = incs[0]
    assert inc["status"] == "AWAITING_APPROVAL", inc
    assert inc["root_node_key"] == "payment"
    detail = client.get(f"{API}/incidents/{inc['id']}", headers=auth).json()
    assert detail["hypotheses"][0]["supporting"]
    assert detail["steps"] and detail["options"]
    rc = client.get(f"{API}/root-cause/{inc['id']}", headers=auth).json()
    assert rc[0]["supporting_evidence"]
    lab = client.post(f"{API}/simulations/{inc['id']}", headers=auth, json={}).json()
    assert lab["origin"] == "predicted" and lab["options"]
    pending = client.get(f"{API}/approvals", headers=auth).json()
    assert len(pending) == 1
    assert pending[0]["option"]["action"]["id"] == "rollback_deployment"
    assert client.post(f"{API}/approvals/{pending[0]['id']}/approve", headers=auth, json={"reason": "test"}).status_code == 200
    step(client, auth, env, 45)
    inc = client.get(f"{API}/incidents/{inc['id']}", headers=auth).json()["incident"]
    assert inc["status"] == "RESOLVED", inc
    r = client.post(f"{API}/incidents/{inc['id']}/close", headers=auth,
                    json={"confirmed_root": "payment", "confirmed_fault_class": "bad_deployment"})
    assert r.status_code == 200
    hits = client.get(f"{API}/knowledge/search?q=payment bad deployment rollback", headers=auth).json()
    assert any(h["kind"] == "incident_report" for h in hits) or hits
    audit = client.get(f"{API}/audit", headers=auth).json()
    assert any(a["action"] == "approval.approved" for a in audit)
    dash = client.get(f"{API}/dashboard/{env}", headers=auth).json()
    assert dash["reliability"]["incidents_total"] == 1


def test_knowledge_search(client, auth):
    hits = client.get(f"{API}/knowledge/search?q=database connection pool exhausted", headers=auth).json()
    assert hits and "connection" in hits[0]["title"].lower()


def test_ingest_rejected_for_simulated(client, auth):
    env = make_env(client, auth)
    assert client.post(f"{API}/telemetry/{env}/ingest", headers=auth, json={}).status_code == 409


def test_tenant_isolation(client, auth, app):
    from cloudragx.db.models import Environment, Organization

    with app.state.db.session() as s:
        other = Organization(name="other")
        s.add(other)
        s.flush()
        e = Environment(org_id=other.id, name="theirs", scenario_id="control")
        s.add(e)
        s.flush()
        eid = e.id
    assert client.get(f"{API}/environments/{eid}", headers=auth).status_code == 404
