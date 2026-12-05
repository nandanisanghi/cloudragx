# Runbook: Bad deployment causing elevated error rate

## Symptoms
Error rate steps up right after a deploy; a new exception template appears in logs (e.g. NullPointerException) tagged with the new version; callers report 5xx from the service.

## Diagnosis
Diff error log templates before and after the deploy. Confirm the step aligns with the rollout time. Check whether only the new version emits the error.

## Remediation
1. Roll back the deployment.
2. Keep the bad version out of the release train until a fix is verified in staging.

## Verification
Error rate back below 1% for the service and its callers; availability SLO burn rate below 1.
