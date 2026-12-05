"""Actuators execute catalog actions against a target platform.

Only ``SimActuator`` is exercised by tests. ``KubernetesActuator`` is implemented but UNTESTED
against a real cluster and refuses to run unless real actions are explicitly enabled.
"""

from __future__ import annotations

from typing import Protocol

from cloudragx.actions.catalog import validate


class Actuator(Protocol):
    name: str

    def apply(self, action: dict) -> dict: ...


class SimActuator:
    name = "simulator"

    def __init__(self, sim):
        self.sim = sim

    def apply(self, action: dict) -> dict:
        err = validate(action)
        if err:
            return {"ok": False, "message": err}
        return self.sim.apply_action(action["id"], dict(action.get("params", {})))


class DisabledActuator:
    name = "disabled"

    def apply(self, action: dict) -> dict:
        return {"ok": False, "message": "no actuator: environment is read-only or real actions are disabled"}


class KubernetesActuator:  # pragma: no cover - requires a cluster
    """Untested against a live cluster. Supports scale_service and restart_service on Deployments."""

    name = "kubernetes"

    def __init__(self, namespace: str, enabled: bool):
        if not enabled:
            raise PermissionError("real actions disabled (CLOUDRAGX_ALLOW_REAL_ACTIONS=false)")
        from kubernetes import client, config

        config.load_kube_config()
        self.apps = client.AppsV1Api()
        self.ns = namespace

    def apply(self, action: dict) -> dict:
        import datetime

        err = validate(action)
        if err:
            return {"ok": False, "message": err}
        p = action["params"]
        name = p.get("service")
        if action["id"] == "scale_service":
            cur = self.apps.read_namespaced_deployment_scale(name, self.ns)
            prev = cur.spec.replicas
            self.apps.patch_namespaced_deployment_scale(name, self.ns, {"spec": {"replicas": int(p["replicas"])}})
            return {"ok": True, "message": "scaled", "pre_state": {"replicas": prev},
                    "inverse": {"id": "scale_service", "params": {"service": name, "replicas": prev}}}
        if action["id"] == "restart_service":
            now = datetime.datetime.now(datetime.UTC).isoformat()
            body = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": now}}}}}
            self.apps.patch_namespaced_deployment(name, self.ns, body)
            return {"ok": True, "message": "rolling restart triggered", "pre_state": {}, "inverse": None}
        return {"ok": False, "message": f"{action['id']} not supported by the kubernetes actuator yet"}
