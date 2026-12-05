# Runbook: Kubernetes node network degradation

## Symptoms
Packet loss and TCP retransmits on one node; "connection reset by peer" and i/o timeouts from every pod scheduled on that node, while the same services elsewhere are fine. No deploy or config change lines up.

## Diagnosis
Group the failing pods by node. If all of them share one node, the node is the cause. Check node network metrics and kernel logs.

## Remediation
1. Cordon and drain the node so its pods reschedule onto healthy nodes.
2. Keep the node cordoned and open a ticket with the infrastructure team; do not uncordon until the NIC/host is replaced.

## Verification
Moved services back to baseline latency and error rate; the drained node carries no workloads.
