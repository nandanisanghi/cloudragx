# Multi-cloud: one digital twin across AWS, Azure and Google Cloud

CloudRAG X can watch several clouds as **one environment**. Every resource becomes a node of the same digital twin,
tagged with its cloud. Dependencies that cross clouds become edges too, so root-cause analysis can follow a fault
from, say, an AWS gateway through a Google Cloud service to an Azure database.

Everything is **read-only**. Approved fixes run on AWS resources only, behind the existing four locks (see
[aws-remediation.md](aws-remediation.md)). Azure and Google Cloud resources are diagnose-and-recommend only, and
the engine marks fix options on them as `unsupported`.

## What each connector reads

| Cloud | Discovery | Metrics | Changes | Identity it needs |
|---|---|---|---|---|
| AWS | Describe/List APIs ([aws.md](aws.md)) | CloudWatch | CloudTrail + discovery diffs | the read-only IAM policy |
| Azure | Azure Resource Graph (one query) | Azure Monitor | Activity Log + discovery diffs | built-in **Reader** + **Monitoring Reader** |
| Google Cloud | Cloud Asset Inventory (one search) | Cloud Monitoring | Admin Activity audit logs + discovery diffs | **Cloud Asset Viewer**, **Monitoring Viewer**, **Logs Viewer** |

### Azure: what becomes what

| Azure resource | Twin kind | Metrics |
|---|---|---|
| App Service / Function app | service | Requests, Http5xx, HttpResponseTime (average), plan CPU/memory % |
| Virtual machine | service | Percentage CPU |
| Azure SQL database | database | cpu_percent, storage_percent, sessions_percent, connection success/failure |
| PostgreSQL flexible server | database | cpu, memory, storage %, active connections |
| Cosmos DB account | database | requests, normalised RU consumption, server-side latency |
| Azure Cache for Redis | cache | CPU, used memory %, hits/misses → hit rate |
| Service Bus namespace | message_queue | active messages, requests, server errors |
| Application Gateway / API Management | api_gateway | requests, failures, latency |

App settings and connection strings are **not** read: listing them needs write-level permission and returns
secrets. Azure dependencies come from Application Gateway backend pools, the `cloudragx:depends-on` tag
(`name,name:kind`) and the cross-cloud join below. AKS clusters are left to the Kubernetes connector.

### Google Cloud: what becomes what

| GCP resource | Twin kind | Metrics |
|---|---|---|
| Cloud Run service | service (worker if a push subscription targets it) | request rate, 5xx rate, p95 latency, CPU/memory utilisation, instances |
| Cloud Function (gen 1) | service / worker (event trigger) | executions, non-ok executions, p95 execution time |
| Compute Engine instance (not GKE nodes) | service | CPU utilisation |
| Cloud SQL instance | database | CPU, memory, disk utilisation, connections |
| Memorystore for Redis | cache | memory usage ratio, cache hit ratio |
| Pub/Sub subscription | message_queue | undelivered messages |
| API Gateway | api_gateway | request rate, 5xx rate, p95 latency |

Cloud Run and Cloud Functions environment values are scanned for host names and then dropped; the values are
never stored. GCP labels allow no commas or colons, so the dependency label is `cloudragx-depends-on` with names
separated by `__` (for example `orders-db__payments`). `cloudragx-kind` and `cloudragx-ignore=true` work as on AWS.

## How the clouds are joined (`connectors/multicloud.py`)

1. **One namespace.** The clouds are merged in a fixed order: AWS, Azure, then GCP. A name that an earlier cloud
   already uses gets a prefix (`azure:edge`). AWS names never change, so the AWS actuator keeps working.
2. **Cross-cloud edges** carry `attrs.cross_cloud = true`. They are drawn with a "cross-cloud" label in the twin.
   - *Host names.* Each connector publishes the host names its resources answer on, such as
     `orders-api.azurewebsites.net`, `checkout-abc-uc.a.run.app` or an ALB DNS name. It also publishes the host names
     its resources point at but cannot resolve itself: AWS Lambda/ECS and Cloud Run/Functions environment values, and
     Application Gateway backends. A match between the two becomes a `calls` edge, or `publishes_to` when the target
     is a queue.
   - *Declared names.* A `depends-on` tag that names nothing in its own cloud is looked up in the other clouds.
   - *Explicit links.* Add `links: [{"src": "checkout", "dst": "orders-db", "kind": "calls"}]` to the environment
     for anything that no connector can see.
   - *Traces.* OpenTelemetry spans add edges on top, and they cross clouds naturally.
3. **Partial outages.** If one cloud cannot be read in a round, its last inventory is kept and the error appears under
   `multicloud.errors` in the environment summary. The other clouds keep feeding the twin. A collection fails only
   when no cloud at all can be read.

## Connecting

Settings → **Connect several clouds as one environment**, or call the API directly:

```json
POST /api/v1/environments
{
  "name": "shop-prod", "mode": "observed",
  "aws":   {"region": "us-east-1", "profile": "cloudragx-readonly"},
  "azure": {"subscription_id": "<uuid>", "resource_groups": ["shop"]},
  "gcp":   {"project_id": "shop-prod"},
  "links": [{"src": "checkout", "dst": "orders-db"}]
}
```

Install the SDKs on the API host. They are optional extras, so a plain install stays small:

```
cd backend
uv sync --extra aws --extra azure --extra gcp
az login                                       # Azure: DefaultAzureCredential
gcloud auth application-default login          # Google Cloud: Application Default Credentials
```

Credentials stay on the API host. CloudRAG X stores only the subscription id, project id, region and profile name.

## Try it without cloud accounts

**Scenarios & Research → Multi-cloud** runs the same shop placed across three managed Kubernetes clusters:

- the edge (gateway, frontend, auth) on AWS EKS
- order, payment and worker on Google Cloud GKE
- the data tier (db, cache, queue) on Azure AKS

| Scenario | What it shows |
|---|---|
| `multicloud-db-exhaustion` | The root cause (Azure database) is in a different cloud from the loudest symptoms (AWS gateway). |
| `multicloud-slow-leak` | A slow leak on GCP is flagged by **early warning** before the regular alarm. |
| `multicloud-disk-filling` | An Azure disk is projected to fill. Early warning gives the time to full, and a preventive fix is proposed before failure. |
| `multicloud-control` | No fault: measures false alarms and false early warnings. |

## Status and limits

- **Tested:** the Azure and GCP mappings and the multi-cloud join are tested with recorded-shape fixtures
  (`tests/test_multicloud.py`). The multi-cloud scenarios run end to end in the simulator.
- **Not tested on real clouds:** `LiveAzureSource` and `LiveGcpSource` have **not** been run against a real Azure
  subscription or GCP project by this project. Only AWS has a live run on record
  ([research/live-aws-run-1.md](research/live-aws-run-1.md)).
- **Metric differences:** Azure App Service reports *average* response time, not p95, so it is stored as `p95_ms`
  with that caveat. Cloud metrics arrive minutes late, so observed cloud environments verify fixes after 10 minutes
  over the last 5 minutes of data.
- **Remediation:** remediation on Azure and GCP is not implemented. Their resources are recommendation-only.
