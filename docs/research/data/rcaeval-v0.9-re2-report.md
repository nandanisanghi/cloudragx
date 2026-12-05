# CloudRAG X on RCAEval (real fault injections, Online Boutique)

> **REAL-SYSTEM DATA, NOT SYNTHETIC.** Cases come from RCAEval (Zenodo 14590730): faults injected into a real Online Boutique deployment. Results cover these two datasets only.

- datasets: RE2-OB, RE3-OB
- cases: 120
- baseline files: ../data/rcaeval/re2-all-baselines.jsonl, ../data/rcaeval/baselines-final.jsonl
- generated: 2026-11-29T10:22:45

## RE2-OB, test split (90 cases)

| method | AC@1 | AC@3 | Avg@5 | top-1 tied | detected | answer from fallback |
|---|---|---|---|---|---|---|
| CRX-D_trace_graph | 0.839 | 0.944 | 0.941 | 0.044 | 1.0 | 0.0 |
| CRX-D_declared_no_temporal | 0.789 | 0.956 | 0.934 | 0.122 | 1.0 | 0.0 |
| RCAEval-mmbaro-without_redis_diskio | 0.8 | 0.944 | 0.92 | 0.0 |  |  |
| CRX-D_declared_graph | 0.722 | 0.944 | 0.917 | 0.033 | 1.0 | 0.0 |
| RCAEval-nsigma | 0.8 | 0.933 | 0.911 | 0.0 |  |  |
| RCAEval-baro-without_redis_diskio | 0.8 | 0.911 | 0.898 | 0.0 |  |  |
| CRX-B_statistical | 0.613 | 0.933 | 0.876 | 0.567 | 1.0 | 0.0 |
| CRX-C_no_dependency | 0.574 | 0.917 | 0.846 | 0.1 | 1.0 | 0.0 |
| RCAEval-circa | 0.622 | 0.889 | 0.827 | 0.0 |  |  |
| RCAEval-mmbaro | 0.167 | 0.889 | 0.758 | 0.0 |  |  |
| RCAEval-baro | 0.144 | 0.878 | 0.742 | 0.0 |  |  |
| RCAEval-dummy | 0.1 | 0.322 | 0.32 | 0.0 |  |  |
| RCAEval-e_diagnosis | 0.1 | 0.3 | 0.244 | 0.0 |  |  |

Avg@5 by fault (RE2-OB, test):

| method | cpu | delay | disk | loss | mem | socket |
|---|---|---|---|---|---|---|
| CRX-D_trace_graph | 0.993 | 0.853 | 0.96 | 0.867 | 1.0 | 0.973 |
| CRX-D_declared_no_temporal | 0.967 | 0.88 | 0.96 | 0.908 | 0.933 | 0.953 |
| RCAEval-mmbaro-without_redis_diskio | 0.84 | 0.893 | 0.973 | 0.92 | 1.0 | 0.893 |
| CRX-D_declared_graph | 0.973 | 0.84 | 0.947 | 0.795 | 0.973 | 0.973 |
| RCAEval-nsigma | 0.827 | 0.893 | 0.973 | 0.92 | 0.987 | 0.867 |
| RCAEval-baro-without_redis_diskio | 0.787 | 0.88 | 0.973 | 0.92 | 1.0 | 0.827 |
| CRX-B_statistical | 0.913 | 0.82 | 0.94 | 0.807 | 0.853 | 0.92 |
| CRX-C_no_dependency | 0.94 | 0.787 | 0.907 | 0.593 | 0.927 | 0.92 |
| RCAEval-circa | 0.867 | 0.693 | 0.867 | 0.827 | 0.92 | 0.787 |
| RCAEval-mmbaro | 0.653 | 0.693 | 0.787 | 0.813 | 0.893 | 0.707 |
| RCAEval-baro | 0.627 | 0.693 | 0.787 | 0.8 | 0.88 | 0.667 |
| RCAEval-dummy | 0.44 | 0.293 | 0.213 | 0.36 | 0.24 | 0.373 |
| RCAEval-e_diagnosis | 0.147 | 0.467 | 0.28 | 0.253 | 0.187 | 0.133 |

## RE3-OB, test split (30 cases)

| method | AC@1 | AC@3 | Avg@5 | top-1 tied | detected | answer from fallback |
|---|---|---|---|---|---|---|
| RCAEval-circa | 0.867 | 1.0 | 0.96 | 0.0 |  |  |
| RCAEval-nsigma | 0.867 | 0.967 | 0.947 | 0.0 |  |  |
| CRX-D_declared_no_temporal | 0.733 | 0.972 | 0.927 | 0.133 | 1.0 | 0.0 |
| CRX-D_declared_graph | 0.633 | 0.972 | 0.907 | 0.0 | 1.0 | 0.0 |
| RCAEval-baro-without_redis_diskio | 0.867 | 0.9 | 0.9 | 0.0 |  |  |
| CRX-D_trace_graph | 0.5 | 0.942 | 0.87 | 0.0 | 1.0 | 0.0 |
| CRX-B_statistical | 0.378 | 1.0 | 0.867 | 0.467 | 1.0 | 0.0 |
| CRX-C_no_dependency | 0.4 | 1.0 | 0.853 | 0.0 | 1.0 | 0.0 |
| RCAEval-e_diagnosis | 0.5 | 0.833 | 0.727 | 0.0 |  |  |
| RCAEval-baro | 0.0 | 0.9 | 0.713 | 0.0 |  |  |
| RCAEval-dummy | 0.067 | 0.333 | 0.3 | 0.0 |  |  |

Avg@5 by fault (RE3-OB, test):

| method | f1 | f2 | f3 | f4 | f5 |
|---|---|---|---|---|---|
| RCAEval-circa | 0.956 | 0.867 | 1.0 | 0.933 | 1.0 |
| RCAEval-nsigma | 0.933 | 1.0 | 1.0 | 1.0 | 0.833 |
| CRX-D_declared_no_temporal | 0.989 | 1.0 | 0.883 | 0.917 | 0.85 |
| CRX-D_declared_graph | 0.933 | 0.933 | 0.933 | 0.933 | 0.8 |
| RCAEval-baro-without_redis_diskio | 1.0 | 0.933 | 1.0 | 1.0 | 0.533 |
| CRX-D_trace_graph | 0.911 | 0.933 | 0.867 | 0.867 | 0.783 |
| CRX-B_statistical | 0.856 | 0.9 | 0.85 | 0.883 | 0.867 |
| CRX-C_no_dependency | 0.822 | 0.867 | 0.9 | 0.867 | 0.833 |
| RCAEval-e_diagnosis | 0.6 | 1.0 | 0.533 | 0.8 | 0.9 |
| RCAEval-baro | 0.8 | 0.733 | 0.8 | 0.8 | 0.4 |
| RCAEval-dummy | 0.422 | 0.467 | 0.067 | 0.167 | 0.4 |
