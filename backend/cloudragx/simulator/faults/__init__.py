"""Fault models. They mutate simulator state over time and are invisible to analyzers.

Each fault knows which remediation neutralises it (``on_action``) - that is what makes
simulated remediation *real*: the telemetry only recovers if the right action is taken.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from cloudragx.simulator.engine import Simulator


@dataclass
class Fault:
    service: str
    onset_tick: int
    active: bool = False
    resolved: bool = False
    fault_class: str = "generic"
    params: dict = field(default_factory=dict)

    def maybe_start(self, sim: Simulator) -> None:
        if not self.active and not self.resolved and sim.tick >= self.onset_tick:
            self.active = True
            self.start(sim)

    # hooks -------------------------------------------------------------------
    def start(self, sim: Simulator) -> None: ...

    def apply(self, sim: Simulator) -> None:
        """Called every tick while active, before dynamics are computed."""

    def cap_factor(self, service: str) -> float:
        return 1.0

    def extra_error(self, service: str) -> float:
        return 0.0

    def latency_factor(self, service: str) -> float:
        return 1.0

    def on_action(self, sim: Simulator, action: str, params: dict) -> None: ...

    def resolve(self) -> None:
        self.active = False
        self.resolved = True


class MemoryLeak(Fault):
    """A new release leaks memory -> OOMKilled -> restart loop."""

    def __init__(self, service: str, onset_tick: int, rate: float = 1.6, version: str = "v2.4.1"):
        super().__init__(service, onset_tick, fault_class="memory_leak", params={"rate": rate, "version": version})

    def start(self, sim):
        sim.deploy(self.service, self.params["version"], actor="ci/deploy-bot")

    def apply(self, sim):
        sim.svc(self.service).leak += self.params["rate"] * sim.rng.uniform(0.8, 1.2)

    def extra_error(self, service):
        return 0.0

    def on_action(self, sim, action, params):
        if action == "rollback_deployment" and params.get("service") == self.service:
            self.resolve()
            sim.svc(self.service).leak = 0.0


class ConnectionExhaustion(Fault):
    """A config change shrinks the DB connection limit -> pool exhaustion -> API latency."""

    def __init__(self, service: str, onset_tick: int, new_max: int = 90):
        super().__init__(service, onset_tick, fault_class="connection_exhaustion", params={"new_max": new_max})

    def start(self, sim):
        sim.change_config(self.service, "max_connections", self.params["new_max"], actor="dba/terraform")

    def on_action(self, sim, action, params):
        if action == "rollback_config" and params.get("service") == self.service:
            self.resolve()


class BadDeploy(Fault):
    """A release introduces a bug that fails a fraction of requests."""

    def __init__(self, service: str, onset_tick: int, error: float = 0.32, version: str = "v3.2.0"):
        super().__init__(service, onset_tick, fault_class="bad_deployment", params={"error": error, "version": version})

    def start(self, sim):
        sim.deploy(self.service, self.params["version"], actor="ci/deploy-bot")

    def extra_error(self, service):
        return self.params["error"] if self.active and service == self.service else 0.0

    def latency_factor(self, service):
        return 1.25 if self.active and service == self.service else 1.0

    def on_action(self, sim, action, params):
        if action == "rollback_deployment" and params.get("service") == self.service:
            self.resolve()


class ConsumerSlowdown(Fault):
    """A config change makes queue consumers drastically slower -> backlog -> backpressure."""

    def __init__(self, service: str, onset_tick: int, factor: float = 0.28):
        super().__init__(service, onset_tick, fault_class="queue_backlog", params={"factor": factor})

    def start(self, sim):
        sim.change_config(self.service, "batch_size", 4, actor="ops/config-push")

    def cap_factor(self, service):
        return self.params["factor"] if self.active and service == self.service else 1.0

    def on_action(self, sim, action, params):
        if action == "rollback_config" and params.get("service") == self.service:
            self.resolve()


class CpuSaturation(Fault):
    """A config change makes each request far more CPU-expensive -> saturation -> cascading latency."""

    def __init__(self, service: str, onset_tick: int, factor: float = 0.4):
        super().__init__(service, onset_tick, fault_class="cpu_saturation", params={"factor": factor})

    def start(self, sim):
        sim.change_config(self.service, "bcrypt_cost", 14, actor="security/config-push")

    def cap_factor(self, service):
        return self.params["factor"] if self.active and service == self.service else 1.0

    def on_action(self, sim, action, params):
        if action == "rollback_config" and params.get("service") == self.service:
            self.resolve()


class CacheDegradation(Fault):
    """A config push shrinks the cache memory budget -> hit ratio collapses -> DB overload -> latency."""

    def __init__(self, service: str, onset_tick: int, new_mb: int = 64):
        super().__init__(service, onset_tick, fault_class="cache_degradation", params={"new_mb": new_mb})

    def start(self, sim):
        sim.change_config(self.service, "maxmemory_mb", self.params["new_mb"], actor="platform/config-push")


class NodeNetworkLoss(Fault):
    """A Kubernetes node's NIC degrades: packet loss hits every pod scheduled on it."""

    def __init__(self, service: str, onset_tick: int, loss: float = 0.12):
        super().__init__(service, onset_tick, fault_class="node_network_degradation", params={"loss": loss})

    def apply(self, sim):
        sim.node_loss[self.service] = self.params["loss"] * float(sim.rng.uniform(0.9, 1.1))


class ProviderOutage(Fault):
    """The primary external payment provider degrades; the secondary endpoint is healthy."""

    def __init__(self, service: str, onset_tick: int, error: float = 0.55):
        super().__init__(service, onset_tick, fault_class="dependency_outage", params={"error": error})
        self.sim = None

    def start(self, sim):
        self.sim = sim

    def _hit(self, service):
        return (self.active and service == self.service and self.sim is not None
                and self.sim.svc(self.service).config.get("endpoint") == "primary")

    def extra_error(self, service):
        return self.params["error"] if self._hit(service) else 0.0

    def latency_factor(self, service):
        return 15.0 if self._hit(service) else 1.0


class TrafficSurge(Fault):
    """Demand ramps to ~1.6x (campaign / bot traffic) and stays there."""

    def __init__(self, service: str, onset_tick: int, factor: float = 1.6):
        super().__init__(service, onset_tick, fault_class="traffic_surge", params={"factor": factor})

    def apply(self, sim):
        sim.demand_factor = min(self.params["factor"], sim.demand_factor + 0.3)


class DiskFill(Fault):
    """A new replication slot for an analytics replica is never consumed; WAL piles up and fills the volume."""

    def __init__(self, service: str, onset_tick: int):
        super().__init__(service, onset_tick, fault_class="disk_exhaustion")

    def start(self, sim):
        sim.change_config(self.service, "replication_slot", "analytics_replica", actor="data-team/terraform")


class FlappingDeploy(Fault):
    """A release with a race condition: error bursts that come and go (on ~half the time, in runs of 2-5 ticks)."""

    def __init__(self, service: str, onset_tick: int, error: float = 0.2, version: str = "v4.1.0"):
        super().__init__(service, onset_tick, fault_class="bad_deployment", params={"error": error, "version": version})
        self.on = True
        self.left = 3

    def start(self, sim):
        sim.deploy(self.service, self.params["version"], actor="ci/deploy-bot")

    def apply(self, sim):
        self.left -= 1
        if self.left <= 0:
            self.on = not self.on
            self.left = int(sim.rng.integers(2, 6))

    def extra_error(self, service):
        return self.params["error"] if self.active and self.on and service == self.service else 0.0

    def latency_factor(self, service):
        return 1.3 if self.active and self.on and service == self.service else 1.0

    def on_action(self, sim, action, params):
        if action == "rollback_deployment" and params.get("service") == self.service:
            self.resolve()


FAULTS = {
    "flapping_deploy": FlappingDeploy,
    "memory_leak": MemoryLeak,
    "connection_exhaustion": ConnectionExhaustion,
    "bad_deployment": BadDeploy,
    "queue_backlog": ConsumerSlowdown,
    "cpu_saturation": CpuSaturation,
    "cache_degradation": CacheDegradation,
    "node_network_degradation": NodeNetworkLoss,
    "dependency_outage": ProviderOutage,
    "traffic_surge": TrafficSurge,
    "disk_exhaustion": DiskFill,
}
