# Runbook: General incident triage

## First five minutes
Identify the first service that became anomalous, list deploys and config changes in the previous 30 minutes, and check whether the anomalous services share a dependency.

## Communicate
Open an incident channel, assign an incident commander, post the customer impact (SLO burn) and the next update time.

## Safety
Prefer reversible actions (rollback, scale) over irreversible ones. Verify recovery against telemetry, not against the success of an API call.
