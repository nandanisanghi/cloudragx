# Results v0.3 — core + hard suite, held-out seeds 301–310

> **SYNTHETIC RESULTS.** Produced by the CloudRAG X simulator, not a production system. They measure behaviour on these scenarios only and are not evidence of real-world performance.

- git: working tree on top of `74f9bb3` (committed right after as v0.3), generated: 2026-11-17T08:57:42
- scenarios: memory-leak, db-connection-exhaustion, bad-deployment, queue-backlog, cpu-saturation, cache-degradation, node-network-degradation, dependency-outage, traffic-surge, disk-exhaustion, control, hard-slow-leak, hard-flapping-deploy, hard-low-error-canary, hard-noisy-cache, hard-double-concurrent, hard-double-staggered, hard-noisy-control
- seeds: [301, 302, 303, 304, 305, 306, 307, 308, 309, 310]

| config | detection_f1 | false_positives_per_control_run | mean_detection_delay_s | rca_top1 | rca_top3 | fault_class_macro_f1 | evidence_precision | recovery_success_rate | mean_mttr_s | unnecessary_action_rate | rollback_rate |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A_threshold | 0.9969 | 0.0 | 236.7925 | 0.6 | 0.6813 | 0.6453 | 1.0 | 0.2875 | 550.6522 | 0.6477 | 0.0813 |
| B_statistical | 0.9711 | 0.0 | 85.2318 | 0.4125 | 0.625 | 0.4664 | 1.0 | 0.0813 | 566.1538 | 0.8146 | 0.1875 |
| C_no_dependency | 0.9969 | 0.0 | 111.3208 | 0.6937 | 0.8688 | 0.7635 | 1.0 | 0.3 | 538.125 | 0.5398 | 0.3875 |
| D_dependency | 0.9969 | 0.0 | 111.3208 | 0.9938 | 0.9938 | 1.0 | 1.0 | 0.4313 | 519.5652 | 0.4298 | 0.25 |
| E_full | 0.9969 | 0.0 | 111.3208 | 0.9938 | 0.9938 | 1.0 | 1.0 | 0.975 | 504.1026 | 0.0094 | 0.0063 |
| E_full-no_graph | 0.9969 | 0.0 | 111.3208 | 0.6937 | 0.8688 | 0.7635 | 1.0 | 0.6937 | 506.4865 | 0.2162 | 0.2875 |
| E_full-no_temporal | 0.9969 | 0.0 | 111.3208 | 0.9437 | 0.9938 | 0.9395 | 1.0 | 0.925 | 506.6892 | 0.0597 | 0.0063 |
| E_full-no_changes | 0.9969 | 0.0 | 111.3208 | 0.9313 | 0.9938 | 0.9 | 0.9281 | 0.9125 | 509.3836 | 0.0359 | 0.0312 |
| E_full-no_forecast | 0.9969 | 0.0 | 111.3208 | 0.9938 | 0.9938 | 1.0 | 1.0 | 0.975 | 504.1026 | 0.0094 | 0.0063 |
| E_full-no_lab | 0.9969 | 0.0 | 111.3208 | 0.9938 | 0.9938 | 1.0 | 1.0 | 0.4313 | 519.5652 | 0.4298 | 0.25 |
| E_full-no_retrieval | 0.9969 | 0.0 | 111.3208 | 0.9938 | 0.9938 | 1.0 | 1.0 | 0.975 | 504.1026 | 0.0094 | 0.0063 |
| E_full-no_rerank | 0.9969 | 0.0 | 111.3208 | 0.9938 | 0.9938 | 1.0 | 1.0 | 0.975 | 504.1026 | 0.0094 | 0.0063 |

Metric definitions: see docs/research/methodology.md.

## Split by suite (fault cases)

| config | core top-1 | core recovery | hard top-1 | hard recovery |
|---|---|---|---|---|
| A_threshold | 0.67 | 0.46 | 0.48 | 0.00 |
| B_statistical | 0.46 | 0.13 | 0.33 | 0.00 |
| C_no_dependency | 0.77 | 0.30 | 0.57 | 0.30 |
| D_dependency | 1.00 | 0.50 | 0.98 | 0.32 |
| **E_full** | **1.00** | **1.00** | **0.98** | **0.93** |
| E_full-no_graph | 0.77 | 0.77 | 0.57 | 0.57 |
| E_full-no_lab | 1.00 | 0.50 | 0.98 | 0.32 |

Core: 100 fault cases, 10 control runs. Hard: 60 fault cases, 10 noisy control runs. No configuration raised a false
alarm in any of the 20 control runs.

Hard suite, E_full recovery per scenario: slow leak 10/10, flapping deploy 9/10, low-error release 10/10, noisy
cache 10/10, two faults at once 7/10, second fault during an incident 10/10. D_dependency (graph, fixed playbook instead of
the Lab) recovers 0/10 in both two-fault scenarios and both noisy-cache and slow-leak scenarios.

## How these numbers were produced

1. The hard suite was first run on dev seeds 101–105 **without any changes**. All single-fault hard cases and the
   noisy control passed. Both two-fault scenarios failed every time (0/10): the engine grouped both faults into one
   incident with one root, fixed one, saw the other still failing, and rolled back the correct fix.
2. Fix, developed on dev seeds only: a diagnosed incident absorbs only symptoms its root can explain (graph impact
   reach). Unexplained anomalies are split into a new incident. Verification no longer fails a fix because of a
   node that another open incident owns.
3. The core suite was re-checked on dev seeds (no regressions, still exactly one incident per core case), then all
   18 scenarios were run **once** on seeds 301–310 with no further changes.

## The four E_full misses (reported as-is, not tuned away)

- **Two faults at once, 3/10 seeds**: both roots were found and both incidents verified resolved, but the auth
  problem was fixed by `scale_tier` (scaling gateway + frontend + auth) instead of reverting the auth config or
  scaling auth alone. The Lab preferred a broader, costlier action; the benchmark counts it as wrong.
- **Flapping deploy, 1/10 seeds**: never detected. Error bursts never stayed above the detector threshold for the
  required consecutive points.

## Reading these results

- **Two-fault cases need both incident splitting and the Lab.** Splitting needs the dependency graph, so with the
  graph removed (`no_graph`) both two-fault scenarios fail. D_dependency splits too but uses the fixed playbook, whose
  actions do not pass verification here.
- **The Lab matters even more on hard cases**: recovery 0.93 with Lab vs 0.32 with the fixed playbook.
- **Detection is no longer saturated**: the slow leak is detected ~4.5 min after onset (vs 1.5 min for the fast
  leak), and the flapping deploy was missed once. Detection F1 is 0.997 rather than 1.0.
- **Still no effect**: forecasting (0 early warnings, even for the slow leak, because z-score detection on memory
  fires before the trend-to-limit forecast crosses its risk threshold) and retrieval/rerank.
- Seeds 301–310 have now been used for two reports but not for debugging. If the four misses are debugged, those
  seeds must be retired and the next report must use new seeds.
- Same caveats as before: one author wrote simulator, scenarios and detectors; these results are synthetic.

Full per-case rows: `experiments/reports/heldout-v0.3-all/results.csv`
(`uv run cloudragx experiment --suite all --seeds 301 302 303 304 305 306 307 308 309 310`).
