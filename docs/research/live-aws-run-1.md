# Live AWS run 1 (2026-11-29): first real detection, approval and rollback

**Setup.** Live kit stack `crx-live-app` in a sandbox account, `us-east-1` (HTTP API → `crx-live-api` Lambda →
`crx-live-orders` DynamoDB; `crx-live-events` SQS → `crx-live-worker` Lambda). Steady traffic of 2 requests/s from
`kit.py traffic`. CloudRAG X watched through the read-only IAM user (CloudWatch every 60 s). Approved fixes were
enabled with a separate actions user scoped to `crx-live-*`. A single run, not the scored protocol: these are
observations, not rates.

## Fault: `bad-deploy` (Lambda release failing ~40 % of requests)

| Time (UTC) | Event |
|---|---|
| 11:51:27 | fault injected at `crx-live-api` (ground truth `d8294bf56fea`) |
| 11:51 | anomaly onset (refined) |
| 11:54:20 | incident detected: error rate on `crx-live-http` / `crx-live-api` (~3 min, mostly CloudWatch delay) |
| shortly after | diagnosed: **bad_deployment at `crx-live-api`** (correct root and class), recommendation `rollback_deployment` (correct fix), L2, approval requested |
| 12:15:19 | approved by a human from the Ask page (time to approve was the operator's, not the system's) |
| 12:15:20 | AWS actuator: published the bad state as version 2, restored the code of version 1. Afterwards `$LATEST` CodeSha256 equals version 1's exactly |
| 12:16 | API error rate 0.00 at the next CloudWatch minute (was 0.33–0.48 from 11:55 to 12:14) |
| 12:25:20 | verification passed (error rate and p95 of `crx-live-api` and `crx-live-http` within limits); incident RESOLVED |

Time from injection to a correct diagnosis with a fix to approve: about 3–4 minutes. Time from approval to recovered
metrics: about 1 minute. Verification then waits 10 minutes by design because CloudWatch data is late.

## What went wrong first (and was fixed)

The same fault injected earlier, at 11:34:58, was **not** turned into an approval:

1. **False alarm at traffic start.** Traffic started at 11:27 into an idle stack, so `crx-live-orders` request rate
   jumped from ~0 with no baseline. CloudRAG X opened an incident (root `crx-live-orders`, latency regression); the
   Lab found no beneficial action and it was ESCALATED. This is a real false alarm caused by an empty baseline.
2. **The real fault was absorbed by it.** In observed environments an escalated incident stays live and absorbs new
   symptoms its root can explain. A database latency regression "explains" errors upstream, so the bad deploy's
   errors on `crx-live-api` joined the false alarm and no new diagnosis ran.

Fix (engine): when an escalated, unresolved incident gains a symptom on a service it did not cover, its hypotheses
are marked superseded and it is investigated again. The second injection, after the first was restored, produced
the correct incident above. The verification baseline for that incident included the first injection's window
(baseline error rate 0.15 instead of 0), so its limit was looser than it should have been; the observed value after
the fix was 0.00, which passes any limit.

**Lessons for the scored run:** start traffic at least 30 minutes before the control window so baselines exist, and
keep the control window fault-free to count false alarms properly.

## All four faults (final attempts)

| Fault | Injected | Diagnosis (root, class) | Ground truth | Fix proposed | Applied on AWS | Outcome |
|---|---|---|---|---|---|---|
| bad-deploy | 11:51 | crx-live-api, bad_deployment | same | rollback_deployment ✓ | 12:15, code = version 1 | errors 0.4 → 0 in 1 min; verified 12:25 |
| slow-config | 13:39 | crx-live-api, latency_regression | crx-live-api, latency_regression | rollback_config ✓ (see below) | 18:10, `SLOW_MS` removed | p95 2.7 s → 83 ms; verified 18:21 |
| ddb-throttle | 18:21 | crx-live-orders, error_spike | crx-live-orders, connection_exhaustion | rollback_config ✓ | 18:28, WCU 1 → 10 | verified 18:38 |
| consumer-stop | 18:39 | crx-live-events, queue_backlog | crx-live-worker, queue_backlog | rollback_config on crx-live-worker ✓ | 18:49, mapping re-enabled | queue 1 021 → 0; run stopped before the 10-min verification finished |

Root correct 3 of 4 (consumer-stop named the queue; the fix still targeted the consumer, because a backlog is fixed at
the queue's worker). Fault class correct 3 of 4. Correct fix proposed for all 4 on the final attempt. Detection took
about 3–8 minutes after injection, most of it CloudWatch delay. After 18:49 every resource was back to its baseline:
API code = version 1, no `SLOW_MS`, table 5/10 RCU/WCU, consumer enabled, queue empty.

## More problems the live run exposed (fixed in `bc791da`)

- **Demand signals at internal services.** After the bad deploy was fixed, more requests succeeded and DynamoDB
  writes rose ~40 %; the rate rise was treated as a traffic surge and the table was named the root of the next
  fault. In observed environments demand surges now count only at entry points.
- **Stale incident onset.** A re-investigated incident kept its old onset, so a new config change looked like it came
  after the fault and the Lab preferred scaling. The onset is now reset to the live symptoms.
- **Unsupported fixes sent for approval** (scaling a Lambda). Options the actuator cannot run are now dropped.
- **Unsafe second rollback.** A second Lambda rollback would have picked CloudRAG X's own snapshot, i.e. the bad
  release. Snapshots are now excluded from rollback targets.
- **Duplicate incidents after a traffic gap** (the API process stopped 17:08–17:49, so traffic stopped too): the
  persisting fault came back as a new episode and a new incident, and the traffic restart caused one more false alarm
  on `crx-live-orders`. Not fixed; the scored protocol must keep traffic running without gaps.

## Operator notes

Approvals for bad-deploy came from the user on the Ask page. For the later faults the user asked Claude to approve
on their behalf; those approvals carry that reason in the audit log. One approval (slow-config, incident `93a3de0f`)
was rejected by mistake by a script error, and the same fix was then approved from the earlier incident.
Verification baselines were contaminated by earlier faults in three cases (error-rate or p95 baselines taken during
a previous fault), which makes those limits loose; the observed values after each fix were at normal levels.

## Still to run

The scored protocol (`kit.py protocol`, `score_live.py`) with traffic started 30 minutes before the control window.
