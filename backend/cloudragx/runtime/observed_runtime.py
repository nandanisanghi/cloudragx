"""Drives one observed (real) environment: connector collect -> telemetry store -> twin sync -> incident engine.

Same pipeline as the simulated runtime, but time is wall-clock and the data comes from a read-only connector.
By default the actuator is disabled: CloudRAG X diagnoses and recommends. An AWS environment an admin has marked
mutable (with CLOUDRAGX_ALLOW_REAL_ACTIONS=true) gets the AWS actuator, and every action still needs a human approval.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime

from cloudragx.actions.actuators import DisabledActuator
from cloudragx.analyzers.base import PipelineConfig
from cloudragx.connectors.traces import add_traced_dependencies, trace_metrics
from cloudragx.db.base import Database
from cloudragx.db.models import Environment
from cloudragx.incidents.engine import EngineOptions, IncidentEngine
from cloudragx.incidents.ledger import emit
from cloudragx.twin.service import sync_inventory

log = logging.getLogger("cloudragx.runtime.observed")


class ObservedRuntime:
    DISCOVER_EVERY = 3  # collections between full discoveries (topology changes slowly)

    def __init__(self, db: Database, store, org_id: str, env_id: str, connector, cfg: PipelineConfig,
                 opts: EngineOptions, interval_s: float = 10.0, actuator=None):
        self.db, self.store, self.org_id, self.env_id = db, store, org_id, env_id
        self.connector, self.cfg, self.opts = connector, cfg, opts
        self.interval_s = interval_s
        self.actuator = actuator or DisabledActuator()
        self.engine = IncidentEngine(db, store, org_id, env_id, cfg, self.actuator, opts)
        self.tick = 0
        self.last_error: str | None = None
        self.running = False
        self.ticks_per_second = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def step(self, now: datetime | None = None, run_engine: bool = True) -> None:
        with self._lock:
            now = now or datetime.now(UTC)
            if self.tick % self.DISCOVER_EVERY == 0:
                inv = add_traced_dependencies(self.store, self.env_id, now, self.connector.discover())
                with self.db.session() as s:
                    run = sync_inventory(s, self.org_id, self.env_id, inv, now, "observed")
                    if run.added or run.changed or run.removed:
                        emit(s, self.org_id, "twin.synced", {"added": run.added, "changed": run.changed,
                                                             "removed": run.removed}, env_id=self.env_id, sim_time=now,
                             origin="observed")
            metrics, logs, changes = self.connector.collect(now)
            self.store.write_metrics(self.env_id, metrics, "observed")
            instrumented = {m.service for m in metrics if m.metric == "rps"}
            derived = trace_metrics(self.store, self.env_id, now, set(self.connector.workloads_by_key), instrumented)
            if derived:
                self.store.write_metrics(self.env_id, derived, "inferred")
            if logs:
                self.store.write_logs(self.env_id, logs, "observed")
            if changes:
                self.store.write_changes(self.env_id, changes, "observed")
                with self.db.session() as s:  # re-sync now so the twin shows the new version/config immediately
                    inv = add_traced_dependencies(self.store, self.env_id, now, self.connector.discover())
                    sync_inventory(s, self.org_id, self.env_id, inv, now, "observed")
            with self.db.session() as s:
                env = s.get(Environment, self.env_id)
                if env:
                    env.sim_time = now
            self.tick += 1
            if run_engine:
                self.engine.on_tick(now)

    def set_actuator(self, actuator, allow_real_actions: bool) -> None:
        with self._lock:
            self.actuator = self.engine.actuator = actuator
            self.opts.allow_real_actions = self.engine.opts.allow_real_actions = allow_real_actions

    # ------------------------------------------------------------------ live loop
    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self.running = True
        self._thread = threading.Thread(target=self._loop, name=f"obs-{self.env_id[:8]}", daemon=True)
        self._thread.start()
        self._set_status("running")

    def pause(self) -> None:
        self._stop.set()
        self.running = False
        if self._thread:
            self._thread.join(timeout=15)
        self._set_status("paused")

    def _set_status(self, status: str) -> None:
        with self.db.session() as s:
            env = s.get(Environment, self.env_id)
            if env:
                env.status = status

    def _loop(self) -> None:
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                self.step()
                self.last_error = None
            except Exception as e:  # connector or cluster hiccup: keep going, surface it
                self.last_error = f"{type(e).__name__}: {e}"[:300]
                log.exception("collect failed for env %s", self.env_id)
            self._stop.wait(max(0.0, self.interval_s - (time.monotonic() - t0)))
        self.running = False
