# Experiment: heldout-baselines-ablations

> **SYNTHETIC RESULTS.** Produced by the CloudRAG X simulator, not a production system. They measure behaviour on these scenarios only and are not evidence of real-world performance.

- git: `uncommitted`  generated: 2026-11-16T21:54:45
- scenarios: memory-leak, db-connection-exhaustion, bad-deployment, queue-backlog, cpu-saturation, control
- seeds: [201, 202, 203, 204, 205, 206, 207, 208, 209, 210]

| config | detection_f1 | false_positives_per_control_run | mean_detection_delay_s | rca_top1 | rca_top3 | fault_class_macro_f1 | evidence_precision | recovery_success_rate | mean_mttr_s | unnecessary_action_rate | rollback_rate |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A_threshold | 1.0 | 0.0 | 126.6 | 0.6 | 0.8 | 0.6 | 1.0 | 0.4 | 766.0 | 0.6 | 0.0 |
| B_statistical | 1.0 | 0.0 | 66.6 | 0.6 | 0.8 | 0.6 | 1.0 | 0.2 | 730.0 | 0.6 | 0.2 |
| C_no_dependency | 1.0 | 0.0 | 66.6 | 0.92 | 1.0 | 0.9222 | 1.0 | 0.52 | 522.3077 | 0.28 | 0.28 |
| D_dependency | 1.0 | 0.0 | 66.6 | 1.0 | 1.0 | 1.0 | 1.0 | 0.6 | 530.0 | 0.2 | 0.2 |
| E_full | 1.0 | 0.0 | 66.6 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 466.8 | 0.0 | 0.02 |
| E_full-no_graph | 1.0 | 0.0 | 66.6 | 0.92 | 1.0 | 0.9222 | 1.0 | 0.92 | 456.9565 | 0.08 | 0.1 |
| E_full-no_temporal | 1.0 | 0.0 | 66.6 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 466.8 | 0.0 | 0.02 |
| E_full-no_changes | 1.0 | 0.0 | 66.6 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 466.8 | 0.0 | 0.02 |
| E_full-no_forecast | 1.0 | 0.0 | 66.6 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 466.8 | 0.0 | 0.02 |
| E_full-no_lab | 1.0 | 0.0 | 66.6 | 1.0 | 1.0 | 1.0 | 1.0 | 0.6 | 530.0 | 0.2 | 0.2 |
| E_full-no_retrieval | 1.0 | 0.0 | 66.6 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 466.8 | 0.0 | 0.02 |
| E_full-no_rerank | 1.0 | 0.0 | 66.6 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 466.8 | 0.0 | 0.02 |

Metric definitions: see docs/research/methodology.md.

## Reading these results (v0.1)

- **Detection is saturated.** All configs find all 50 faults with zero false positives in 10 control runs, so
  this benchmark cannot separate detectors. Harder scenarios (gradual onsets, overlapping faults, noisier traffic) are
  needed before detection can be compared.
- **The dependency graph matters for diagnosis.** Without it, top-1 drops from 1.00 to 0.92 (C vs D, and the
  `no_graph` ablation).
- **Temporal and change signals are redundant here.** Removing either one does not change any metric. With
  graph + severity already correct on these five scenarios, the benchmark cannot show what they add.
- **The Lab drives recovery.** Same diagnosis, different recovery: 1.00 with Lab-ranked options vs 0.60 with the
  fixed playbook (D, `no_lab`). The playbook restarts instead of rolling back for leaks and scales instead of reverting.
- **Forecasting adds nothing yet.** No early warnings, and the `no_forecast` ablation is identical. Detection
  fires within ~1 minute of onset, before trends become predictable.
- **Retrieval/rerank have no effect** because the deterministic investigator does not use runbooks to make decisions.

Full per-case rows: `experiments/reports/heldout-v0.1/results.csv` (regenerate with
`uv run cloudragx experiment --name heldout --split test`).
