# Early warning: prior-fault detection

The regular detectors fire once a fault already hurts: robust z-score above 5 for 3 points, or a static threshold.
Many faults announce themselves earlier as a small, sustained drift: a leak, a disk or queue filling up, a creeping
error rate after a deploy. Early warning looks for that drift on every series that has **not** alarmed yet, and has
two outcomes:

* A **watch-level warning**: a toast ("Early warning: drift detected") and an entry in the Overview card.
* A **preventive incident**, when the drift will hit a hard limit within 15 minutes. It goes through the normal
  pipeline (root cause, Recovery Lab, policy, approval), so the fix can land before the failure. Its title starts
  with "Early warning:", and the toast reads "Fault predicted: acting before it happens".

Code: `backend/cloudragx/analyzers/early_warning.py`, wired in `incidents/engine.py` (`_early_warnings`).

## Signals

Each watched series (memory, disk, queue depth, DB connections, error rate, p95, saturation, CPU, cache hit rate) is
standardised against its own baseline: the last hour minus the last 5 minutes, using the median and
`max(1.4826·MAD, floor, 2 % of median)`, exactly as the robust z detector does. "Up" is bad, except for cache hit
rate, which is flipped.

| Signal | Method | Fires when | Weight p |
|---|---|---|---|
| Shift | **EWMA control chart** (λ = 0.2, L = 3) | EWMA > 3·√(λ/(2−λ)) ≈ 1 σ | 0.20 |
| Shift | **One-sided CUSUM** (k = 0.5, h = 5), which also dates the start of the drift | S > 5 | 0.25 |
| Trend | **Mann-Kendall** test over the last 30 points; **Theil-Sen** slope fitted from where CUSUM dates the drift | z > 2.33 (one-sided p < 0.01) | 0.25, or **0.5 to 0.95** if the limit is reached within 15 min (closer = higher) |
| Change precursor | A deploy or config change on the same node, 5 min before to 1 min after the drift starts | — | 0.20 |
| Log precursor | Rate of WARN/ERROR logs in the last 5 min vs the 30 min before | ≥ 3× | 0.20 |

Three mechanisms keep false warnings down:

1. **Blip filter.** A 5-point running median runs before EWMA and CUSUM. A rolling deploy or a GC pause (1–2
   samples) would otherwise charge the CUSUM for many minutes.
2. **Traffic adjustment.** CPU, saturation, p95 and DB connections follow traffic. For these the detector fits
   `metric = a + b·rps` on the baseline and watches the *residual*. A daily traffic swing is then not a drift.
   Load-driven metrics get no time-to-limit, so they are never preventive.
3. **Corroboration.** EWMA and CUSUM measure the same shift, so they count as one evidence family. The families are
   fused with a noisy-OR, `risk = 1 − Π(1 − p_family)`. A warning needs **at least two families** and
   **risk ≥ 0.5**. The engine also requires it on **two consecutive scans**.

A warning is **preventive** when its trend reaches the limit within 15 minutes and its risk is ≥ 0.75. The limits
are memory, CPU and disk at 95 %, queue depth 5000, error rate 5 %, p95 1000 ms, saturation 1.0, and DB connections
at the configured `max_connections`.

A series that has already alarmed belongs to the regular detectors, so early warning skips it. Watch-level
warnings on nodes that are already in an open incident are suppressed (they are symptoms, not precursors). When a
predicted fault later turns into a real alarm, the anomaly keeps `predicted_before_alarm: true`.

## Where it is on

* Live and demo environments: on by default (`CLOUDRAGX_EARLY_WARNING=true`). Set it to `false` to turn it off.
* Benchmark configurations A to E: **off** (`PipelineConfig.use_early_warning = False`), so the published RCA and
  MTTD numbers stay comparable with earlier versions.

## Evaluation

`uv run python -m cloudragx.research.early_warning_eval --out ../docs/research/data` replays scenarios through the
simulator and the telemetry store only, scanning every 3 ticks as the engine does. For each fault run it compares
the first confirmed early warning on the true root with the first regular alarm on that root. For each control run
it counts confirmed warnings. Thresholds were set on dev seeds 101 to 103, and the results below are on the
**held-out seeds 401 to 410**. All data is **synthetic** (simulator).

### Fault runs (10 seeds each; times in simulated seconds, 1 tick = 10 s)

| Scenario | Warned before alarm | Median lead | Max lead | Preventive warning before alarm |
|---|---|---|---|---|
| Slow memory leak (`hard-slow-leak`) | **9/10** | **120 s** | 180 s | 0/10 (the limit is about 70 min away) |
| Disk filling (`disk-exhaustion`) | **10/10** | **75 s** | 90 s | **8/10** (time to full under 15 min) |
| Multi-cloud slow leak (GCP) | 9/10 | 120 s | 180 s | 0/10 |
| Multi-cloud disk filling (Azure) | 10/10 | 75 s | 90 s | 8/10 |
| Fast memory leak | 0/10 | −330 s | −300 s | 0/10 |
| Queue backlog | 0/10 | −45 s | −30 s | 0/10 |
| Multi-cloud DB connection exhaustion | 0/10 | −360 s | −240 s | 0/10 |

Lead = alarm time − warning time. A negative lead means the regular alarm fired first. The multi-cloud variants
produce the same telemetry as their single-cluster versions (placement does not change the dynamics), so their
numbers match.

### Healthy runs (no fault, 10 seeds each, 50 simulated minutes per run)

| Scenario | Watch-level warnings per run | Runs with a preventive warning |
|---|---|---|
| Control | 1.1 | **0/10** |
| Noisy control (2.5× noise, hiccups, 6 decoy changes) | 1.6 | **0/10** |
| Multi-cloud control | 1.1 | **0/10** |

**Reading.**

- On *gradual* faults, early warning flags the root about 1 to 3 minutes before the regular alarm in 38 of 40 runs.
- On the disk fault it also gives a time-to-full that is under 15 minutes, which opens a preventive incident before
  any alarm in 8 of 10 runs.
- On *sudden* faults the regular detector is already faster, so early warning adds nothing. It is not designed for
  those.
- Healthy systems produce about one watch-level warning per 50 minutes and never a preventive incident.

The one slow-leak miss (seed 401) warned only at 2400 s.

Data: [research/data/early-warning-runs.csv](research/data/early-warning-runs.csv),
[research/data/early-warning-summary.csv](research/data/early-warning-summary.csv).

## Limits

* Risk scores are **uncalibrated**: the weights are hand-set, not learned. Calibration would need labelled
  real-world drifts.
* The lead time is bounded by the regular detector, which is already fast. The gain is largest for slow, gradual
  faults. Step faults (a bad deploy, a config change that breaks something at once) are caught by the regular alarm
  first, and early warning adds nothing there.
* On real cloud telemetry with one point per minute, 40 baseline points need 40 minutes of history, and a 5-minute
  recent window has only 5 points. Early warning therefore needs a warmed-up environment, and its trend test
  becomes significant later than in the 10-second simulator.
