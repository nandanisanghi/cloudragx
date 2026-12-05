# Results v0.2 — ten fault scenarios, fresh held-out seeds

> **SYNTHETIC RESULTS.** Produced by the CloudRAG X simulator, not a production system. They measure behaviour on these scenarios only and are not evidence of real-world performance.

- git: working tree on top of `4bcd3ee` (committed right after as v0.2), generated: 2026-11-16T22:56:15
- scenarios: memory-leak, db-connection-exhaustion, bad-deployment, queue-backlog, cpu-saturation, cache-degradation, node-network-degradation, dependency-outage, traffic-surge, disk-exhaustion, control
- seeds: [301, 302, 303, 304, 305, 306, 307, 308, 309, 310]

| config | detection_f1 | false_positives_per_control_run | mean_detection_delay_s | rca_top1 | rca_top3 | fault_class_macro_f1 | evidence_precision | recovery_success_rate | mean_mttr_s | unnecessary_action_rate | rollback_rate |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A_threshold | 1.0 | 0.0 | 166.8 | 0.67 | 0.8 | 0.664 | 1.0 | 0.46 | 550.6522 | 0.54 | 0.03 |
| B_statistical | 1.0 | 0.0 | 76.8 | 0.46 | 0.7 | 0.4664 | 1.0 | 0.13 | 566.1538 | 0.77 | 0.2 |
| C_no_dependency | 1.0 | 0.0 | 76.8 | 0.76 | 0.89 | 0.7311 | 1.0 | 0.29 | 480.6897 | 0.61 | 0.38 |
| D_dependency | 1.0 | 0.0 | 76.8 | 1.0 | 1.0 | 1.0 | 1.0 | 0.5 | 463.6 | 0.4 | 0.2 |
| E_full | 1.0 | 0.0 | 76.8 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 458.8 | 0.0 | 0.0 |
| E_full-no_graph | 1.0 | 0.0 | 76.8 | 0.76 | 0.89 | 0.7311 | 1.0 | 0.76 | 465.5263 | 0.2245 | 0.22 |
| E_full-no_temporal | 1.0 | 0.0 | 76.8 | 0.92 | 1.0 | 0.9244 | 1.0 | 0.92 | 459.0217 | 0.08 | 0.08 |
| E_full-no_changes | 1.0 | 0.0 | 76.8 | 0.9 | 1.0 | 0.9 | 0.9 | 0.9 | 462.3333 | 0.0426 | 0.04 |
| E_full-no_forecast | 1.0 | 0.0 | 76.8 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 458.8 | 0.0 | 0.0 |
| E_full-no_lab | 1.0 | 0.0 | 76.8 | 1.0 | 1.0 | 1.0 | 1.0 | 0.5 | 463.6 | 0.4 | 0.2 |
| E_full-no_retrieval | 1.0 | 0.0 | 76.8 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 458.8 | 0.0 | 0.0 |
| E_full-no_rerank | 1.0 | 0.0 | 76.8 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 458.8 | 0.0 | 0.0 |

Metric definitions: see docs/research/methodology.md.

## How these numbers were produced (v0.2)

1. The first v0.2 held-out run (seeds 201–210, report in `experiments/reports/heldout-v0.2/`) gave E_full **96/100**
   fault cases correct. All four misses were the node-network and payment-provider scenarios on seeds 207 and 209.
2. Cause: on those seeds a benign "decoy" deploy landed on `order` or `payment` 40–60 s before the fault.
   - Seed 207: a few noisy latency samples just before the step dragged the detected onset ~50 s early, so the decoy
     service appeared to fail *first* and its deploy looked guilty.
   - Seed 209: the decoy deploy caused a real 20-second blip that recovered; detection merged the blip and the later
     fault into one anomaly with the blip's start time.
3. Fixes (general, not seed-specific):
   - onset refinement now trusts the change-point estimate instead of the earliest noisy exceedance, and applies a
     5-point running median first so 1–2 sample blips cannot pull it earlier;
   - an anomaly that clears and comes back is a new episode with its own onset.
4. Because 207 and 209 were debugged, seeds 201–210 are retired to development. These results are on **new seeds
   301–310**, run once after the fixes, with no further changes.

## Reading these results

- **E_full: 100/100 fault cases** detected, correct root and fault class, correct action, recovery verified, no
  rollbacks or unnecessary actions; 0 false alarms in 10 control runs.
- **The dependency graph matters most for diagnosis**: top-1 0.76 without it (C, `no_graph`) vs 1.00 with it (D).
- **Temporal and change signals now matter** (they did not in v0.1): removing temporal ordering drops top-1 to 0.92,
  removing change correlation to 0.90. The new scenarios (node, provider, surge) need them.
- **The Lab drives recovery**: same diagnosis, 1.00 recovery with Lab-ranked options vs 0.50 with the fixed playbook
  (D, `no_lab`), which restarts or scales where a rollback, drain or failover is needed.
- **Still no effect**: forecasting (no early warnings; detection fires within ~77 s) and retrieval/rerank (the
  deterministic investigator does not use runbooks to decide). Detection is saturated on this benchmark.
- Same caveats as before: one author wrote both simulator and detectors; these are synthetic results on ten known
  fault types, not evidence of production performance.

Full per-case rows: `experiments/reports/heldout-v0.3-fresh/results.csv`.
