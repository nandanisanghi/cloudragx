# Read-only Kubernetes connector

CloudRAG X can watch a real Kubernetes cluster as an **observed** environment. It uses the same twin, detectors,
root-cause analysis and Recovery Lab as the simulator. It never changes the cluster: observed environments are
read-only, so the policy denies every action and the incident ends with a *recommendation* for a human to apply.
If symptoms clear after that, CloudRAG X closes the incident and records the change that most likely fixed it.

## What it reads

| Source | Becomes |
|---|---|
| Deployments, StatefulSets | service nodes. Kind comes from the label `cloudragx.io/kind` (`api_gateway`, `service`, `worker`, `database`, `cache`, `message_queue`) or a name heuristic. Version is the image tag, config is the plain env values. Secret references are never read |
| Nodes, pod placement | `k8s_node` twin nodes (ready, cordoned); `runs_on` edges with pod counts |
| Env values naming another Service (`http://order:8080`) | `calls` edges, marked `inferred`; or declare them with label/annotation `cloudragx.io/depends-on: "db,cache:fronts"` |
| Kubelet `/stats/summary` | cpu and memory (% of the container limit) per workload and node |
| Pod status | restarts, ready replicas, OOMKilled terminations (as FATAL log lines) |
| Warning events | WARN log lines (BackOff, Unhealthy, FailedScheduling, …) |
| Each pod's Prometheus `/metrics` (pod template annotation `cloudragx.io/metrics-port`) | rps and error_rate from `http_requests_total{code}`; p95_ms from `http_request_duration_seconds{quantile="0.95"}` |
| Spec differences between collections | change events: image -> `deploy`, env/resources -> `config`, replicas -> `scale` |

| OpenTelemetry traces (OTLP/HTTP, pushed by the apps) | confirmed `calls` edges (`traced: True`), dependencies only traces reveal (`source: traces`), **external services** (callees that are not a watched workload become `external_api` nodes), per-edge latency/error evidence for diagnosis, and rps/error_rate/p95_ms for external services and for workloads without `/metrics` |

Workloads labelled `cloudragx.io/ignore: "true"` (load generators, jobs) are skipped. Control-plane nodes are skipped.

## Traces (OpenTelemetry)

Apps (or an OpenTelemetry Collector) export traces with OTLP/HTTP to `http://<api-host>:8000/otlp`; the receiver is
`POST /otlp/v1/traces` (JSON always; protobuf with the `otel` extra). Each observed environment has its own ingest key:

```bash
curl -s -X POST localhost:8000/api/v1/environments/<env-id>/ingest-key -H "authorization: Bearer <admin token>"
```

The response holds the key once (only its SHA-256 is stored) and the exporter settings:
`OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer crx_…`, `OTEL_EXPORTER_OTLP_PROTOCOL=http/json`.
The key can only add spans to that environment; it cannot read anything.
Rotating it replaces the old one. Limits: 5 MB and 20,000 spans per request, 1,200 requests per minute per environment.

Peer services are taken from `peer.service`, `server.address` or the URL host, minus the Kubernetes DNS suffix
(`order.shop.svc.cluster.local` → `order`). With head sampling, trace-derived rps is the sampled rate: compare it
over time, not across services.

## Permissions

`deploy/kind/rbac-reader.yaml` defines `cloudragx-reader` with **get / list / watch only**:

- core: nodes, nodes/proxy (kubelet stats), namespaces, pods, pods/proxy (app `/metrics`), services, events, configmaps
- apps: deployments, statefulsets, replicasets, daemonsets

`nodes/proxy` and `pods/proxy` are the sensitive ones. Drop `nodes/proxy` to run without CPU/memory, and drop
`pods/proxy` to run without request metrics. Everything else still works.

## Try it locally with kind (about 5 minutes)

Requires Docker and [kind](https://kind.sigs.k8s.io/).

```bash
kind create cluster --config deploy/kind/cluster.yaml
```

```bash
docker build -t cragx-demo:1.0 deploy/demo-app && docker build -t cragx-demo:1.1 --build-arg DEFAULT_ERROR_RATE=0.3 deploy/demo-app
```

```bash
kind load docker-image cragx-demo:1.0 cragx-demo:1.1 --name cloudragx
```

```bash
kubectl --context kind-cloudragx apply -f deploy/kind/shop.yaml -f deploy/kind/rbac-reader.yaml
```

```bash
deploy/kind/make-reader-kubeconfig.sh /tmp/cloudragx-reader.kubeconfig
```

```bash
cd backend && uv sync --extra llm --extra k8s && uv run cloudragx serve --port 8000
```

In the UI: **Settings → Connect a Kubernetes cluster**, with kubeconfig `/tmp/cloudragx-reader.kubeconfig` and
namespace `shop`. To add traces, create an ingest key for that environment (above) and give it to the shop:

```bash
kubectl --context kind-cloudragx -n shop create secret generic cloudragx-otlp --from-literal=headers="Authorization=Bearer <key>"
```

```bash
kubectl --context kind-cloudragx -n shop rollout restart deployment
```

The demo services send 20 % of traces to `http://host.docker.internal:8000/otlp`. Within a minute the twin shows the
`payment → psp` dependency and `psp` as an external service. `psp` runs in the unwatched `partners` namespace and
stands in for a third-party payment processor. Wait about 10 minutes so the detectors have a baseline, then break
something:

| Fault | Command | Expected |
|---|---|---|
| Bad release | `kubectl --context kind-cloudragx -n shop set image deployment/payment app=cragx-demo:1.1` | incident; root `payment`, bad deployment after `deploy payment 1.0 -> 1.1`; recommendation: roll back the deploy |
| Recover | `kubectl --context kind-cloudragx -n shop rollout undo deployment/payment` | incident closes as resolved outside CloudRAG X, citing the rollback |
| Memory leak | `kubectl --context kind-cloudragx -n shop set env deployment/order LEAK_MB_PER_MIN=40` | OOMKilled restarts on `order`; memory leak after a config change; recommendation: revert config |
| Third-party outage (needs traces) | `kubectl --context kind-cloudragx -n partners set env deployment/psp ERROR_RATE=0.6` | root `psp` (external, known only from traces), dependency outage; trace evidence `payment->psp` errors up; recommendation: fail over to a backup provider. Undo with `ERROR_RATE-`: the incident closes without citing a change, because the fix happened outside what CloudRAG X watches |

## Limits

- Kubernetes only (no AWS yet). One kubeconfig per environment, read from a path on the API host. The file is
  never uploaded or stored in the database.
- Request metrics need pods to expose Prometheus `/metrics` with the names above. Without them, detection relies on
  restarts, CPU, memory and events.
- Without traces, dependency edges come from env values or labels only. Traces need the apps (or a Collector) to export OTLP/HTTP; spans are kept for 2 hours in the local telemetry file (or in ClickHouse) and there is no tail sampling.
- Real-time detection needs about 10 minutes of history before the z-score detectors arm. Static thresholds and
  restart detection work immediately.
- Observed telemetry (metrics, logs, changes for 24 hours; spans for 2 hours) is written to a local SQLite file
  next to the database and reloaded when the API starts, and environments that were running resume collecting.
  Detector baselines survive a restart; only the minutes the API was down are missing.
