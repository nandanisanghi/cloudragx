# Runbook: Cache degradation causing database overload

## Symptoms
Cache hit ratio falls sharply, evictions rise, and shortly after the database shows higher request rate, CPU and connection usage. Every service that reads through the cache slows down.

## Diagnosis
The database is a symptom here. Check whether the hit ratio fell before the database load rose, and look for changes to cache memory limits (maxmemory), eviction policy or TTLs.

## Remediation
1. Revert the cache configuration change (restores hit ratio within minutes).
2. Do not restart or flush the cache: a cold cache makes the database load worse.
3. Do not scale the database first; it treats the symptom.

## Verification
Hit ratio back above 85%, database connections and latency back to baseline.
