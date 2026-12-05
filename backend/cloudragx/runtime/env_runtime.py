"""Drives one simulated environment: simulator tick -> telemetry store -> twin sync -> incident engine."""

from __future__ import annotations

import logging
import threading
import time

from cloudragx.actions.actuators import SimActuator
from cloudragx.analyzers.base import PipelineConfig
from cloudragx.db.base import Database
from cloudragx.db.models import Environment, GroundTruth
from cloudragx.incidents.engine import EngineOptions, IncidentEngine
from cloudragx.incidents.ledger import emit
from cloudragx.simulator.scenarios import SCENARIOS, build_simulator, ground_truth
from cloudragx.twin.service import sync_inventory

log = logging.getLogger("cloudragx.runtime")


class EnvRuntime:
    SYNC_EVERY = 6

    def __init__(self, db: Database, store, org_id: str, env_id: str, scenario_id: str, seed: int,
                 cfg: PipelineConfig, opts: EngineOptions, ticks_per_second: float = 2.0):
        self.db, self.store, self.org_id, self.env_id = db, store, org_id, env_id
        self.scenario_id, self.seed, self.cfg, self.opts = scenario_id, seed, cfg, opts
        self.ticks_per_second = ticks_per_second
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.running = False
        self.reset()

    # ------------------------------------------------------------------ lifecycle
    def reset(self) -> None:
        with self._lock:
            self.sim = build_simulator(self.scenario_id, seed=self.seed)
            self.actuator = SimActuator(self.sim)
            self.engine = IncidentEngine(self.db, self.store, self.org_id, self.env_id, self.cfg, self.actuator, self.opts)
            self.store.drop_env(self.env_id)
            with self.db.session() as s:
                gt = ground_truth(self.scenario_id)
                onset = (self.sim.start.timestamp() + gt["onset_tick"] * self.sim.dt) if gt["onset_tick"] else None
                from cloudragx.telemetry.store import from_epoch

                s.query(GroundTruth).filter(GroundTruth.env_id == self.env_id).delete()
                s.add(GroundTruth(env_id=self.env_id, scenario_id=self.scenario_id, root_node_key=gt["root_node_key"],
                                  fault_class=gt["fault_class"], onset=from_epoch(onset) if onset else None,
                                  affected=gt["affected"], valid_actions=gt["valid_actions"], faults=gt["faults"]))
                sync_inventory(s, self.org_id, self.env_id, self.sim.inventory(), self.sim.now, "simulated")
                env = s.get(Environment, self.env_id)
                env.sim_time = self.sim.now

    @property
    def scenario(self):
        return SCENARIOS[self.scenario_id]

    def step(self, run_engine: bool = True) -> None:
        with self._lock:
            out = self.sim.step()
            self.store.write_metrics(self.env_id, out.metrics, "simulated")
            self.store.write_logs(self.env_id, out.logs, "simulated")
            self.store.write_spans(self.env_id, out.spans, "simulated")
            if out.changes:
                self.store.write_changes(self.env_id, out.changes, "simulated")
            if self.sim.tick % self.SYNC_EVERY == 0 or out.changes:
                with self.db.session() as s:
                    run = sync_inventory(s, self.org_id, self.env_id, self.sim.inventory(), out.t, "simulated")
                    env = s.get(Environment, self.env_id)
                    env.sim_time = out.t
                    if run.added or run.changed or run.removed:
                        emit(s, self.org_id, "twin.synced", {"added": run.added, "changed": run.changed,
                                                             "removed": run.removed}, env_id=self.env_id, sim_time=out.t,
                             origin="simulated")
            if run_engine:
                self.engine.on_tick(out.t)

    def run_ticks(self, n: int, run_engine: bool = True) -> None:
        for _ in range(n):
            self.step(run_engine)

    def set_speed(self, ticks_per_second: float) -> None:
        self.ticks_per_second = max(0.2, min(float(ticks_per_second), 20.0))

    def jump_to_fault(self, lead_ticks: int = 4) -> int:
        """Fast-forward (deterministically) to just before the scenario's fault. Returns ticks advanced."""
        target = max(self.scenario.onset_tick - lead_ticks, 0)
        was = self.running
        if was:
            self.pause()
        n = max(target - self.sim.tick, 0)
        self.run_ticks(n)
        if was:
            self.start()
        return n

    # ------------------------------------------------------------------ live loop
    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self.running = True
        self._thread = threading.Thread(target=self._loop, name=f"env-{self.env_id[:8]}", daemon=True)
        self._thread.start()
        self._set_status("running")

    def pause(self) -> None:
        self._stop.set()
        self.running = False
        if self._thread:
            self._thread.join(timeout=5)
        self._set_status("paused")

    def _set_status(self, status: str) -> None:
        with self.db.session() as s:
            env = s.get(Environment, self.env_id)
            if env:
                env.status = status

    def _loop(self) -> None:
        while not self._stop.is_set():
            interval = 1.0 / max(self.ticks_per_second, 0.1)  # re-read so speed changes apply live
            t0 = time.monotonic()
            try:
                self.step()
            except Exception:  # keep the loop alive; surface in logs
                log.exception("tick failed for env %s", self.env_id)
            if self.sim.tick >= self.scenario.duration_ticks * 4:
                break
            self._stop.wait(max(0.0, interval - (time.monotonic() - t0)))
        self.running = False


class RuntimeManager:
    def __init__(self):
        self.envs: dict[str, EnvRuntime] = {}

    def get(self, env_id: str) -> EnvRuntime | None:
        return self.envs.get(env_id)

    def add(self, rt: EnvRuntime) -> None:
        self.envs[rt.env_id] = rt

    def remove(self, env_id: str) -> None:
        rt = self.envs.pop(env_id, None)
        if rt and rt.running:
            rt.pause()

    def stop_all(self) -> None:
        for rt in list(self.envs.values()):
            if rt.running:
                rt.pause()
