# CloudRAG X

**Autonomous Cloud Reliability Intelligence.** A software-defined digital twin of a cloud system that detects
abnormal behaviour, explains it with evidence, predicts what breaks next, tries fixes on a copy first, applies
the safest one only when policy allows, and verifies recovery from telemetry. Every step is recorded, so the
same machinery is a reproducible research testbed.

No hardware, no cloud account and no paid service is needed to run it. Simulation is the default mode.

> Status (2026-11-17): v0.4. The full loop works end to end on **ten** demo fault scenarios plus a no-fault control
> run, and on a **hard benchmark suite** of seven more (gradual, flapping, low-severity, noisy, and two faults at once),
> from the API and from the UI. Each is covered by an automated acceptance test. A **read-only Kubernetes
> connector** watches a real cluster with the same pipeline; it diagnoses and recommends but never acts
> ([docs/kubernetes.md](docs/kubernetes.md)), and a **read-only AWS connector** does the same for one account/region
> ([docs/aws.md](docs/aws.md); tested against mocked AWS, not yet a live account). Demo walkthrough: [docs/demo-script.md](docs/demo-script.md).
> Synthetic held-out results (fresh seeds 401–410): [docs/research/results-v0.4.md](docs/research/results-v0.4.md).
>
> **v0.9 (2026-11-29): first test on real fault data.** On RCAEval (245 real fault injections on Online Boutique:
> RE1, RE2, RE3), the root-cause ranking reaches AC@1 0.71–0.84 on infrastructure faults. That is level with the best
> metric-only baselines (N-Sigma, and BARO once one degenerate column is removed) and ahead of CIRCA. On code-level
> bugs it reaches 0.63–0.73, behind CIRCA, N-Sigma and BARO (0.87). The dependency graph helps on all three datasets
> (+0.15 to +0.23 AC@1). See [docs/research/results-v0.9-rcaeval.md](docs/research/results-v0.9-rcaeval.md).
>
> **v1.0 (2026-11-29):** an **Ask** assistant answers questions about an environment with linked evidence and saves
> conversations; **approved AWS fixes** (Lambda/ECS rollback, Lambda config and SQS consumer, DynamoDB capacity,
> scaling) behind four locks ([docs/aws-remediation.md](docs/aws-remediation.md)); a read-only **Terraform** connector
> adds declared dependencies and drift ([docs/terraform.md](docs/terraform.md)). AWS parts are tested on moto only;
> the step-by-step live run is [docs/live-aws-runbook.md](docs/live-aws-runbook.md).
>
> **v1.1 (2026-12-01):** **multi-cloud**: AWS, Azure and Google Cloud in one digital twin with cross-cloud
> dependencies ([docs/multicloud.md](docs/multicloud.md)); **early warning**: prior-fault detection that flags a drift
> before the regular alarm and opens a preventive incident when a limit will be hit within 15 minutes
> ([docs/early-warning.md](docs/early-warning.md)).

## What works today

| Area | State |
|---|---|
| Simulator | 10-component virtual system (gateway, frontend, auth, order, payment, worker, Postgres, Redis, queue on 3 k8s nodes, plus an external payment provider), queueing dynamics, cache hit ratio, disk, packet loss, metrics/logs/traces/change events, 10 fault scenarios + control run, benign "decoy" deploys, seeded and reproducible |
| Digital twin | Bitemporal graph (time-travel queries), sync with change detection, snapshots, copy-on-write what-if branches, criticality, stale-data flag |
| Detection | Static thresholds, robust rolling z-score (consecutive and M-of-N intermittent rules), Isolation Forest (multivariate), change-point onset refinement, anomaly → incident grouping by time + graph distance; a diagnosed incident only absorbs symptoms its root can explain, the rest is split into a separate incident (two independent faults → two incidents) |
| Prediction | Linear trend-to-limit (memory, connections, queue depth, CPU) and Holt smoothing for SLO breach, with intervals; scores labelled *uncalibrated* |
| Early warning (prior-fault detection) | Watches series that have *not* alarmed yet: EWMA chart + CUSUM (after a 5-point median), Mann-Kendall trend + Theil-Sen slope with time-to-limit, traffic-adjusted residuals for load-driven metrics, change and WARN-log precursors; noisy-OR fusion that needs two independent evidence families; a limit crossing inside 15 min opens a **preventive incident** that goes through RCA, Lab and approval before the failure ([docs/early-warning.md](docs/early-warning.md)) |
| Multi-cloud | AWS + Azure + Google Cloud as one twin: read-only Azure (Resource Graph, Azure Monitor, Activity Log) and GCP (Cloud Asset Inventory, Cloud Monitoring, audit logs) connectors, cross-cloud edges from host names, tags and explicit links, per-cloud partial-outage tolerance; four simulated multi-cloud scenarios. Azure/GCP live sources are fixture-tested only ([docs/multicloud.md](docs/multicloud.md)) |
| Root cause | Temporal precedence + personalised PageRank on the causal graph + change correlation + severity; explained-away check; supporting and contradicting evidence; "consistent with" language |
| Blast radius | Dependency-semantics impact graph; observed vs predicted impact per service |
| Investigation | Bounded tool-using investigator: deterministic playbook by default, Claude (`claude-opus-5-5`) agent when a key is configured, same read-only tools, evidence-citation check, deterministic fallback |
| Recovery Lab | Candidate actions simulated on twin branches with a *fitted* model (not the simulator's code), Monte Carlo intervals, cost/risk/durability, utility ranking |
| AWS remediation | Opt-in, approval-only fixes on AWS: Lambda rollback from published versions (code or config, values never stored), re-enable a stopped SQS consumer, DynamoDB capacity revert, ECS rollback/scale/restart, ASG scale/refresh; needs the server switch, a mutable environment with a separate actions profile, a human approval and a `cloudragx:remediate=true` tag; every fix has an inverse for auto-rollback ([docs/aws-remediation.md](docs/aws-remediation.md)) |
| Terraform (read-only) | tfstate v4 or `terraform show -json` → declared nodes and edges keyed like the AWS connector; drift (missing, unmanaged, config) as INFO/WARN signals; no secret values kept ([docs/terraform.md](docs/terraform.md)) |
| Safety | Typed action catalog (scale, scale tier, restart, rollback deploy/config, drain node, fail over dependency, expand volume, shed load), policy gate (L0–L4), approvals, idempotent execution, audit log, auto-rollback on failed verification, real actions off unless explicitly enabled |
| Verification | Post-action health and SLO checks per affected service, trend-to-limit regression check, one extension when metrics are still recovering; failing checks owned by another open incident are attributed to it instead of failing this fix |
| Kubernetes (read-only) | Discovery of Deployments/StatefulSets/Pods/Nodes into the twin, call edges inferred from env or declared by label, CPU/memory from kubelet stats, restarts/OOMKilled/Warning events, request rate/errors/p95 from pod Prometheus metrics, deploy/config/scale change events; OpenTelemetry traces (OTLP/HTTP receiver with per-environment ingest keys) confirm dependencies, reveal external services and supply per-edge evidence; get/list/watch-only RBAC; recommendations only, incident closed when a human fix clears the symptoms. Tested live on a local kind cluster with a demo shop |
| AWS (read-only) | ALB/NLB, Auto Scaling groups, EC2, ECS services, RDS, DynamoDB, ElastiCache, Lambda, SQS, API Gateway (REST + HTTP) into the twin; edges from target groups, API integrations, event sources, Lambda/ECS env (values never stored), security groups and tags; CloudWatch metrics with a 3 h backfill, discovery-diff and CloudTrail changes, alarms; least-privilege IAM policy and a monthly CloudWatch cost estimate/cap |
| Research | Baselines A–E, 7 ablations, held-out seeds, CSV/JSON/Markdown reports, all marked synthetic; RCAEval adapter (`cloudragx rcaeval`) scores root-cause ranking on real fault data against RCAEval's own baselines, with tie-aware AC@k |
| UI | Next.js control centre: overview, twin (React Flow, time travel, blast radius), signals, incident room, Lab, approvals, scenarios & experiments, knowledge, settings/audit |
| Knowledge | Markdown runbooks, BM25 + hashed-vector hybrid search with RRF and rerank, closed incidents become searchable reports |
| Ask (assistant) | Chat page that answers questions about an environment from read-only tools, with every claim linked to its source; Claude when a key is configured, keyword answers otherwise; invented citations are removed; cannot take actions; conversations saved per user ([docs/assistant.md](docs/assistant.md)) |

## Run it locally (no Docker)

Requirements: Python 3.12 with [uv](https://docs.astral.sh/uv/), Node 20+.

```bash
cd backend && uv sync --extra llm && uv run cloudragx serve --port 8000
```

```bash
cd web && npm install && npm run dev
```

Open http://localhost:3000 and sign in with `admin@cloudragx.local` and the password in
`CLOUDRAGX_ADMIN_PASSWORD` (development default: see `backend/cloudragx/core/config.py`; change it via `.env`).
Then: **Scenarios & Research → Launch** a fault scenario, press **Jump to fault**, watch it on **Overview / Digital
Twin**, open the incident, approve the proposed action and watch verification. See [docs/demo-script.md](docs/demo-script.md).

| # | Scenario | Root cause | Correct fix |
|---|---|---|---|
| 1 | Memory leak | `order` release | roll back deploy |
| 2 | DB connection exhaustion | `db` config | revert config |
| 3 | Bad deployment | `payment` release | roll back deploy |
| 4 | Queue backlog | `worker` config | revert config |
| 5 | CPU saturation | `auth` config | revert config |
| 6 | Cache degradation | `cache` config | revert cache config |
| 7 | Node network degradation | Kubernetes `node-b` | drain node |
| 8 | Payment provider outage | external `payment-gw` | fail over |
| 9 | Traffic surge | ingress demand | scale the saturated tier |
| 10 | Disk filling up | `db` replication slot | revert config |

Hard benchmark suite (`--suite hard`, also launchable from the UI):

| Scenario | What makes it hard |
|---|---|
| Slow memory leak | ~5x slower leak; no sharp change for many minutes |
| Flapping errors after a deploy | errors come and go every 20–50 s |
| Low-severity bad release | ~6 % errors, below static alert thresholds |
| Cache degradation in noisy telemetry | 2.5x noise, benign latency hiccups, six decoy changes |
| Two unrelated faults at once | auth CPU and worker consumers fail in the same minute; needs two incidents and two fixes |
| Second fault during an incident | payment deploy fails, then the cache breaks 2.5 min later while the first is being fixed |
| Noisy control run | no fault; measures false alarms under noise |

With no `CLOUDRAGX_DATABASE_URL`, the API uses a local SQLite file. Telemetry is served from memory; observed
(real) telemetry is also written to `<database>.telemetry.db` and reloaded on start, so baselines survive a restart
and running observed environments resume on their own (`CLOUDRAGX_TELEMETRY_BACKEND=memory` turns this off).

## Run with Docker Compose

```bash
cp .env.example .env   # set CLOUDRAGX_JWT_SECRET and CLOUDRAGX_ADMIN_PASSWORD
```

```bash
docker compose up --build
```

Postgres (pgvector) is the control-plane database; migrations run at API start. Add ClickHouse as the telemetry
store with `docker compose --profile clickhouse up` and `CLOUDRAGX_TELEMETRY_BACKEND=clickhouse`.

## Headless research

```bash
cd backend && uv run cloudragx scenario bad-deployment --seed 7
```

```bash
cd backend && uv run cloudragx experiment --name my-run --split test --suite all
```

Writes `results.csv`, `summary.json` and `report.md` to `experiments/reports/`. See
[docs/research/methodology.md](docs/research/methodology.md) for metric definitions and validity safeguards.

## Tests

```bash
cd backend && uv run pytest
```

```bash
cd web && npm run build
```

API tests can also run against Postgres: set `CLOUDRAGX_TEST_DATABASE_URL` to a Postgres URL.

## Repository layout

```
backend/cloudragx/
  api/            FastAPI app, routers (/api/v1/*), SSE stream
  core/           config, security (scrypt + JWT), bootstrap, JSON logging
  db/             SQLAlchemy models (control plane), bitemporal twin tables, ledger
  telemetry/      unified schema, in-memory store, durable (SQLite write-through) store, ClickHouse store
  simulator/      dynamics engine, faults, scenarios (sealed ground truth)
  twin/           graph view (impact/causal semantics, branches), persistence + sync
  analyzers/      detect, forecast, rca, blast, slo; PipelineConfig, baselines, ablations
  investigator/   read-only tools, deterministic playbook, Claude agent loop
  lab/            fitted counterfactual model and strategy ranking
  actions/        catalog, policy gate, actuators (sim, kubernetes)
  incidents/      engine (state machine), ledger
  knowledge/      chunking, hybrid search, seed runbooks
  research/       harness, metrics, reports
  runtime/        per-environment tick loop
backend/migrations/  Alembic
web/                 Next.js control centre
experiments/         reports (generated)
docs/                architecture, research, security
```

## Limitations

- **Kubernetes is read-only and request metrics need Prometheus-style `/metrics` on pods** (or traces). Trace
  ingestion is OTLP/HTTP only (no gRPC) and spans are kept for 2 hours in the local telemetry file unless ClickHouse is configured. The AWS connector covers ALB/ASG/EC2/ECS/RDS/DynamoDB/ElastiCache/Lambda/SQS/API Gateway and has not been run against a live account, and neither have AWS remediation and the Terraform connector (moto and
  fixture files only). The
  Kubernetes actuator exists but is untested and stays disabled.
- The simulator, detectors and scenarios were built by the same author. Results measure behaviour on these synthetic
  scenarios only; see the threats-to-validity section of the methodology. Real-data validation so far covers
  root-cause ranking on one system (Online Boutique, RCAEval RE1/RE2/RE3); detection timing, the Lab and recovery
  are still validated only in the simulator.
- On Windows with Application Control, the `cloudragx.exe` launcher can be blocked; `uv run python -m cloudragx.cli`
  runs the same commands.
- Simulated environments live in the API process memory; restarting the API stops them (incidents and history persist).
- The embedded runtime runs in the API process. For multiple API replicas, move it to a dedicated worker.
- Vector search uses deterministic feature-hashing embeddings stored as JSON; pgvector is the planned scale path.
- Prediction risk scores are not calibrated probabilities.
- The LLM investigator has been written against the documented API but not exercised in this repository's tests
  (no key in CI); the deterministic investigator is what the tests cover.
