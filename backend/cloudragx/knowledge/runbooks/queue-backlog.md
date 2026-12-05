# Runbook: Message queue backlog

## Symptoms
Queue depth grows linearly, consumer lag warnings, consumers pegged at full utilisation, publishers slow down once backpressure engages.

## Diagnosis
Compare publish rate with consumer throughput. Look for consumer config changes (batch size, prefetch, concurrency) or a consumer deploy.

## Remediation
1. Revert the consumer configuration change if one preceded the backlog.
2. Scale consumers horizontally so throughput exceeds the publish rate; the backlog drains at (throughput - publish rate).
3. Consider shedding non-critical publishers if drain time is too long.

## Verification
Queue depth decreasing then back to baseline; publisher latency restored.
