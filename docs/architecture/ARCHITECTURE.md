# CloudRAG X — Architecture (v2, redesigned)

> Status: v0.1 implemented 2026-11-16 (phases P0–P7 of section 9). Deviations from this design, on purpose:
>
> - **Telemetry path.** The simulator writes through the same `TelemetryStore` interface an OTLP pipeline would use,
>   but there is no OTel Collector yet. Default store is in-memory; `ClickHouseStore` implements the same interface
>   (`CLOUDRAGX_TELEMETRY_BACKEND=clickhouse`).
> - **Runtime.** The tick loop and incident engine run inside the API process (`runtime/env_runtime.py`) instead of a
>   separate worker. The engine is tick-driven and stateless between ticks (state lives in Postgres), so moving it to
>   a worker is a packaging change.
> - **Vectors.** Embeddings are stored as JSON and scored in Python; pgvector is installed in the Compose image but
>   not used yet.
> - **P8 (real cloud, read-only)** is not built: there is an ingestion endpoint and an untested Kubernetes actuator,
>   but no AWS/Kubernetes/Terraform discovery connectors.

## 0. What we are actually building (one paragraph)

A system that keeps a **living, time-travelling model of a cloud system** (the twin), notices when
that system drifts from normal, **explains why** using evidence it can point to, **predicts what
breaks next**, **tries fixes on a copy of the model first**, applies the safest fix only when policy
allows, and **checks that the fix actually worked**. Every step leaves an evidence trail, so the
same machinery doubles as a research testbed: replay an incident, swap one component off, measure
the difference.

The original spec lists 12 modules. Underneath them there are really only **four ideas**, and the
architecture is built around those instead of around the module list:

| Idea | What it means | Covers original modules |
|---|---|---|
| **1. One way in** | Simulated, real and hybrid sources all produce the *same* telemetry through the *same* pipe. "Simulation mode" is just a different source, not a different code path. | 01, 02 |
| **2. A temporal graph is the twin** | Infrastructure = a graph whose nodes, edges and state have time ranges. You can ask "what did it look like at 14:02?" and you can **branch** it ("what if we scale X?"). | 03, 06, 09 |
| **3. Analyzers are pure functions; the agent only orchestrates** | Detection, forecasting, RCA, blast radius are deterministic functions over (graph, telemetry window). The LLM never computes a result; it picks which analyzer to run next and writes the narrative. | 04, 05, 07, 08 |
| **4. Everything is a recorded decision** | Incidents, hypotheses, plans, approvals, executions, verifications are appended to one ledger. Audit, replay, evaluation and learning all read from it. | 10, 11, 12 |

---

## 1. Design principles

1. **Same pipeline for sim and real.** The simulator emits OpenTelemetry (OTLP) exactly like an
   instrumented app. If the slice works on simulated data it works on real data minus connectors.
2. **Provenance on every fact.** Every node, edge, data point and conclusion carries
   `origin ∈ {observed, simulated, predicted, inferred}` and `source_id`. The UI renders them
   differently and the policy engine refuses to act on `simulated` facts in a real environment.
3. **Control plane and data plane are separate.** Postgres holds decisions and the model;
   ClickHouse holds high-volume telemetry. They scale differently, so they are stored differently.
4. **Deterministic core, optional LLM.** The whole loop runs with no LLM key. The LLM improves
   planning and the written report; it is never needed for correctness.
5. **Ablations are config, not forks.** Every stage of the pipeline is a pluggable strategy
   behind an interface, so "without dependency graph" is a flag, not a second code base.
6. **Modular monolith first.** One Python service (API + workers) with hard module boundaries.
   Split into services only when a boundary has a real scaling reason.
7. **Nothing touches real infrastructure by default.** Real actuators are off unless an
   environment is explicitly marked `mutable` and a policy grants the action.

---

## 2. System overview

```mermaid
flowchart TB
  subgraph Sources
    SIM[Simulator<br/>virtual services + fault injection]
    K8S[Kubernetes API]
    AWS[AWS APIs + CloudWatch]
    IAC[Terraform / CFN state]
    APPS[Instrumented apps OTLP]
  end

  subgraph Ingest["Ingestion plane"]
    OTEL[OTel Collector<br/>single OTLP gateway]
    CONN[Connectors<br/>pull: inventory, config, events]
  end

  subgraph Data["Data plane"]
    CH[(ClickHouse<br/>metrics / logs / traces)]
  end

  subgraph Control["Control plane"]
    PG[(Postgres + pgvector<br/>twin, ledger, knowledge, auth)]
    TWIN[Twin Service<br/>temporal graph + branches]
    AN[Analyzer Library<br/>detect / forecast / RCA / blast]
    INC[Incident Engine<br/>state machine]
    INV[Investigator<br/>bounded agent loop]
    LAB[Lab<br/>branch + dynamics model]
    POL[Policy Gate]
    EXE[Executor<br/>actuators]
    VER[Verifier]
    RES[Research Harness<br/>replay, baselines, ablations]
  end

  UI[Next.js Control Center] <-- REST + SSE --> API[FastAPI]

  SIM -- OTLP --> OTEL
  APPS -- OTLP --> OTEL
  SIM -- inventory/events --> CONN
  K8S --> CONN
  AWS --> CONN
  IAC --> CONN
  OTEL --> CH
  CONN --> TWIN
  CONN -- metrics pulled from CloudWatch --> CH
  TWIN <--> PG
  AN --> CH
  AN --> TWIN
  INC --> AN
  INC --> INV
  INV --> AN
  INV --> LAB
  LAB --> TWIN
  INC --> POL --> EXE --> VER
  EXE -- sim actuator --> SIM
  EXE -- real actuators, off by default --> K8S
  VER --> AN
  INC & INV & POL & EXE & VER --> PG
  RES --> SIM
  RES --> INC
  API --- Control
```

### The core loop

```
observe ──► detect ──► open incident ──► investigate (RCA + blast radius)
   ▲                                              │
   │                                              ▼
verify ◄── execute ◄── policy gate ◄── plan + simulate in a twin branch
   │
   └──► close with confirmed cause ──► ledger ──► evaluation / learning
```

---

## 3. Components

### 3.1 Sources

| Source | Push / pull | Produces |
|---|---|---|
| **Simulator** | push OTLP + pull API | metrics, logs, traces, deploy/config events, inventory, ground truth (hidden) |
| Kubernetes | pull (watch API) | nodes, pods, deployments, services, events, restarts, limits |
| AWS | pull (boto3) | EC2/RDS/S3/Lambda/VPC inventory, CloudWatch metrics, CloudTrail changes |
| Terraform / CFN | pull (file / S3 state) | declared topology and config, drift against observed |
| Instrumented apps | push OTLP | traces → call edges, RED metrics |

Every connector implements one interface:

```python
class Connector(Protocol):
    kind: str
    def test(self) -> ConnectionStatus: ...
    def discover(self) -> Iterable[ResourceObservation]: ...      # nodes + edges + config
    def changes(self, since: datetime) -> Iterable[ChangeEvent]: ...  # deploys, config, scaling
    def metrics(self, q: MetricQuery) -> Iterable[MetricPoint]: ...   # only for pull sources
```

Retries, timeouts, secret redaction, timestamp normalisation and `origin` tagging live in a shared
base class, not in each connector.

### 3.2 Simulator (it is a product component, not test scaffolding)

The simulator is a **discrete-time dynamics engine** (1 tick = 1 simulated second, runs faster than
real time).

- **Topology**: gateway → frontend → auth / order / payment → db, cache, queue → workers.
- **Service model**: each service has capacity `c`, demand `λ(t)` (diurnal + noise), latency from a
  queueing curve `latency = base / (1 − ρ)` capped, errors rising past saturation, memory/CPU/conn
  pool as state variables. Downstream latency and errors propagate along call edges.
- **Faults** are pluggable `Fault` objects that mutate state over time: memory leak, connection pool
  exhaustion, bad deploy (error rate step after a deploy event), queue backlog, CPU saturation.
  Five ship first; adding a sixth is one class.
- **Scenario** = topology + workload + seed + list of timed faults + **ground truth**
  (root cause node, fault type, onset time, expected affected set, valid remediations).
- **Actuator API**: scale, restart, rollback, set limits, shift traffic, shed load. This is what the
  Executor calls in simulation mode — remediation really changes the simulated system, so
  verification is real, not scripted.
- **Ground truth is sealed**: written to a separate table the analyzers cannot read. Only the
  research harness reads it.

> **Research-validity rule (important).** The Lab's dynamics model (3.6) must *not* be the
> simulator's own code with perfect parameters, otherwise recovery planning is trivially "correct"
> and the evaluation is circular. The Lab uses a simplified model whose parameters are **fitted from
> observed telemetry**. The simulator has hidden mechanics and noise the Lab does not know about.

### 3.3 Ingestion and data plane

- **OTel Collector** is the single push gateway. Simulator and real apps both send OTLP; the
  collector batches, redacts (attribute processor), tags `origin`, and writes to ClickHouse via
  the ClickHouse exporter.
- **ClickHouse** tables: `metrics` (gauge/sum/histogram), `logs`, `traces` (spans). Partitioned by
  day, TTLs per environment, materialized views for 1-minute rollups and per-service RED metrics.
- **Log processing** (in collector + a small worker): severity normalisation, template mining
  (Drain3) for error grouping, correlation-ID extraction.
- **Trace processing**: a materialized view aggregates span parent/child pairs into
  `service_calls(caller, callee, rate, p95, error_rate)` per minute. That view is what keeps the
  twin's call edges current.

Why ClickHouse and not Prometheus + Jaeger + OpenSearch: one columnar store answers metrics, logs and
traces with SQL, joins them on time + service + trace_id (which is exactly what RCA needs), and
scales to production volumes. Prometheus/Grafana/Jaeger stay available as an optional
`observability` compose profile for watching CloudRAG X itself.

### 3.4 Twin Service — the temporal reliability graph

This is the heart of the system.

**Model**

```
Node(id, kind, name, env_id, attrs, origin, valid_from, valid_to)
Edge(id, src, dst, kind, attrs, origin, valid_from, valid_to)
    kind ∈ calls | depends_on | runs_on | connects_to | stores_in | publishes_to | consumes_from
StateSample(node_id, t, health, cpu, mem, rps, p95, err_rate, saturation, ...)   # rollups, from ClickHouse
Snapshot(id, env_id, t, graph_hash)        # materialised at incidents and on demand
Branch(id, parent_snapshot_id, overlay_ops[], created_by, purpose)
```

- **Bitemporal**: `valid_from/valid_to` say when something was true; a separate `observed_at` says
  when we learned it. Lets us replay "what did the system know at 14:02", which is what makes
  incident replay honest.
- **Branching (copy-on-write)**: a branch is a parent snapshot + a list of overlay ops
  (`scale(order, 6)`, `remove_edge(...)`, `set(db.max_conn, 200)`). Nothing is copied. What-if,
  recovery simulation and hybrid mode all use branches. Hybrid mode = real snapshot + overlay that
  adds simulated nodes.
- **Storage**: Postgres tables above. **Compute**: an in-memory NetworkX `MultiDiGraph` built per
  (env, time, branch) and cached by `graph_hash`. NetworkX is fine to ~10⁵ nodes; the `GraphView`
  interface lets us swap to igraph/rustworkx later without touching analyzers.
- **Sync**: reconciler loop per environment — `discover()` → diff against current graph → close old
  intervals, open new ones → emit `topology_changed` events. Stale-data detection = node not
  re-observed within `2 × sync_interval` → `health=unknown`.
- **Criticality**: business weight (declared) × structural centrality (who depends on it) — used by
  blast radius and policy.

### 3.5 Analyzer Library

Pure, typed, side-effect-free functions. Each returns a result *with its evidence*.

```python
class Analyzer(Protocol[I, O]):
    name: str; version: str
    def run(self, ctx: AnalysisContext, inp: I) -> AnalyzerResult[O]   # result + evidence[] + assumptions[]
```

`AnalysisContext` = (env, time window, graph view, telemetry client, config flags). Config flags are
how ablations switch parts off.

| Family | Analyzers (first set) | Notes |
|---|---|---|
| **Detect** | static threshold, rolling z-score / MAD, seasonal (STL residual), Isolation Forest multivariate | each emits `Anomaly(node, metric, onset, score, method)` |
| **Change points** | PELT / BOCPD on key series (`ruptures`) | gives precise onset times for temporal ordering |
| **Forecast** | Holt-Winters / ETS for saturation, linear-trend-to-limit for memory and disk, quantile GBM (XGBoost) for SLO-breach risk | predictions carry horizon, interval, model id/version; "risk score" is never labelled a probability unless calibrated |
| **Change correlation** | deploys/config changes within window, ranked by temporal proximity to onset + graph distance | |
| **RCA** | see below | |
| **Blast radius** | forward propagation over the graph | |
| **SLO** | burn rate (multi-window), error budget remaining | used by detection and verification |

**RCA design** — three independent signals combined, each one switchable for ablation:

1. **Temporal precedence**: anomaly onsets ordered in time; causes precede symptoms.
2. **Graph structure**: personalised PageRank / random walk on the *reversed* call graph weighted
   by anomaly score (MicroRCA-style) — symptoms point back toward the source.
3. **Change evidence**: a deploy or config change on/near the candidate shortly before onset.

Output is a ranked list of `Hypothesis(candidate_node, fault_class, score, supporting[],
contradicting[], tests_to_run[])`. Language rule enforced in the report generator: **"consistent
with", never "caused by"**, unless a confirmation test (e.g. rollback in a branch fixes it in the
simulation and in reality) passes.

**Blast radius**: traverse from origin along dependency direction, attenuating by edge weight
(call share) and target headroom. Each affected node is marked `observed` (already anomalous) or
`predicted` (not yet), with an estimated time-to-impact and the path that leads there.

### 3.6 Lab — counterfactual simulation

- Input: incident snapshot + candidate actions.
- For each action: create a branch, apply the action as overlay ops, roll a **fitted dynamics
  model** forward N minutes (same queueing equations as the simulator, but parameters estimated
  from the last hour of observed data; Monte Carlo over parameter uncertainty).
- Output per action: expected health curve with interval, time-to-recover, cost delta, blast
  radius of the action itself, regression risk, reversibility. Ranked by a configurable utility
  (`benefit − λ·risk − μ·cost`).
- Every result records its assumptions and the parameter fit quality, and is labelled `predicted`.

### 3.7 Incident Engine

An explicit state machine, persisted in Postgres, driven by a worker:

```
DETECTED → TRIAGED → INVESTIGATING → DIAGNOSED → PLANNING → AWAITING_APPROVAL
   → EXECUTING → VERIFYING → RESOLVED
                      ↘ ROLLED_BACK → PLANNING (retry, bounded)
                      ↘ ESCALATED (human)
RESOLVED → CLOSED (human or harness confirms root cause; label feeds evaluation)
```

- **Detection → incident**: anomalies are grouped into one incident by time window + graph
  connectivity (anomalies on connected nodes within Δt merge), so one DB problem is one incident,
  not twelve alerts.
- Each transition is a ledger event, so the UI timeline, audit log and replay are the same data.

### 3.8 Investigator — bounded agent

- **Tools** are thin wrappers over analyzers and twin/telemetry queries: `query_metrics`,
  `search_logs`, `get_trace_breakdown`, `get_neighbours`, `list_changes`, `run_detector`,
  `rank_root_causes`, `blast_radius`, `search_runbooks`, `simulate_actions`, `check_slo`.
  All read-only. There is no shell tool and no actuator tool.
- **Loop**: plan → call tool → record `Step(tool, args, result_ref, evidence_ids)` → update
  hypothesis board → stop when (top hypothesis margin > threshold) or (step / time / token budget
  hit). Tool outputs are stored by reference; the agent's text can only cite evidence ids that exist,
  which is checked before the report is saved. Uncited claims are rejected.
- **Deterministic fallback**: a fixed playbook (detect → changes → RCA → blast radius → lab) that
  runs when no LLM is configured. It is also baseline E in the research harness's "no LLM" ablation.
- **LLM interface**: provider-agnostic `LLMClient` (Anthropic, OpenAI, local via OpenAI-compatible
  endpoint). Defaults to the strongest available model; budget per investigation is configurable.

### 3.9 Knowledge (optional RAG)

- Runbooks, past incident reports (auto-generated from closed incidents), docs.
- Postgres: chunks + `tsvector` (BM25-like) + `pgvector` embeddings → hybrid retrieval with
  reciprocal rank fusion → optional cross-encoder rerank.
- Used only as a tool by the Investigator and as "related runbooks" in the UI. Retrieved text is
  data: it can suggest an action, never authorise one.
- Naming note: since retrieval is supporting, not core, consider "CloudRAG X" as the brand only;
  the architecture does not depend on RAG.

### 3.10 Action plane: Policy Gate → Executor → Verifier

**Action catalog** (typed, not free-form):

```yaml
- id: k8s.scale_deployment
  params: {namespace: str, name: str, replicas: int}
  reversible: true            # inverse: scale back to previous replicas
  max_blast: service
  default_level: 2
- id: k8s.rollout_undo
  reversible: true
  default_level: 2
- id: aws.rds.modify_instance_class
  reversible: slow
  default_level: 4
```

**Autonomy levels**: L0 read-only · L1 recommend · L2 human-approved low risk · L3 pre-authorised
narrow scope · L4 high impact, always human.

**Policy Gate**: evaluates `(action, target, environment, risk from Lab, criticality, time, actor)`
against policies in YAML (pluggable to OPA/Rego later). Result: `deny | require_approval(level) |
allow`. Environment flags: `simulated`, `read_only` (default for real), `mutable` (explicit opt-in).

**Executor**: actuator per platform (`SimActuator`, `K8sActuator`, `AwsActuator`). Idempotency key per
execution, timeout, captured pre-state, stored inverse action. Real actuators are compiled in but
disabled unless the environment is `mutable`.

**Verifier**: watches the target and its dependents for a verification window using the same SLO
analyzers. Pass = SLO back within budget and no new anomalies in the blast radius. Fail →
auto-rollback if the policy allows, else escalate. An incident is never resolved because an API
call returned 200.

### 3.11 Ledger, learning and research harness

**Ledger** = append-only `events` table (`id, env_id, incident_id, type, actor, payload, origin,
created_at`). Incidents, hypotheses, evidence, plans, approvals, executions, verifications,
feedback all emit events; read models (tables the UI queries) are projections of them.

**Research harness** (`experiments/`):

- `Run = scenario set × seeds × pipeline config × baseline/ablation`, declared in YAML.
- Harness starts the simulator headless (accelerated time), drives the full loop, then joins
  results with the sealed ground truth.
- **Baselines** map to pipeline configs: A threshold only · B statistical detection ·
  C RCA without graph · D RCA with graph · E full system.
- **Ablations**: flags `graph=off`, `temporal=off`, `hybrid_retrieval=off`, `rerank=off`,
  `forecast=off`, `lab=off`, `llm=off`.
- **Metrics**: detection P/R/F1, FPR, lead time · forecast MAE/RMSE, event P/R, calibration
  (Brier, reliability curve) · RCA top-1/top-k, macro-F1, evidence precision/coverage,
  latency · recovery success, MTTR, unnecessary-action rate, rollback rate, cost delta, SLO recovery
  time.
- **Validity safeguards**: tune on a dev scenario set, report on a held-out set (different seeds,
  workloads and fault parameters); noise and missing-data injection; model mismatch between
  simulator and Lab; every report stamped `synthetic` with git sha + config hash.
- Outputs: CSV/JSON + a generated Markdown report per run.

**Learning** is offline and gated: closed incidents become labelled examples; retraining produces a
new `model_version` that is promoted only if it beats the current one on the held-out set. No
self-modifying models in the live loop.

---

## 4. Data model (control plane, Postgres)

Grouped instead of 30 loose tables:

| Group | Tables |
|---|---|
| Identity | `organizations`, `users`, `memberships(role)`, `api_keys` |
| Environments | `environments(mode: simulated/observed/hybrid, mutability)`, `connections` (secrets in a secret store, only refs here) |
| Twin | `nodes`, `edges` (bitemporal), `snapshots`, `branches`, `sync_runs` |
| Analysis | `anomalies`, `predictions`, `model_versions` |
| Incidents | `incidents`, `hypotheses`, `evidence`, `investigations`, `investigation_steps` |
| Action | `action_catalog`, `policies`, `plans`, `plan_options` (Lab results), `approvals`, `executions`, `verifications` |
| Knowledge | `documents`, `chunks(tsvector, embedding vector)` |
| Ledger / audit | `events` (append-only), `audit_log` (security-relevant subset, immutable) |
| Research | `scenarios`, `ground_truth` (sealed, separate schema + role), `experiment_runs`, `experiment_results` |

Every table carries `org_id` (tenant boundary, enforced with Postgres row-level security), and
`created_at`. Facts carry `origin`.

Telemetry (ClickHouse): `metrics`, `logs`, `traces`, plus materialized views `metrics_1m`,
`service_red_1m`, `service_calls_1m`. Every row carries `org_id`, `env_id`, `origin`.

---

## 5. Runtime and deployment

| Process | Role |
|---|---|
| `api` | FastAPI: REST `/api/v1/*`, SSE `/api/v1/stream` |
| `worker` | incident state machine, sync loops, investigations, verification windows; durable jobs in Postgres (`FOR UPDATE SKIP LOCKED`) |
| `simulator` | separate process; OTLP out, actuator + control API in |
| `otel-collector` | OTLP gateway |
| `postgres` | pgvector-enabled |
| `clickhouse` | telemetry |
| `web` | Next.js |
| profile `observability` | Prometheus, Grafana, Jaeger — optional, for monitoring CloudRAG X itself |

One `docker compose up` runs everything locally with no cloud credentials.

**Scaling path** (designed in, not built yet): workers scale horizontally (job table is the
coordination point); if workflows get long-running and complex, the job runner is swapped for
Temporal behind the same `Workflow` interface; ClickHouse goes clustered; the twin graph cache moves
to a dedicated twin service if graph sizes exceed one process.

---

## 6. Security model

- Auth: OIDC-ready; local mode uses email + password with argon2 and JWT sessions.
- RBAC roles: `viewer`, `responder` (can approve L2), `admin` (policies, connections, L4 approvals).
- Tenant isolation via `org_id` + Postgres RLS; ClickHouse queries always go through a client that
  injects `org_id`/`env_id` filters.
- Cloud credentials: read-only IAM role / kube service account by default; write credentials are
  a separate connection that only the Executor can load.
- Agent sandbox: allow-list of read-only tools, step/time/token limits, no shell, no network beyond
  the API.
- Redaction in the collector and in connector base class (secrets, emails, tokens) before storage.
- Every approval and execution is written to the immutable `audit_log`.

---

## 7. Frontend (Next.js + TypeScript + Tailwind + shadcn/ui + React Flow + Recharts)

The spec's 12 pages collapse into **7 workspaces**, organised around how an SRE actually works:

| Workspace | What lives there |
|---|---|
| **Overview** | env health, SLOs, active incidents, risk forecasts, live anomaly feed |
| **Twin** | React Flow topology, **time slider** (past states), origin filters, node drawer (state, history, metrics), branch switcher |
| **Incidents** | list → incident room: timeline, affected services, hypothesis board with evidence, blast-radius overlay on the graph, agent trace, report |
| **Lab** | build scenario / pick incident, compare strategies side by side (curves, cost, risk, assumptions) |
| **Actions** | approval queue, execution status, verification results, rollback history |
| **Signals** | logs / metrics / traces explorer (ClickHouse backed), correlated by time + service |
| **Research** | scenario library (start / pause / reset / replay), experiment runs, metric tables, ablation charts |
| Settings | users, roles, connections, LLM provider, policies, audit log |
| Knowledge | lives as a tab in Settings + a panel in the incident room |

Live updates over SSE. Any control without a working backend is shown disabled with a reason.

---

## 8. Repository layout

```
cloudragx/
  backend/
    cloudragx/
      api/            # routers, schemas, SSE
      core/           # config, logging, db sessions, auth, tenancy
      ledger/         # events + projections
      connectors/     # base + sim, k8s, aws, terraform
      telemetry/      # ClickHouse client, query builders
      twin/           # model, reconciler, graph view, branches
      analyzers/      # detect/, forecast/, rca/, blast/, slo/, changes/
      incidents/      # state machine, grouping
      investigator/   # agent loop, tools, llm/, fallback playbook
      knowledge/      # ingest, hybrid search
      lab/            # dynamics model, parameter fitting, ranking
      actions/        # catalog, policy gate, actuators/, verifier
      workers/        # job runner
    migrations/       # Alembic
    tests/
  simulator/
    cloudragx_sim/    # engine, services, faults/, scenarios/, actuator API, OTLP exporter
    scenarios/        # YAML scenario definitions + ground truth
  experiments/
    configs/  harness/  reports/
  web/                # Next.js app
  deploy/
    compose/  otel/  clickhouse/  grafana/
  docs/
    architecture/  research/  security/  api/  runbooks/
  docker-compose.yml  Makefile  .env.example  README.md
```

---

## 9. Build plan (re-cut into vertical slices)

Each phase ends runnable, tested and documented.

| Phase | Deliverable | Done when |
|---|---|---|
| **P0 Foundation** | monorepo, compose (pg, clickhouse, collector), FastAPI skeleton, Alembic, auth, Next.js shell, CI | `docker compose up` → login → empty Overview; CI green |
| **P1 Simulated world** | simulator engine, topology, 5 faults, OTLP → ClickHouse, sim connector → twin nodes/edges | metrics/logs/traces visible in Signals; Twin graph renders live |
| **P2 Detect + incident** | detectors, change points, SLO burn, anomaly grouping, incident state machine, ledger, SSE | starting scenario 2 opens one incident on the dashboard within N sim-seconds |
| **P3 Diagnose** | RCA (3 signals), change correlation, blast radius, hypothesis board, deterministic investigator | top-1 cause is reported with evidence for each scenario; research harness v0 scores it |
| **P4 Recover** | action catalog, Lab (fitted model + branches), policy gate, approvals, sim actuator, verifier, rollback | full loop on all 5 scenarios: incident → plan → approve → execute → verified resolved |
| **P5 Predict** | forecasters, SLO-breach risk model, temporal train/test, calibration | predictions with intervals in UI; forecast metrics in harness |
| **P6 Agent + knowledge** | LLM client, agent loop over tools, evidence-citation check, hybrid retrieval | agent vs fallback comparison runs in harness |
| **P7 Research** | baselines A–E, ablations, held-out sets, reports | one command regenerates all tables and charts |
| **P8 Real cloud (read-only)** | k8s + AWS + Terraform connectors, hybrid mode | twin built from a real kind/EKS cluster; documented as tested/untested |
| **P9 Hardening** | RLS, rate limits, security review, perf checks, docs | security checklist passes; docs match code |

The original acceptance checklist (20 items) maps onto P0–P7; P8 and P9 add real-cloud and
hardening.

---

## 10. What changed vs the original spec, and why

| Original | Redesign | Reason |
|---|---|---|
| 12 modules as separate subsystems | 4 core ideas, analyzers as a library | less glue code, clean ablations |
| Simulation mode as its own path | simulator speaks OTLP through the same pipeline | sim-proven = real-ready |
| Prometheus + Jaeger + OpenSearch + Qdrant + Redis | ClickHouse (telemetry) + Postgres/pgvector (everything else) | two stores instead of six; cross-signal joins in SQL; scales |
| Static graph + snapshots | bitemporal graph + copy-on-write branches | real time-travel, what-if and hybrid mode share one mechanism |
| Lab reuses simulator | Lab uses a fitted, simplified model | avoids circular evaluation |
| Agent as central brain | agent orchestrates deterministic analyzers, must cite evidence ids | correctness without LLM, no invented results |
| ~30 tables | grouped schema + append-only ledger | audit, timeline and replay from one source |
| 13 UI pages | 7 workspaces | follows the SRE workflow |
| 10 milestones by layer | 10 phases by vertical slice | something working end-to-end from P2 onward |

## 11. Open decisions

1. **ClickHouse vs Postgres-only for telemetry.** ClickHouse is the scalable choice and recommended;
   Postgres-only (TimescaleDB) would be one container fewer but hits limits on logs/traces at
   real-cloud volume.
2. **Default LLM provider** for the agent (any provider works behind the interface).
3. **Product name**: keep "CloudRAG X" or rename since RAG is not the core.
