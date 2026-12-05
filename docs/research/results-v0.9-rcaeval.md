# Results v0.9: first test on real fault data (RCAEval, Online Boutique)

> **REAL-SYSTEM DATA, NOT SYNTHETIC.** Every earlier result in this folder came from CloudRAG X's own simulator, whose
> faults were written by the same author as the detectors, so those scores could not show real-world accuracy. This
> report runs the root-cause ranking on **RCAEval** (Pham et al., WWW 2025 companion; Zenodo record 14590730, CC BY
> 4.0), where faults were injected into a real Online Boutique deployment on Kubernetes by people who did not write
> CloudRAG X. It covers **root-cause ranking only**: RCAEval has no remediation, so detection timing, the Lab,
> approvals and verification are not tested here.

## Data

| dataset | cases | faults | data used | split |
|---|---|---|---|---|
| RE1-OB | 125 (5 root services x 5 faults x 5 repetitions) | cpu, mem, disk, delay, loss | metrics (1 s) | rep 1 = **dev** (25), reps 2–5 = **test** (100) |
| RE3-OB | 30 (4 root services) | f1–f5: code-level bugs (wrong/missing parameter, missing call, wrong return value, missing exception handler) | metrics (1 s); traces only to build a graph | all **test** |

Ground truth is the case folder name `<service>_<fault>/<rep>`; RCAEval gives each method the injection time.

**Validity rule.** Only the 25 dev cases were looked at while the adapter was built. All adapter settings below were
fixed before that, and nothing was changed after the first dev run. The test cases were scored once with those
settings. Two bug fixes came afterwards (below); neither is a tuning knob, and both apply to every method equally.

## How CloudRAG X is run on a case (`backend/cloudragx/research/rcaeval.py`)

The adapter replays the live engine's steps rather than calling the ranking on the whole file:

1. Metrics are mapped to CloudRAG X names (`cpu`, `mem`→`memory`, `latency`/`latency-90`→`p95_ms`, `load`→`rps`,
   `error`→`errors`/`error_rate`, `diskio`→`disk`, `socket`→`sockets`) and averaged into 10 s buckets (the engine's
   tick).
2. From the injection time, the robust z-score detector runs every 10 s on data up to that moment only. The baseline
   is the data before injection. Static thresholds and the simulator's per-metric scale floors are off, because the
   units differ from the simulator's (`min_scale={}`).
3. An anomaly counts once it is seen on two ticks; the ranking runs 60 s after the first one (the engine's settle
   period), with onsets refined by change-point search.
4. Services the ranking does not reach are appended by their largest z-score after injection, so every case has a
   full ranking. That fallback decided the top answer in 1 of 155 cases.

There are no deploy or config change events in RCAEval, so the change signal is zero throughout.

**Dependency graph.** Online Boutique's traces cover only 7 of its 11 services: `adservice`, `cartservice`, `redis`
and `shippingservice` are not traced. That matters, because `adservice` and `cartservice` are the root in 50 of the
125 RE1-OB cases. Two graphs are therefore reported separately:

- **trace**: caller→callee pairs from parent/child spans in RE3-OB, using only spans that started before each case's
  injection (9 edges);
- **declared**: the architecture published in the Online Boutique README (15 edges). This is the kind of topology a
  Kubernetes label or Terraform file would declare. All 9 trace edges are in it.

**Configurations** (all are CloudRAG X with one stage changed; "D" is the full system's RCA path, because Lab,
forecast and retrieval do not affect the ranking):

| name | ranking |
|---|---|
| CRX-B_statistical | most severe anomaly (no graph, no temporal order) |
| CRX-C_no_dependency | temporal + severity, no graph |
| CRX-D_trace_graph | temporal + severity + graph from traces |
| CRX-D_declared_graph | temporal + severity + declared graph |
| CRX-D_declared_no_temporal | severity + declared graph (ablation: temporal off) |

**External baselines** are RCAEval's own implementations from PyPI (`RCAEval` 1.12.3), run in a separate env
(`experiments/external/run_rcaeval_baselines.py`) on the same 155 cases with RCAEval's own `read_data` and
preprocessing. They are **BARO**, **CIRCA**, **N-Sigma** and **ε-Diagnosis**, plus `dummy` (random order) as the chance
level. Metric-level rankings are collapsed to services by first appearance.

## Scoring

Scores are AC@1, AC@3 and Avg@5 (mean of AC@1..AC@5), at service level, as defined by RCAEval.

**Ties.** When several services get exactly the same score, the order between them is arbitrary. A fixed tie-break
(alphabetical) would favour this dataset, because its roots (`adservice`, `cartservice`, `checkoutservice`, …) sort
early. CloudRAG X's AC@k is therefore the **expected** value: the true service is taken to sit anywhere in its tie
group with equal chance. The "top-1 tied" column shows how often the top score was shared. Baseline rankings carry no
scores at service level and are scored as given.

## Results (test split)

### RE1-OB (100 cases: infrastructure faults)

| method | AC@1 | AC@3 | Avg@5 | top-1 tied |
|---|---|---|---|---|
| CRX-D_declared_no_temporal | **0.810** | **0.960** | **0.936** | 0.04 |
| CRX-B_statistical | 0.786 | 0.939 | 0.918 | 0.24 |
| CRX-D_declared_graph | 0.710 | 0.950 | 0.899 | 0.00 |
| CRX-D_trace_graph | 0.670 | 0.940 | 0.890 | 0.00 |
| RCAEval BARO | 0.670 | 0.910 | 0.870 | – |
| RCAEval CIRCA | 0.660 | 0.900 | 0.858 | – |
| CRX-C_no_dependency | 0.492 | 0.920 | 0.839 | 0.10 |
| RCAEval N-Sigma | 0.570 | 0.870 | 0.808 | – |
| RCAEval ε-Diagnosis | 0.130 | 0.240 | 0.212 | – |
| random | 0.070 | 0.190 | 0.230 | – |

Avg@5 by fault:

| method | cpu | delay | disk | loss | mem |
|---|---|---|---|---|---|
| CRX-D_declared_no_temporal | 0.98 | 0.98 | 0.88 | 0.91 | 0.93 |
| CRX-D_declared_graph | 0.90 | 0.95 | 0.85 | 0.89 | 0.905 |
| RCAEval BARO | 0.83 | 0.92 | 0.93 | 0.68 | 0.99 |
| RCAEval CIRCA | 0.92 | 0.93 | 0.95 | 0.60 | 0.89 |

### RE3-OB (30 cases: code-level bugs)

| method | AC@1 | AC@3 | Avg@5 | top-1 tied |
|---|---|---|---|---|
| RCAEval CIRCA | **0.867** | **1.000** | **0.960** | – |
| RCAEval N-Sigma | **0.867** | 0.967 | 0.947 | – |
| CRX-D_declared_no_temporal | 0.733 | 0.972 | 0.927 | 0.13 |
| CRX-D_declared_graph | 0.633 | 0.972 | 0.907 | 0.00 |
| CRX-D_trace_graph | 0.500 | 0.942 | 0.870 | 0.00 |
| CRX-B_statistical | 0.378 | 1.000 | 0.867 | 0.47 |
| CRX-C_no_dependency | 0.400 | 1.000 | 0.853 | 0.00 |
| RCAEval ε-Diagnosis | 0.500 | 0.833 | 0.727 | – |
| RCAEval BARO | 0.000 | 0.900 | 0.713 | – |
| random | 0.067 | 0.333 | 0.300 | – |

### Which differences are real (paired bootstrap, 10,000 resamples, 95 % CI of the difference)

| comparison | dataset | ΔAC@1 [95 % CI] | ΔAvg@5 [95 % CI] |
|---|---|---|---|
| declared graph − no graph | RE1 | **+0.22 [+0.12, +0.32]** | **+0.06 [+0.02, +0.10]** |
| declared graph − no graph | RE3 | **+0.23 [+0.10, +0.40]** | **+0.05 [+0.01, +0.09]** |
| declared graph − trace graph | RE3 | **+0.13 [+0.03, +0.27]** | **+0.04 [+0.00, +0.07]** |
| temporal off − temporal on | RE1 | **+0.10 [+0.03, +0.18]** | **+0.04 [+0.02, +0.06]** |
| temporal off − temporal on | RE3 | +0.10 [−0.10, +0.30] | +0.02 [−0.02, +0.06] |
| CRX-D declared − BARO | RE1 | +0.04 [−0.09, +0.16] | +0.03 [−0.02, +0.08] |
| CRX-D declared − CIRCA | RE1 | +0.05 [−0.09, +0.19] | +0.04 [−0.02, +0.11] |
| CRX-D declared − N-Sigma | RE1 | +0.14 [+0.00, +0.28] | **+0.09 [+0.03, +0.16]** |
| CRX-D declared − BARO | RE3 | **+0.63 [+0.47, +0.80]** | **+0.19 [+0.13, +0.28]** |
| CRX-D declared − CIRCA | RE3 | −0.23 [−0.47, +0.00] | −0.05 [−0.13, +0.02] |
| CRX-D declared − N-Sigma | RE3 | **−0.23 [−0.43, −0.03]** | −0.04 [−0.08, +0.00] |

Bold = the interval excludes zero.

## What this shows

1. **The dependency graph is CloudRAG X's one signal that clearly helps on real data.** Adding the declared graph
   raised AC@1 by about 0.22 on both datasets.
2. **The graph must be complete.** The trace-derived graph is missing the untraced services and is worse than the
   declared one (significant on RE3). In a real deployment, traces alone would not be enough for this system;
   declared topology (labels, Terraform, Kubernetes service references) is needed.
3. **Temporal precedence hurts on real data,** which is the opposite of the simulator. With 1 s metrics averaged to
   10 s, symptom and cause often start in the same bucket, and noise decides which onset looks first. Turning it off
   is significantly better on RE1 and better, but not significantly, on RE3. This finding came from the test split,
   so it has **not** been "fixed" here: any change to the temporal signal needs a new held-out set (e.g. RE2-OB).
4. **Against published methods:** on infrastructure faults (RE1) CloudRAG X is level with BARO and CIRCA (differences
   inside the noise) and ahead of N-Sigma. On code-level bugs (RE3) CIRCA and N-Sigma are ahead of it; the N-Sigma
   gap is significant. Its large lead over BARO on RE3 comes from BARO putting `redis` first in all 30 cases, though
   `redis` is never the root there. The cause (one column, `redis_diskio`) is explained in the RE2 section below;
   without that column BARO is ahead of CloudRAG X on RE3.
5. **The simulator's 1.0 scores do not carry over.** On real data the best CloudRAG X configuration reaches AC@1
   0.81 (RE1) and 0.73 (RE3). That is the honest starting number for any paper.

## Limits of this comparison

- **One system, two datasets, 155 cases.** Sock Shop, Train Ticket and RE2 (logs and traces) are not tested. RE3 has
  only 30 cases, so its intervals are wide.
- **Different time budgets.** RCAEval methods see the whole post-injection window (12–35 minutes). CloudRAG X ranks
  online, about 1–2 minutes after injection, as it would in production. This favours the baselines; giving CloudRAG X
  the full window was not tried.
- **No change events.** CloudRAG X's change-correlation signal, which carries a quarter of its score in the
  simulator, has nothing to use here.
- **Baselines that did not run on this machine.** PC-PageRank and CausalRCA need a compiled library that Windows
  Application Control blocks here. MicroCause failed on the first case and was then too slow to finish. RCD needs a
  Python 3.8 environment. These were left out rather than worked around.
- **ε-Diagnosis returns a short list** (only the services it flags), so it scores low partly by construction.
- **Baseline numbers were not checked against the RCAEval paper.** The paper's headline tables are for Train Ticket
  (RE2-TT), not these datasets, so the baselines here rest on running the upstream code unchanged.
- **The declared graph was typed in from the Online Boutique README.** It is public and label-free, but it is a manual
  input, not something CloudRAG X discovered.

## Bug fixes made during this work (they also affect the simulator path)

1. **Run-to-run nondeterminism in `rank_root_causes`.** Candidates are a Python `set`, and equal scores were left in
   set order, which changes with each process's string-hash seed. Ties are now broken by name. Two runs with
   different `PYTHONHASHSEED` values now give identical rankings (775 of 775 rows). Before the fix, three RE3
   top-1 answers changed between two identical runs.
2. **Tie-aware scoring** (above), so the name tie-break cannot inflate the scores.

The simulator held-out benchmark (E_full, seeds 401–410, all 18 scenarios) was re-run after fix 1: top-1 1.0,
recovery 1.0, MTTR 472.6 s, rollback rate 0, the same as v0.8.

## Reproduce

Download the data (about 220 MB), check the MD5 against the Zenodo page, and extract into `data/rcaeval/`:

```bash
curl -L -o data/rcaeval/zips/RE1-OB.zip "https://zenodo.org/records/14590730/files/RE1-OB.zip?download=1"
curl -L -o data/rcaeval/zips/RE3-OB.zip "https://zenodo.org/records/14590730/files/RE3-OB.zip?download=1"
# unzip each into data/rcaeval/RE1-OB and data/rcaeval/RE3-OB
```

Baselines, in their own environment:

```bash
uv venv experiments/external/.venv --python 3.12
uv pip install --python experiments/external/.venv "RCAEval[default]==1.12.3"
experiments/external/.venv/Scripts/python -I experiments/external/run_rcaeval_baselines.py \
    --root data/rcaeval --out data/rcaeval/baselines.jsonl --methods baro nsigma e_diagnosis circa dummy
```

CloudRAG X and the combined report:

```bash
cd backend && uv run python -m cloudragx.cli rcaeval --root ../data/rcaeval \
    --baselines ../data/rcaeval/baselines.jsonl --out ../experiments/reports/rcaeval-v0.9
```

Run time on this laptop: about 1.5 min for CloudRAG X (all five configurations), about 6.5 min for the fast baselines
and about 80 min for CIRCA.

## RE2-OB replication plan (written and committed before RE2-OB was run)

RE2-OB (91 cases; roots checkout, currency, email, productcatalog, recommendation; faults cpu, mem, disk, delay,
loss, socket) is a fresh held-out set. No case has been scored. Everything is frozen as in the commit that adds this
section: the same adapter settings, the same five CloudRAG X configurations, and the trace graph still built from
RE3-OB traces. Baselines are the same four RCAEval methods plus random, and multi-source BARO (`mmbaro`, which also
reads RE2's log and trace time series) as an extra reference. CloudRAG X uses metrics only.

Hypotheses, judged by paired bootstrap 95 % CIs on AC@1 and Avg@5:

- **H1** the declared graph beats no graph (CRX-D_declared_graph > CRX-C_no_dependency);
- **H2** turning temporal precedence off helps (CRX-D_declared_no_temporal > CRX-D_declared_graph);
- **H3** CRX-D_declared_graph differs from BARO and CIRCA (no direction predicted; RE1 and RE3 disagreed);
- **H4** the trace graph gap to the declared graph shrinks, because every RE2-OB root is a traced service.

## RE2-OB results (90 cases, run once with the frozen settings)

RE2-OB holds 90 cases, as RCAEval states. The zip also contains a stray `checkoutservice_cpu/multi-source-data` folder
(a packaging leftover with a nested zip); both loaders now skip folders that are not numbered repetitions. This was
fixed before any RE2 case was scored.

| method | AC@1 | AC@3 | Avg@5 |
|---|---|---|---|
| CRX-D_trace_graph | **0.839** | 0.944 | **0.941** |
| CRX-D_declared_no_temporal | 0.789 | **0.956** | 0.934 |
| RCAEval multi-source BARO, without `redis_diskio` (sensitivity) | 0.800 | 0.944 | 0.920 |
| CRX-D_declared_graph | 0.722 | 0.944 | 0.917 |
| RCAEval N-Sigma | 0.800 | 0.933 | 0.911 |
| RCAEval BARO, without `redis_diskio` (sensitivity) | 0.800 | 0.911 | 0.898 |
| CRX-B_statistical | 0.613 | 0.933 | 0.876 |
| CRX-C_no_dependency | 0.574 | 0.917 | 0.846 |
| RCAEval CIRCA | 0.622 | 0.889 | 0.827 |
| RCAEval multi-source BARO (as shipped) | 0.167 | 0.889 | 0.758 |
| RCAEval BARO (as shipped) | 0.144 | 0.878 | 0.742 |
| RCAEval ε-Diagnosis | 0.100 | 0.300 | 0.244 |
| random | 0.100 | 0.322 | 0.320 |

Avg@5 by fault:

| method | cpu | delay | disk | loss | mem | socket |
|---|---|---|---|---|---|---|
| CRX-D_trace_graph | 0.99 | 0.85 | 0.96 | 0.87 | 1.00 | 0.97 |
| CRX-D_declared_graph | 0.97 | 0.84 | 0.95 | 0.80 | 0.97 | 0.97 |
| RCAEval N-Sigma | 0.83 | 0.89 | 0.97 | 0.92 | 0.99 | 0.87 |
| RCAEval CIRCA | 0.87 | 0.69 | 0.87 | 0.83 | 0.92 | 0.79 |

**Why BARO fails as shipped, and the sensitivity run.** In 77 of 90 RE2 cases BARO ranks `redis` first, and the
same thing happened in all 30 RE3 cases. The cause is one column. `redis_diskio` is almost always 0 before injection
(interquartile range 0), and Redis's periodic disk writes then produce spikes that BARO's robust scaler turns into
z-scores of about 20,000–40,000, whatever the fault. That is a property of the data meeting BARO's scaler, not of
how it was called: the upstream code was run unchanged. To avoid judging BARO on this one column alone, a
**sensitivity run** removes only `redis_diskio` and reruns BARO unchanged otherwise. It is labelled as such and is not
RCAEval's own configuration.

**Hypotheses** (paired bootstrap, 95 % CI of the difference):

| | comparison | ΔAC@1 | ΔAvg@5 | verdict |
|---|---|---|---|---|
| H1 | declared graph − no graph | **+0.15 [+0.07, +0.23]** | **+0.07 [+0.03, +0.12]** | **supported** (third dataset in a row) |
| H2 | temporal off − temporal on | +0.07 [−0.02, +0.16] | +0.02 [−0.01, +0.04] | same direction, **not significant** |
| H3 | declared graph − BARO (as shipped) | **+0.58 [+0.46, +0.70]** | **+0.18 [+0.12, +0.23]** | different (driven by `redis_diskio`) |
| H3 | declared graph − BARO without `redis_diskio` | −0.08 [−0.19, +0.03] | +0.02 [−0.04, +0.08] | no detectable difference |
| H3 | declared graph − CIRCA | +0.10 [−0.02, +0.22] | **+0.09 [+0.03, +0.16]** | CloudRAG X ahead on Avg@5 |
| H4 | trace graph − declared graph | **+0.12 [+0.06, +0.18]** | **+0.02 [+0.01, +0.04]** | **reversed:** the trace graph is now *better* |

Best CloudRAG X configuration against the strongest baselines:

| comparison | ΔAC@1 | ΔAvg@5 |
|---|---|---|
| trace graph − N-Sigma | +0.04 [−0.07, +0.15] | +0.03 [−0.02, +0.09] |
| trace graph − BARO without `redis_diskio` | +0.04 [−0.07, +0.15] | +0.04 [−0.01, +0.11] |
| trace graph − multi-source BARO without `redis_diskio` | +0.04 [−0.07, +0.14] | +0.02 [−0.03, +0.07] |
| trace graph − CIRCA | **+0.22 [+0.11, +0.33]** | **+0.11 [+0.05, +0.18]** |

**What RE2 adds:**

1. **The graph result replicates.** It is the third dataset where the dependency graph clearly helps.
2. **The graph's source matters, and in a way the plan did not predict.** When every root is traced (RE2), the
   trace-derived graph beats the declared one. When the roots are untraced (RE1, RE3), the declared one wins. A plausible
   reading is that observed call edges are more accurate than the README's architecture, *where they exist*. A
   production setup would therefore merge both: declared topology for coverage, trace edges for accuracy. This
   reading is an interpretation and has not been tested.
3. **Turning temporal precedence off still helps, but no longer significantly.** Across three datasets the direction
   is the same (+0.10, +0.10, +0.07 AC@1); only RE1's interval excludes zero. This is a reason to redesign the
   temporal signal for coarse real-world metrics, not to drop it. Any redesign now needs a fourth held-out dataset.
4. **CloudRAG X is level with the best metric-only methods,** not ahead of them. It is clearly ahead of CIRCA on RE2.
   Against N-Sigma and BARO without `redis_diskio`, every interval includes zero. One honest summary: on Online
   Boutique, CloudRAG X's online ranking, made about 1–2 minutes after injection, matches offline methods that see
   12–35 minutes of post-injection data.

**Correction to the RE3 section above.** RE3's BARO result (AC@1 0.00) has the same `redis_diskio` cause. Without that
column, BARO reaches AC@1 0.867 on RE3, which is significantly ahead of CloudRAG X's declared graph (ΔAC@1 −0.23
[−0.43, −0.03]). On code-level bugs, CloudRAG X is behind three methods (CIRCA, N-Sigma and BARO without
`redis_diskio`), not two.

Full rows for all three datasets: `docs/research/data/rcaeval-v0.9-re2-cases.jsonl`.

## Next steps

1. ~~New held-out data: RE2-OB~~ done (section above). RE1/RE2/RE3-OB are now all used, so a redesigned temporal
   signal or a merged declared+trace graph must be judged on another system.
2. Run RE1-SS and RE1-TT (Sock Shop, Train Ticket) to see whether the graph result holds on other systems; that is
   also where a temporal-signal redesign should be tested.
3. Give CloudRAG X and the baselines the same time window, both online and offline.
4. Run PC-PageRank, RCD and MicroCause on a machine without the DLL block, using Linux or a Python 3.8 environment.
