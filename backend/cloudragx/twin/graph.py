"""In-memory graph view of the twin at one point in time (optionally with a branch overlay)."""

from __future__ import annotations

import copy
import hashlib
import json

import networkx as nx

# For edge kind K from A to B: does a problem in B cause symptoms in A ("dst_affects_src"),
# or does a problem in A cause symptoms in B ("src_affects_dst")?
EDGE_SEMANTICS = {
    "calls": "dst_affects_src",
    "depends_on": "dst_affects_src",
    "connects_to": "dst_affects_src",
    "stores_in": "dst_affects_src",
    "publishes_to": "dst_affects_src",  # queue backpressure hurts the publisher
    "consumes_from": "src_affects_dst",  # a slow consumer backs up the queue
    "runs_on": "dst_affects_src",  # a bad host hurts its workloads
    "fronts": "src_affects_dst",  # a degraded cache pushes its misses onto what it fronts
}


class GraphView:
    def __init__(self, nodes: list[dict], edges: list[dict]):
        self.g = nx.MultiDiGraph()
        for n in nodes:
            self.g.add_node(n["key"], **{k: v for k, v in n.items() if k != "key"})
        for e in edges:
            if e["src"] in self.g and e["dst"] in self.g:
                self.g.add_edge(e["src"], e["dst"], key=e["kind"], kind=e["kind"], **e.get("attrs", {}))

    # ------------------------------------------------------------------ basics
    @property
    def nodes(self) -> list[str]:
        return list(self.g.nodes)

    def node(self, key: str) -> dict:
        return dict(self.g.nodes[key]) if key in self.g else {}

    def service_nodes(self) -> list[str]:
        return [n for n, d in self.g.nodes(data=True) if d.get("kind") != "k8s_node"]

    def to_dict(self) -> dict:
        return {
            "nodes": [{"key": n, **d} for n, d in self.g.nodes(data=True)],
            "edges": [{"src": a, "dst": b, "kind": d["kind"], "attrs": {k: v for k, v in d.items() if k != "kind"}}
                      for a, b, d in self.g.edges(data=True)],
        }

    def hash(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True, default=str).encode()).hexdigest()

    # ------------------------------------------------------------------ dependency semantics
    def impact_graph(self) -> nx.DiGraph:
        """cause -> symptom edges (a failure at u can propagate to v)."""
        ig = nx.DiGraph()
        ig.add_nodes_from(self.g.nodes(data=True))
        for a, b, d in self.g.edges(data=True):
            sem = EDGE_SEMANTICS.get(d["kind"], "dst_affects_src")
            u, v = (b, a) if sem == "dst_affects_src" else (a, b)
            w = min(float(d.get("fanout", 1.0)), 1.0)
            if ig.has_edge(u, v):
                ig[u][v]["weight"] = max(ig[u][v]["weight"], w)
                ig[u][v]["kinds"].append(d["kind"])
            else:
                ig.add_edge(u, v, weight=w, kinds=[d["kind"]])
        return ig

    def causal_graph(self) -> nx.DiGraph:
        """symptom -> possible-cause edges (reverse of impact graph)."""
        return self.impact_graph().reverse(copy=True)

    def dependents(self, key: str, depth: int = 10) -> dict[str, int]:
        """Nodes a failure of ``key`` could reach, with hop distance."""
        ig = self.impact_graph()
        if key not in ig:
            return {}
        return {n: d for n, d in nx.single_source_shortest_path_length(ig, key, cutoff=depth).items() if n != key}

    def explained_by(self, root: str, fault_class: str | None = None) -> set[str]:
        """Nodes whose symptoms a fault at ``root`` can account for: the root plus everything it can propagate to.
        Excess demand at the ingress loads every tier, so a traffic surge explains the whole system."""
        if fault_class == "traffic_surge":
            return set(self.nodes)
        return {root, *self.dependents(root)}

    def dependencies(self, key: str, depth: int = 10) -> dict[str, int]:
        cg = self.causal_graph()
        if key not in cg:
            return {}
        return {n: d for n, d in nx.single_source_shortest_path_length(cg, key, cutoff=depth).items() if n != key}

    def neighbours(self, key: str) -> dict:
        if key not in self.g:
            return {"upstream": [], "downstream": []}
        return {
            "upstream": sorted({a for a, _, _ in self.g.in_edges(key, data=True)}),  # who calls/uses me
            "downstream": sorted({b for _, b, _ in self.g.out_edges(key, data=True)}),  # what I use
        }

    def criticality(self) -> dict[str, float]:
        """declared business weight x structural reach (share of nodes that depend on it)."""
        n = max(len(self.service_nodes()) - 1, 1)
        out = {}
        for k in self.g.nodes:
            declared = float(self.g.nodes[k].get("attrs", {}).get("criticality", 0.5))
            reach = len(self.dependents(k)) / n
            out[k] = round(0.6 * declared + 0.4 * reach, 4)
        return out

    # ------------------------------------------------------------------ branches
    def apply_ops(self, ops: list[dict]) -> GraphView:
        """Copy-on-write overlay. ops: set_attr | add_node | remove_node | add_edge | remove_edge."""
        gv = GraphView.__new__(GraphView)
        gv.g = copy.deepcopy(self.g)
        for op in ops:
            kind = op["op"]
            if kind == "set_attr":
                attrs = gv.g.nodes[op["node"]].setdefault("attrs", {})
                attrs[op["key"]] = op["value"]
            elif kind == "add_node":
                gv.g.add_node(op["node"], kind=op.get("kind", "service"), name=op["node"], attrs=op.get("attrs", {}),
                              origin="simulated")
            elif kind == "remove_node":
                gv.g.remove_node(op["node"])
            elif kind == "add_edge":
                gv.g.add_edge(op["src"], op["dst"], key=op["kind"], kind=op["kind"], **op.get("attrs", {}))
            elif kind == "remove_edge":
                if gv.g.has_edge(op["src"], op["dst"], key=op["kind"]):
                    gv.g.remove_edge(op["src"], op["dst"], key=op["kind"])
        return gv
