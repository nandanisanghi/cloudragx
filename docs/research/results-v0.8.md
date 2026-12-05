# Results v0.8: Recovery Lab sizes queue fixes correctly

Synthetic benchmark, E_full only, all 18 scenarios (core + hard), held-out seeds 401–410 (180 cases).
Seeds 401–410 were not used while making this change; debugging used DEV seeds 101–105 only.

| config | detection_f1 | false_positives_per_control_run | mean_detection_delay_s | rca_top1 | rca_top3 | fault_class_macro_f1 | evidence_precision | recovery_success_rate | mean_mttr_s | unnecessary_action_rate | rollback_rate |
|---|---|---|---|---|---|---|---|---|---|---|---|
| E_full v0.4 | 1.0 | 0.0 | 89.4 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 478.8 | 0.0 | 0.025 |
| **E_full v0.8** | 1.0 | 0.0 | 89.4 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | **472.6** | 0.0 | **0.0** |

## What was wrong

v0.4 listed "Lab under-estimates queue drain time" as its remaining weakness: in 4 of 10 "two faults at once" runs the
first worker scale-up (x2) did not clear the backlog before verification, was rolled back automatically, and a larger
scale-up then passed. Reproduced on DEV seed 101. Three causes:

1. **The consumer's fit had no backlog.** Queue depth is measured on the queue node; the fix is applied to its
   consumers. The worker's fit had no `queue_depth` and a queue slope of 0, so the model thought any scale-up cleared
   the backlog instantly.
2. **A 2-minute median lags a growing queue.** At planning time the model saw ~4,400 messages; the real depth was
   ~7,800 and growing ~57/s.
3. **Verification did not recognise a draining backlog.** While consumers work off a backlog they stay saturated and
   slow, so their saturation and p95 checks never trend down, and the "still recovering, extend once" rule never
   fired. The queue was clearly draining when the action was undone.

## Changes

- Lab: consumers of a queue get that queue's depth, baseline, growth rate and publish rate (`run_lab`).
- Lab: queue depth uses the last 30 s, not a 2-minute median (`fit_service`).
- Lab: a scale-up is scored on the backlog left when verification runs (5 min). If that backlog is above the
  verifier's limit, the sample counts as a likely failed verification (half credit). Arrival rate is the larger of
  consumption + growth and the measured publish rate.
- Lab: fixed a crash path where a rollback option on a backlog that consumers cannot keep up with computed
  `120 + None`.
- Verification: failed saturation, p95 or CPU checks on a consumer count as recovering when its queue's depth is
  falling, so verification is extended once instead of undoing a working fix.

On DEV seed 101 the Lab now picks x3 directly (x2 was predicted to leave thousands of messages at verification).
All 90 DEV cases and all 180 held-out cases: correct root, recovered, no rollbacks, no false alarms.

## Caveats

Same as before: synthetic scenarios written by the same author as the detectors and the simulator; the benchmark is
saturated for E_full. Full rows: `experiments/reports/heldout-v0.8-all/results.csv`.
