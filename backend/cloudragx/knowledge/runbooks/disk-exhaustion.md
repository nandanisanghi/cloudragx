# Runbook: Database disk filling up

## Symptoms
Data volume usage grows linearly; WAL is retained by a replication slot whose consumer is not reading. At ~95% writes fail with "No space left on device".

## Diagnosis
Find what retains data: inactive replication slots, archive_command failures, runaway logs. Project time-to-full from the growth slope; this incident is usually visible well before it causes errors.

## Remediation
1. Remove the stale replication slot (revert the change that created it); WAL is recycled and usage drops.
2. Expanding the volume only buys time while growth continues.

## Verification
Disk usage back to its normal level and no longer growing.
