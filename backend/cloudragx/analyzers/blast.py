"""Blast radius: how a failure at ``origin`` can propagate through the dependency graph."""

from __future__ import annotations

from datetime import datetime

import networkx as nx

from cloudragx.twin.graph import GraphView


def blast_radius(graph: GraphView, origin: str, anomalous: dict[str, datetime], max_depth: int = 6) -> dict:
    ig = graph.impact_graph()
    if origin not in ig:
        return {"origin": origin, "affected": [], "paths": [], "critical": []}
    crit = graph.criticality()
    # best path by max product of edge weights == shortest path on -log(weight)
    import math

    for _, _, d in ig.edges(data=True):
        d["cost"] = -math.log(max(d.get("weight", 1.0), 1e-3)) + 1e-3
    dist, paths = nx.single_source_dijkstra(ig, origin, cutoff=None, weight="cost")
    affected = []
    for n, cost in dist.items():
        if n == origin or graph.node(n).get("kind") == "k8s_node":
            continue
        path = paths[n]
        if len(path) - 1 > max_depth:
            continue
        strength = math.exp(-cost)
        observed = n in anomalous
        affected.append({
            "node": n, "hops": len(path) - 1, "path": path, "propagation_strength": round(strength, 4),
            "criticality": crit.get(n, 0.5), "impact": round(strength * crit.get(n, 0.5), 4),
            "status": "observed" if observed else "predicted",
            "origin": "observed" if observed else "predicted",
            "first_anomalous": anomalous[n].isoformat() if observed else None,
            # heuristic, not a model output: one minute per hop for not-yet-affected services
            "eta_s": None if observed else 60 * (len(path) - 1),
        })
    affected.sort(key=lambda a: (-a["impact"], a["hops"]))
    critical = [a["node"] for a in affected if a["criticality"] >= 0.85]
    observed_paths = [a["path"] for a in affected if a["status"] == "observed"]
    return {"origin": origin, "affected": affected, "paths": observed_paths, "critical": critical,
            "observed_count": sum(a["status"] == "observed" for a in affected),
            "predicted_count": sum(a["status"] == "predicted" for a in affected),
            "assumptions": ["propagation follows declared/observed dependency edges",
                            "edge weight = call share (fanout capped at 1)",
                            "eta for predicted impact is a 1 min/hop heuristic, not a fitted model"]}
