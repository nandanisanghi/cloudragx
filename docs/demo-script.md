# Demo script

Ten fault scenarios plus a no-fault control run, each with a different root cause and a different correct fix.
Every one is covered by an automated acceptance test (`backend/tests/test_pipeline.py`): detected, correct root
cause and fault class, correct action, recovery verified from telemetry, no false alarms.

## Setup (once)

```bash
cd backend && uv run cloudragx serve --port 8000
```

```bash
cd web && npm run dev
```

Sign in at http://localhost:3000. Open **Scenarios & Research**.

## Running one scenario (~1–2 minutes)

1. Untick **auto-remediate** to show the human approval step, or tick it to show the L3 autonomous path.
2. Click **Launch** on a scenario, then **Jump to fault** (skips the 15-minute warm-up). Set speed to 4 tick/s.
3. Switch to **Digital Twin**: the suspected origin turns red and affected services amber; failure-path edges animate red.
4. Open the incident from the banner. Show the hypotheses (with supporting and contradicting evidence), the
   investigation trace, the blast radius and the Recovery Lab options.
5. **Approve** the top option. Watch EXECUTING → VERIFYING → RESOLVED and the per-service verification checks.
6. **Reset** before the next scenario, or launch a new one.

One tick is 10 simulated seconds. Detection takes about 1 simulated minute after the fault; investigation waits
1 minute for symptoms to settle; verification watches 5 simulated minutes after the fix.

## The ten scenarios and what to say

| # | Scenario | What the system finds | Fix it chooses | Point to make |
|---|---|---|---|---|
| 1 | Memory leak | `order`, memory leak after deploy v2.4.1 | roll back the deploy | prefers the durable fix; the Lab marks *restart* as "not durable" |
| 2 | DB connection exhaustion | `db`, connection limit lowered by a Terraform change | revert config | every DB caller is degraded, yet it points at the database, not the callers |
| 3 | Bad deployment | `payment`, new release throws errors | roll back the deploy | ignores the benign "decoy" deploys happening around the same time |
| 4 | Queue backlog | `worker`, consumer config change | revert config | the queue is a symptom; the slow consumer is the cause |
| 5 | CPU saturation | `auth`, hashing cost raised | revert config | cascading latency to frontend/gateway traced back to auth |
| 6 | Cache degradation | `cache`, memory budget shrunk | revert cache config | the database looks guilty but is explained away: the cache failed first |
| 7 | Node network degradation | `node-b` (a Kubernetes node) | drain the node | the twin's *runs on* relationships: only pods on node-b fail; watch pods move to other nodes |
| 8 | Payment provider outage | `payment-gw` (external) | fail over to secondary | no code changed; the cause is outside our system |
| 9 | Traffic surge | ingress demand at `gateway` | scale the saturated tier together | load, not a bug: no rollback is proposed |
| 10 | Disk filling up | `db`, stale replication slot | revert the change | detected *before* users are affected; the Lab marks "expand volume" as only buying time |
| — | Control run | nothing | — | no false alarms on normal traffic with benign deploys |

## Hard suite (optional, for a technical audience)

| Scenario | What to point out |
|---|---|
| Second fault during an incident | two incident banners appear on the twin. The payment incident is fixed and verified even though the cache problem is still running: the cache symptoms are attributed to the second incident, not counted against the payment fix |
| Two unrelated faults at once | the first diagnosis (say `worker`) cannot explain the auth symptoms, so they are split into their own incident and fixed separately |
| Cache degradation in noisy telemetry | same answer as the clean version despite 2.5x noise, hiccups and six decoy changes |
| Noisy control run | no false alarms under the same noise |

## Live Kubernetes (optional, ~15 minutes incl. 10 min baseline)

Setup is in [kubernetes.md](kubernetes.md). Connect the kind cluster from **Settings**, let it collect for 10 minutes, then:

1. `kubectl --context kind-cloudragx -n shop set image deployment/payment app=cragx-demo:1.1`. About a minute later
   an incident appears: root `payment`, bad deployment, linked to `deploy payment 1.0 -> 1.1`. The twin shows the real
   pods and nodes.
2. Point at the **"Recommended action, not executed"** banner: the environment is read-only, so nothing was changed.
3. `kubectl --context kind-cloudragx -n shop rollout undo deployment/payment`. About 1.5 minutes later the incident
   closes as *resolved outside CloudRAG X*, citing the rollback as the most likely fix.
4. With traces enabled, point at `psp` on the twin: an external payment processor that appears only because
   traces show `payment → psp`. Then `kubectl --context kind-cloudragx -n partners set env deployment/psp ERROR_RATE=0.6`.
   The incident names `psp` (dependency outage) with trace evidence on the `payment->psp` edge, although nothing in the
   watched namespace changed.

## Things to show besides incidents

- **Time travel** on the twin: drag the slider back to before the fault and compare configs/versions.
- **Signals**: logs with new error templates, traces with the failing span, change events.
- **Research**: run a small experiment (baselines A–E) and show why the dependency graph and the Lab matter.
- **Settings → Audit log**: every approval and execution is recorded.

## Honest framing

All data is simulated and labelled so. The diagnosis and recovery logic is the same code that would run on real
telemetry, but the real-cloud connectors are not built yet (see README → Limitations).
