# Research methodology

## Question

Can a reliability platform improve failure detection, root-cause diagnosis and recovery decisions by combining a
software-defined digital twin, temporal evidence correlation, dependency-aware reasoning and risk-constrained
recovery planning, compared with simpler monitoring approaches?

## Setup

- **Environment**: the built-in simulator (`backend/cloudragx/simulator`). One tick = 10 simulated seconds.
  Each case runs 300 ticks (50 simulated minutes); the fault is injected at tick 90.
- **Scenarios** (10 faults + control): memory leak, DB connection exhaustion, bad deployment, queue backlog, CPU
  saturation, cache degradation, Kubernetes node network degradation, external dependency outage, traffic surge,
  database disk exhaustion, and a no-fault control run. Faults 6–10 were added in v0.2. Each run also contains 3–4 benign deploys/config changes on random services ("decoys"),
  sometimes within a minute of the real fault, so change correlation cannot be trivially right.
- **Hard suite** (v0.3, `--suite hard`): seven stressors built on the same simulator. They are slow memory leak
  (gradual onset, 420 ticks), flapping errors after a deploy, low-severity release (~6 % errors), cache degradation
  under 2.5x noise with benign 1–2 tick latency hiccups and six decoy changes, two unrelated faults at the same
  minute (auth CPU + worker consumers), a second fault 2.5 minutes into an incident (payment deploy, then cache),
  and a noisy control run. Single-fault hard cases are scored like core cases. In **two-fault cases**, a fault is
  *diagnosed* when some incident names its root as top-1, and *recovered* when that incident was verified resolved
  after a valid action for that fault. The case counts as correct only if every fault is diagnosed / recovered.
  `roots_found_fraction_multi` gives partial credit, and fault-class macro-F1 excludes two-fault cases.
- **Ground truth** (root service, fault class, onset, expected affected set, valid remediations) is written to a
  separate table that analyzers never read; only the harness joins it after the run.
- **Seeds**: 101–105 were used during development and debugging. Each held-out set is retired as soon as any of its
  cases is debugged: 201–210 (two v0.2 misses on 207/209) and 301–310 (four v0.3 hard-suite misses). **Current
  results are reported on 401–410**, which were not inspected while building the system.
- Every case runs the complete closed loop with auto-remediation enabled (policy L3 in a simulated environment), so
  recovery metrics measure the effect of real simulated actions on simulated telemetry.

## Configurations

| Config | Detection | Root cause | Recovery |
|---|---|---|---|
| A_threshold | static thresholds | most severe anomaly | playbook action, no Lab |
| B_statistical | robust z-score | most severe anomaly | playbook, no Lab |
| C_no_dependency | thresholds + z-score | temporal + change + severity (no graph) | playbook, no Lab |
| D_dependency | thresholds + z-score | + dependency graph | playbook, no Lab |
| E_full | thresholds + z-score | all signals | Lab-ranked options, verification, rollback |

Ablations switch one stage of E_full off: `no_graph`, `no_temporal`, `no_changes`, `no_forecast`, `no_lab`,
`no_retrieval`, `no_rerank`. The deterministic investigator is used throughout (no LLM), so runs are reproducible
and free.

## Metrics

| Group | Metric | Definition |
|---|---|---|
| Detection | precision / recall / F1 | incident-level: a fault case is a true positive if an incident opens at or after onset − 60 s; every incident in a control run, or before onset, is a false positive |
| | detection delay | incident `detected_at` − true onset |
| | FP per control run | incidents opened during no-fault runs |
| Diagnosis | top-1 / top-3 | true root service is the top / in the top three hypotheses |
| | fault-class macro-F1 | per-class F1 of the predicted fault class, averaged |
| | evidence precision | share of the top hypothesis's evidence items that refer to services in the ground-truth affected set |
| | evidence coverage | share of the ground-truth affected set that the incident lists as affected |
| | diagnosis latency | detection → DIAGNOSED |
| Recovery | recovery success | incident RESOLVED by verification **and** at least one executed action is in the scenario's valid set |
| | MTTR | true onset → verified resolution (successful cases) |
| | unnecessary action rate | executed actions not in the valid set / executed actions |
| | rollback rate | cases where a remediation was reverted after failed verification |
| | SLO recovery | first valid action → gateway back within SLO for 3 consecutive points |
| Prediction | early-warning cases | cases where a forecast with risk ≥ 0.5 on the true root preceded incident detection |

MTTR includes a fixed 60 s settle period before investigation and a 300 s verification window, so ~430 s is
the floor for a perfect run with the current engine settings.

## Threats to validity

1. **Same author for simulator and detectors.** The fault signatures were designed alongside the analyzers. High
   scores show internal consistency, not real-world accuracy. A stronger test needs scenarios written by someone else,
   or replayed real incident data.
2. **Simulator vs Lab.** The Lab deliberately does not reuse simulator code (it fits a generic queueing model from
   telemetry), but both share broad assumptions (utilisation-driven latency).
3. **Ten fault types.** Results do not generalise to faults outside this set (partial region loss, data corruption,
   slow memory fragmentation, three or more simultaneous faults, …). The five v0.2 scenarios were tuned on dev seeds
   101–105 in the same way as the first five. The hard suite was measured on dev seeds *before* any change; only the
   two-fault cases failed, and the incident-splitting fix was developed on dev seeds 101–105.
4. **Development seeds.** Tuning happened on seeds 101–105, 201–210 and 301–310; reporting on 401–410 reduces but
   does not remove overfitting to the scenario family.
5. **No calibration study yet.** Forecast risk scores are not probabilities.

All numbers produced by this harness are **synthetic** and are labelled as such in every report.

## External validation (v0.9)

Threat 1 is now partly addressed: the root-cause ranking is also scored on **RCAEval** (real fault injections on
Online Boutique, 155 cases, faults written by other people), against RCAEval's own BARO, CIRCA, N-Sigma and
ε-Diagnosis implementations on the same cases. Only root-cause ranking is covered there. Setup, dev/test split, the
tie-aware metric and results: [results-v0.9-rcaeval.md](results-v0.9-rcaeval.md).
