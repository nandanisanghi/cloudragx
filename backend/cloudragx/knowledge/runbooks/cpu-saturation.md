# Runbook: CPU saturation and cascading latency

## Symptoms
A service runs at ~100% CPU with utilisation above 1, its latency rises sharply and callers (frontend, gateway) slow down or time out.

## Diagnosis
Check CPU per request before/after recent changes (e.g. hashing cost, compression level, logging level). Check traffic: a load increase looks similar but shows higher request rate.

## Remediation
1. Revert the configuration change that increased per-request CPU cost.
2. Scale the service horizontally to restore headroom (works for load increases too).
3. Rate-limit expensive endpoints if neither is possible.

## Verification
Utilisation below 0.8, service and caller latency back to baseline.
