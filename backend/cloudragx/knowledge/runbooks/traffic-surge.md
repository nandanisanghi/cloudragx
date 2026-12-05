# Runbook: Traffic surge and tier saturation

## Symptoms
Ingress request rate rises well above the normal daily curve, then several stateless tiers saturate at once: CPU near 100%, utilisation above 1, latency and 5xx rising together.

## Diagnosis
This is load, not a defect: no deploy or config change explains it and the request mix is unchanged. Check for campaigns, bots or retry storms.

## Remediation
1. Scale the saturated stateless tier together (gateway, frontend, auth, order), not one service at a time.
2. Check stateful dependencies (database connections) for headroom before scaling further.
3. Shed load or rate-limit only as a last resort; it counts against the availability SLO.

## Verification
Utilisation below 0.85 across the tier and latency within budget under the new load level.
