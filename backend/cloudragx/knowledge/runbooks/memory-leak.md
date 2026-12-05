# Runbook: Memory leak and OOMKilled restart loop

## Symptoms
Container memory climbs steadily after a release, pods are OOMKilled (exit code 137), restart counters increase, latency spikes during GC pressure and restarts.

## Diagnosis
Compare memory slope before and after the most recent deployment. A sustained positive slope that resets on restart points to a leak in the new release. Check heap dumps if available.

## Remediation
1. Roll back the deployment that introduced the leak (preferred, durable).
2. A rolling restart only buys time; the leak recurs at the same slope.
3. Raising memory limits delays OOM but does not fix the leak.

## Verification
Memory flat at the pre-release baseline for 10+ minutes and no new restarts.
