# Runbook: Database connection exhaustion

## Symptoms
db_connections pinned at max_connections, "remaining connection slots are reserved" in database logs, "could not acquire connection from pool" in callers, latency on every service that uses the database.

## Diagnosis
Check recent changes to max_connections or pool sizes (Terraform, parameter groups). Compare demanded connections (request rate x hold time) with the limit.

## Remediation
1. Revert the configuration change that lowered the connection limit.
2. Do not scale callers horizontally: more replicas open more connections and make it worse.
3. Longer term: add a connection pooler (PgBouncer) and set per-service pool budgets.

## Verification
Connections below 80% of the limit, pool-timeout errors gone, caller latency back to baseline.
