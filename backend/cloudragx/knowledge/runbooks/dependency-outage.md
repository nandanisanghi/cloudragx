# Runbook: External dependency (payment provider) outage

## Symptoms
The client-side error rate and latency to an external API jump (503s, timeouts) while our own services show no change, deploy or resource problem. Callers of that dependency fail in turn.

## Diagnosis
Check the provider status page and client-side error codes. Confirm the errors start at the dependency edge first.

## Remediation
1. Fail over to the secondary provider endpoint.
2. If no secondary exists: enable graceful degradation (queue payments for retry) and communicate impact.
3. Rolling back our own services does not help.

## Verification
Dependency error rate back to baseline on the secondary endpoint; checkout success restored. Fail back when the primary recovers.
