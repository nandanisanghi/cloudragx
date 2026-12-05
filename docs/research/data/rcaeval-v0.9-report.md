# CloudRAG X on RCAEval (real fault injections, Online Boutique)

> **REAL-SYSTEM DATA, NOT SYNTHETIC.** Cases come from RCAEval (Zenodo 14590730): faults injected into a real Online Boutique deployment. Results cover these two datasets only.

- datasets: RE1-OB, RE3-OB
- cases: 155
- baseline files: ../data/rcaeval/baselines-final.jsonl
- generated: 2026-11-29T02:43:09

## RE1-OB, test split (100 cases)

| method | AC@1 | AC@3 | Avg@5 | top-1 tied | detected | answer from fallback |
|---|---|---|---|---|---|---|
| CRX-D_declared_no_temporal | 0.81 | 0.96 | 0.936 | 0.04 | 0.99 | 0.01 |
| CRX-B_statistical | 0.786 | 0.939 | 0.918 | 0.24 | 0.99 | 0.01 |
| CRX-D_declared_graph | 0.71 | 0.95 | 0.899 | 0.0 | 0.99 | 0.01 |
| CRX-D_trace_graph | 0.67 | 0.94 | 0.89 | 0.0 | 0.99 | 0.01 |
| RCAEval-baro | 0.67 | 0.91 | 0.87 | 0.0 |  |  |
| RCAEval-circa | 0.66 | 0.9 | 0.858 | 0.0 |  |  |
| CRX-C_no_dependency | 0.492 | 0.92 | 0.839 | 0.1 | 0.99 | 0.01 |
| RCAEval-nsigma | 0.57 | 0.87 | 0.808 | 0.0 |  |  |
| RCAEval-dummy | 0.07 | 0.19 | 0.23 | 0.0 |  |  |
| RCAEval-e_diagnosis | 0.13 | 0.24 | 0.212 | 0.0 |  |  |

Avg@5 by fault (RE1-OB, test):

| method | cpu | delay | disk | loss | mem |
|---|---|---|---|---|---|
| CRX-D_declared_no_temporal | 0.98 | 0.98 | 0.88 | 0.91 | 0.93 |
| CRX-B_statistical | 0.995 | 0.86 | 0.995 | 0.82 | 0.921 |
| CRX-D_declared_graph | 0.9 | 0.95 | 0.85 | 0.89 | 0.905 |
| CRX-D_trace_graph | 0.92 | 0.91 | 0.79 | 0.89 | 0.94 |
| RCAEval-baro | 0.83 | 0.92 | 0.93 | 0.68 | 0.99 |
| RCAEval-circa | 0.92 | 0.93 | 0.95 | 0.6 | 0.89 |
| CRX-C_no_dependency | 0.84 | 0.87 | 0.87 | 0.77 | 0.845 |
| RCAEval-nsigma | 0.92 | 0.65 | 0.85 | 0.62 | 1.0 |
| RCAEval-dummy | 0.2 | 0.12 | 0.33 | 0.26 | 0.24 |
| RCAEval-e_diagnosis | 0.22 | 0.45 | 0.22 | 0.12 | 0.05 |

## RE3-OB, test split (30 cases)

| method | AC@1 | AC@3 | Avg@5 | top-1 tied | detected | answer from fallback |
|---|---|---|---|---|---|---|
| RCAEval-circa | 0.867 | 1.0 | 0.96 | 0.0 |  |  |
| RCAEval-nsigma | 0.867 | 0.967 | 0.947 | 0.0 |  |  |
| CRX-D_declared_no_temporal | 0.733 | 0.972 | 0.927 | 0.133 | 1.0 | 0.0 |
| CRX-D_declared_graph | 0.633 | 0.972 | 0.907 | 0.0 | 1.0 | 0.0 |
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
| CRX-D_trace_graph | 0.911 | 0.933 | 0.867 | 0.867 | 0.783 |
| CRX-B_statistical | 0.856 | 0.9 | 0.85 | 0.883 | 0.867 |
| CRX-C_no_dependency | 0.822 | 0.867 | 0.9 | 0.867 | 0.833 |
| RCAEval-e_diagnosis | 0.6 | 1.0 | 0.533 | 0.8 | 0.9 |
| RCAEval-baro | 0.8 | 0.733 | 0.8 | 0.8 | 0.4 |
| RCAEval-dummy | 0.422 | 0.467 | 0.067 | 0.167 | 0.4 |

## RE1-OB, dev split (25 cases)

| method | AC@1 | AC@3 | Avg@5 | top-1 tied | detected | answer from fallback |
|---|---|---|---|---|---|---|
| CRX-D_declared_no_temporal | 0.8 | 1.0 | 0.956 | 0.08 | 1.0 | 0.0 |
| CRX-B_statistical | 0.717 | 0.95 | 0.908 | 0.4 | 1.0 | 0.0 |
| CRX-D_declared_graph | 0.78 | 0.92 | 0.908 | 0.04 | 1.0 | 0.0 |
| CRX-D_trace_graph | 0.78 | 0.96 | 0.908 | 0.04 | 1.0 | 0.0 |
| CRX-C_no_dependency | 0.74 | 0.88 | 0.872 | 0.04 | 1.0 | 0.0 |
| RCAEval-nsigma | 0.72 | 0.84 | 0.864 | 0.0 |  |  |
| RCAEval-baro | 0.72 | 0.88 | 0.848 | 0.0 |  |  |
| RCAEval-circa | 0.56 | 0.88 | 0.792 | 0.0 |  |  |
| RCAEval-dummy | 0.2 | 0.28 | 0.296 | 0.0 |  |  |
| RCAEval-e_diagnosis | 0.04 | 0.2 | 0.152 | 0.0 |  |  |

Avg@5 by fault (RE1-OB, dev):

| method | cpu | delay | disk | loss | mem |
|---|---|---|---|---|---|
| CRX-D_declared_no_temporal | 0.96 | 0.98 | 1.0 | 0.94 | 0.9 |
| CRX-B_statistical | 0.98 | 0.9 | 1.0 | 0.76 | 0.9 |
| CRX-D_declared_graph | 0.88 | 0.98 | 0.8 | 0.96 | 0.92 |
| CRX-D_trace_graph | 0.92 | 0.94 | 0.8 | 0.92 | 0.96 |
| CRX-C_no_dependency | 0.8 | 0.92 | 0.84 | 0.84 | 0.96 |
| RCAEval-nsigma | 0.84 | 0.96 | 0.76 | 0.8 | 0.96 |
| RCAEval-baro | 0.8 | 0.92 | 0.96 | 0.56 | 1.0 |
| RCAEval-circa | 1.0 | 0.88 | 0.84 | 0.48 | 0.76 |
| RCAEval-dummy | 0.0 | 0.28 | 0.36 | 0.48 | 0.36 |
| RCAEval-e_diagnosis | 0.2 | 0.16 | 0.28 | 0.12 | 0.0 |
