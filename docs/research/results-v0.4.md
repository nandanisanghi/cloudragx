# Results v0.4 — core + hard suite, fresh held-out seeds 401–410

> **SYNTHETIC RESULTS.** Produced by the CloudRAG X simulator, not a production system. They measure behaviour on these scenarios only and are not evidence of real-world performance.

- git: working tree on top of `395226b` (committed right after as v0.4), generated: 2026-11-17T09:25:12
- scenarios: memory-leak, db-connection-exhaustion, bad-deployment, queue-backlog, cpu-saturation, cache-degradation, node-network-degradation, dependency-outage, traffic-surge, disk-exhaustion, control, hard-slow-leak, hard-flapping-deploy, hard-low-error-canary, hard-noisy-cache, hard-double-concurrent, hard-double-staggered, hard-noisy-control
- seeds: [401, 402, 403, 404, 405, 406, 407, 408, 409, 410]

| config | detection_f1 | false_positives_per_control_run | mean_detection_delay_s | rca_top1 | rca_top3 | fault_class_macro_f1 | evidence_precision | recovery_success_rate | mean_mttr_s | unnecessary_action_rate | rollback_rate |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A_threshold | 0.9969 | 0.0 | 238.4906 | 0.5813 | 0.6687 | 0.6251 | 1.0 | 0.2687 | 524.186 | 0.653 | 0.0875 |
| B_statistical | 1.0 | 0.0 | 90.375 | 0.4813 | 0.6937 | 0.4774 | 1.0 | 0.0813 | 453.0769 | 0.8187 | 0.1938 |
| C_no_dependency | 1.0 | 0.0 | 89.4375 | 0.725 | 0.8688 | 0.7996 | 1.0 | 0.3063 | 452.0408 | 0.534 | 0.3625 |
| D_dependency | 1.0 | 0.0 | 89.4375 | 1.0 | 1.0 | 1.0 | 1.0 | 0.4313 | 446.9565 | 0.4292 | 0.2562 |
| E_full | 1.0 | 0.0 | 89.4375 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 478.8125 | 0.0 | 0.025 |
| E_full-no_graph | 1.0 | 0.0 | 89.4375 | 0.725 | 0.8688 | 0.7996 | 1.0 | 0.725 | 470.0862 | 0.1442 | 0.2437 |
| E_full-no_temporal | 1.0 | 0.0 | 89.4375 | 0.9375 | 1.0 | 0.9179 | 1.0 | 0.9375 | 482.4667 | 0.0625 | 0.025 |
| E_full-no_changes | 1.0 | 0.0 | 89.4375 | 0.9313 | 1.0 | 0.8983 | 0.9286 | 0.9313 | 481.8121 | 0.0197 | 0.0375 |
| E_full-no_forecast | 1.0 | 0.0 | 89.4375 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 478.8125 | 0.0 | 0.025 |
| E_full-no_lab | 1.0 | 0.0 | 89.4375 | 1.0 | 1.0 | 1.0 | 1.0 | 0.4313 | 446.9565 | 0.4292 | 0.2562 |
| E_full-no_retrieval | 1.0 | 0.0 | 89.4375 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 478.8125 | 0.0 | 0.025 |
| E_full-no_rerank | 1.0 | 0.0 | 89.4375 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 478.8125 | 0.0 | 0.025 |

Metric definitions: see docs/research/methodology.md.

## Split by suite (fault cases)

| config | core top-1 | core recovery | hard top-1 | hard recovery | false alarms (20 control runs) |
|---|---|---|---|---|---|
| A_threshold | 0.64 | 0.43 | 0.48 | 0.00 | 0 |
| B_statistical | 0.47 | 0.13 | 0.50 | 0.00 | 0 |
| C_no_dependency | 0.80 | 0.30 | 0.60 | 0.32 | 0 |
| D_dependency | 1.00 | 0.49 | 1.00 | 0.33 | 0 |
| **E_full** | **1.00** | **1.00** | **1.00** | **1.00** | **0** |
| E_full-no_graph | 0.80 | 0.80 | 0.60 | 0.60 | 0 |
| E_full-no_temporal | 0.90 | 0.90 | 1.00 | 1.00 | 0 |
| E_full-no_changes | 0.90 | 0.90 | 0.98 | 0.98 | 0 |
| E_full-no_lab | 1.00 | 0.49 | 1.00 | 0.33 | 0 |

Hard suite recovery per scenario (D_dependency / E_full / E_full-no_graph): slow leak 0 / 10 / 10, flapping deploy
10 / 10 / 9, low-error release 10 / 10 / 10, noisy cache 0 / 10 / 7, two faults at once 0 / 10 / 0, second fault
during an incident 0 / 10 / 0 (out of 10 each).

## What changed since v0.3 (developed on retired seeds 301–310 and dev seeds)

v0.3 had four E_full misses on seeds 301–310. They were debugged, so those seeds are retired and these results use
new seeds 401–410, run once with no further changes.

1. **Over-broad fix in two-fault cases (3 misses).** The Lab's "scale the saturated tier" option collected every
   saturated service, including one saturated by the *other* fault. Tier candidates are now limited to services the
   incident's root can explain.
2. **Flapping errors not detected (1 miss).** Bursts of 2–3 samples never gave the 3 consecutive exceedances the
   z-score detector required. Added an intermittent rule: 6 of the last 12 samples beyond the threshold, with at least
   3 samples clearly back at baseline between bursts. The second condition was added after the first version
   raised a false alarm on a slow diurnal drift in DB connections.
3. Before the held-out run, all 18 scenarios passed on every used seed (101–105, 201–210, 301–310: 450 cases).

## Remaining weaknesses

- **Lab under-estimates queue drain time.** In 4 of 10 "two faults at once" runs, the first worker scale-up (to 6
  replicas) did not clear the backlog within the verification window. It was rolled back automatically and a
  larger scale-up (9) then passed. The case is still counted correct (valid action, verified), but rollback rate is
  2.5 % because of it.
- **Detection of flapping faults is slower** (60–270 s, mean 156 s) than of steady faults (~90 s).
- **Forecasting and retrieval still have no measurable effect** on this benchmark (0 early warnings).
- **The benchmark is now saturated for E_full.** The next step for evaluation is scenarios written by someone else,
  or replayed real incident data, rather than more tuning against this family.
- Same caveats as before: one author wrote simulator, scenarios and detectors; these results are synthetic.

Full per-case rows: `experiments/reports/heldout-v0.4-all/results.csv`
(`uv run cloudragx experiment --suite all --split test`).
