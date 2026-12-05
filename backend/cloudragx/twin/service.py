"""Twin persistence: bitemporal sync, point-in-time views, snapshots and branches."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from cloudragx.core.ids import utcnow
from cloudragx.db.models import Branch, Edge, Node, Snapshot, SyncRun
from cloudragx.twin.graph import GraphView


def _edge_key(e) -> tuple:
    return (e["src"], e["dst"], e["kind"]) if isinstance(e, dict) else (e.src_key, e.dst_key, e.kind)


def sync_inventory(s: Session, org_id: str, env_id: str, inventory: dict, t: datetime, origin: str) -> SyncRun:
    """Reconcile discovered inventory against the twin: close changed/removed intervals, open new ones."""
    cur_nodes = {n.key: n for n in s.scalars(select(Node).where(Node.env_id == env_id, Node.valid_to.is_(None)))}
    cur_edges = {_edge_key(e): e for e in s.scalars(select(Edge).where(Edge.env_id == env_id, Edge.valid_to.is_(None)))}
    added = removed = changed = 0
    seen = set()
    for n in inventory["nodes"]:
        seen.add(n["key"])
        old = cur_nodes.get(n["key"])
        if old is not None and old.attrs == n.get("attrs", {}) and old.kind == n["kind"]:
            old.observed_at = t
            continue
        if old is not None:
            old.valid_to = t
            changed += 1
        else:
            added += 1
        s.add(Node(org_id=org_id, env_id=env_id, key=n["key"], kind=n["kind"], name=n.get("name", n["key"]),
                   attrs=n.get("attrs", {}), origin=n.get("origin", origin), valid_from=t, observed_at=t))
    for key, old in cur_nodes.items():
        if key not in seen:
            old.valid_to = t
            removed += 1
    seen_e = set()
    for e in inventory["edges"]:
        k = _edge_key(e)
        seen_e.add(k)
        old = cur_edges.get(k)
        if old is not None and old.attrs == e.get("attrs", {}):
            old.observed_at = t
            continue
        if old is not None:
            old.valid_to = t
            changed += 1
        else:
            added += 1
        s.add(Edge(org_id=org_id, env_id=env_id, src_key=e["src"], dst_key=e["dst"], kind=e["kind"],
                   attrs=e.get("attrs", {}), origin=e.get("origin", origin), valid_from=t, observed_at=t))
    for k, old in cur_edges.items():
        if k not in seen_e:
            old.valid_to = t
            removed += 1
    run = SyncRun(env_id=env_id, t=t, added=added, removed=removed, changed=changed)
    s.add(run)
    s.flush()
    return run


def graph_at(s: Session, env_id: str, at: datetime | None = None) -> GraphView:
    nq = select(Node).where(Node.env_id == env_id)
    eq = select(Edge).where(Edge.env_id == env_id)
    if at is None:
        nq = nq.where(Node.valid_to.is_(None))
        eq = eq.where(Edge.valid_to.is_(None))
    else:
        nq = nq.where(Node.valid_from <= at, or_(Node.valid_to.is_(None), Node.valid_to > at))
        eq = eq.where(Edge.valid_from <= at, or_(Edge.valid_to.is_(None), Edge.valid_to > at))
    nodes = [{"key": n.key, "kind": n.kind, "name": n.name, "attrs": n.attrs, "origin": n.origin,
              "valid_from": n.valid_from.isoformat(), "observed_at": n.observed_at.isoformat()} for n in s.scalars(nq)]
    edges = [{"src": e.src_key, "dst": e.dst_key, "kind": e.kind, "attrs": {**e.attrs, "origin": e.origin}}
             for e in s.scalars(eq)]
    return GraphView(nodes, edges)


def node_history(s: Session, env_id: str, key: str) -> list[dict]:
    rows = s.scalars(select(Node).where(Node.env_id == env_id, Node.key == key).order_by(Node.valid_from))
    return [{"valid_from": n.valid_from.isoformat(), "valid_to": n.valid_to.isoformat() if n.valid_to else None,
             "attrs": n.attrs, "origin": n.origin} for n in rows]


def take_snapshot(s: Session, org_id: str, env_id: str, t: datetime, state: dict, reason: str) -> Snapshot:
    gv = graph_at(s, env_id)
    d = gv.to_dict()
    snap = Snapshot(org_id=org_id, env_id=env_id, t=t, reason=reason, graph_hash=gv.hash(), nodes=d["nodes"],
                    edges=d["edges"], state=state)
    s.add(snap)
    s.flush()
    return snap


def snapshot_view(snap: Snapshot) -> GraphView:
    return GraphView(snap.nodes, snap.edges)


def create_branch(s: Session, snap: Snapshot, ops: list[dict], purpose: str) -> Branch:
    b = Branch(org_id=snap.org_id, env_id=snap.env_id, snapshot_id=snap.id, ops=ops, purpose=purpose, created_at=utcnow())
    s.add(b)
    s.flush()
    return b


def branch_view(s: Session, branch: Branch) -> GraphView:
    snap = s.get(Snapshot, branch.snapshot_id)
    return snapshot_view(snap).apply_ops(branch.ops)
