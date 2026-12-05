# Read-only AWS connector

CloudRAG X can watch one AWS account and region as an **observed** environment. It uses the same twin, detectors,
root-cause analysis and Recovery Lab as the simulator and the Kubernetes connector. It never changes anything:
observed environments are read-only, so incidents end with a recommendation. When symptoms clear after someone
applies a fix, the incident closes and records the change that most likely fixed it.

The connector itself stays read-only. Applying approved fixes is a separate, opt-in feature with its own identity:
see [aws-remediation.md](aws-remediation.md).

## What it reads

| AWS | Becomes |
|---|---|
| Auto Scaling groups | service nodes (instances are folded into their group; replicas = InService instances; version = launch template:version) |
| EC2 instances not in a group | service nodes |
| Application / Network Load Balancers | `api_gateway` nodes; `calls` edges to their targets through target groups (ASG attachments, instances, Lambda functions) |
| RDS instances | `database` nodes (engine, class, storage, parameter groups) |
| ElastiCache clusters | `cache` nodes |
| Lambda functions | service nodes, or `worker` when they consume a queue (version = code hash) |
| SQS queues | `message_queue` nodes |
| ECS services | service nodes (replicas = desired tasks; version = container images; config = CPU/memory and a hash per env variable) |
| DynamoDB tables | `database` nodes (billing mode, provisioned capacity, indexes) |
| API Gateway REST and HTTP APIs | `api_gateway` nodes; `calls` edges to their integrations (Lambda functions, load balancers via private integrations, URLs of known resources) |
| Lambda event source mappings | `consumes_from` edges |
| ECS services in an ALB target group | `calls` edges from the load balancer |
| Lambda / ECS environment values that contain another resource's endpoint, queue URL, ARN or table name | `calls` / `publishes_to` edges (`inferred: env`). Values are scanned in memory and **never stored**: Lambda keeps variable names, ECS keeps a short hash per variable so a changed value shows up as a config change |
| Security-group rules that admit a compute resource's group into an RDS/ElastiCache group | `calls` edges (`inferred: security_group`) |
| Tags `cloudragx:kind`, `cloudragx:depends-on` ("a,b:fronts"), `cloudragx:ignore`, `cloudragx:criticality` | overrides |
| CloudWatch metrics (1-minute) | ALB: rps, error_rate (target + ELB 5xx), p95_ms · ASG / ECS service behind an ALB: rps, error_rate, p95_ms from its target group · Lambda, API Gateway: rps, error_rate, p95_ms · EC2/ASG/ECS/RDS/ElastiCache: cpu · ECS: memory · RDS: db_connections, disk (% of allocated storage used) · ElastiCache Redis: hit_rate · SQS: queue_depth · DynamoDB: rps (consumed capacity units/s), error_rate (throttled share), saturation (of provisioned capacity) |
| Discovery differences between polls | change events: new code hash / launch template version / container image / engine version / API stage deployment → `deploy`; config → `config`; desired capacity or desired tasks → `scale` |
| CloudTrail write events discovery cannot see (security-group rules, parameter groups, listener/target-group changes, table and API stage/integration updates, reboots) | change events with the caller's identity as actor |
| CloudWatch alarms entering ALARM | WARN log lines on the resource |

The first poll backfills **3 hours** of CloudWatch history, so detectors have a baseline right away. After that it
polls every 60 s (configurable, minimum 60 s).

## Delays you should expect

- CloudWatch publishes 1-minute data with a lag of about 1–3 minutes, and detectors need 3 consecutive minutes, so
  detection is typically **4–6 minutes after onset**. The Kubernetes connector is faster (about 1 minute).
- CloudTrail delivers events with up to ~15 minutes of delay, so those changes may arrive after the incident is
  diagnosed. Deploys and config changes seen by discovery are immediate.

## Cost

`GetMetricData` is billed per metric requested (list price $0.01 per 1,000). At the default 60 s interval, each
metric costs about $0.43 per month. The connector caps metrics per poll (`max_metrics`, default 200, which is at
most ≈ $86/month) and shows its estimate on the environment (Settings page). All other calls are Describe/List/Get
calls without per-call charges, apart from normal API rate limits.

## IAM policy (least privilege)

Create a dedicated role or user with exactly this policy. Avoid the AWS-managed `ReadOnlyAccess`: it can also read
S3 objects, secrets metadata and much more than CloudRAG X needs.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "CloudRagXDiscovery",
      "Effect": "Allow",
      "Action": [
        "ec2:DescribeInstances",
        "ec2:DescribeSecurityGroups",
        "autoscaling:DescribeAutoScalingGroups",
        "elasticloadbalancing:DescribeLoadBalancers",
        "elasticloadbalancing:DescribeTargetGroups",
        "elasticloadbalancing:DescribeTargetHealth",
        "rds:DescribeDBInstances",
        "elasticache:DescribeCacheClusters",
        "lambda:ListFunctions",
        "lambda:ListEventSourceMappings",
        "lambda:ListTags",
        "sqs:ListQueues",
        "sqs:GetQueueAttributes",
        "sqs:ListQueueTags",
        "ecs:ListClusters",
        "ecs:ListServices",
        "ecs:DescribeServices",
        "ecs:DescribeTaskDefinition",
        "dynamodb:ListTables",
        "dynamodb:DescribeTable",
        "dynamodb:ListTagsOfResource"
      ],
      "Resource": "*"
    },
    {
      "Sid": "CloudRagXApiGatewayRead",
      "Effect": "Allow",
      "Action": "apigateway:GET",
      "Resource": [
        "arn:aws:apigateway:*::/restapis",
        "arn:aws:apigateway:*::/restapis/*",
        "arn:aws:apigateway:*::/apis",
        "arn:aws:apigateway:*::/apis/*"
      ]
    },
    {
      "Sid": "CloudRagXSignals",
      "Effect": "Allow",
      "Action": ["cloudwatch:GetMetricData", "cloudwatch:DescribeAlarms", "cloudtrail:LookupEvents"],
      "Resource": "*"
    }
  ]
}
```

`lambda:ListFunctions` and `ecs:DescribeTaskDefinition` return environment variable *values*. CloudRAG X scans them only for endpoints and drops
them, but the identity can still see them. Keep secrets in Secrets Manager or SSM rather than in plain Lambda
environment variables. Removing `cloudtrail:LookupEvents` is fine: CloudTrail changes are then skipped.

## Connect

On the API host, configure a profile for that identity (`aws configure --profile cloudragx-readonly`, or SSO), then:

```bash
cd backend && uv sync --extra llm --extra k8s --extra aws && uv run cloudragx serve --port 8000
```

In the UI: **Settings → Connect an AWS account**, with the region and profile name. Or use the API:

```bash
curl -s localhost:8000/api/v1/environments -H "authorization: Bearer <admin token>" -H 'content-type: application/json' -d '{"name":"prod-us-east-1","mode":"observed","aws":{"region":"us-east-1","profile":"cloudragx-readonly"}}'
```

## Tests

`backend/tests/test_aws_connector.py` runs the connector against [moto](https://github.com/getmoto/moto), which
mocks the AWS APIs (no account, no network). It builds an ALB → Auto Scaling group → RDS stack wired by security
groups, plus a Lambda that consumes one SQS queue and publishes to another; then an ECS Fargate service behind the
same ALB (its task environment names a DynamoDB table and a queue), a REST API proxying to the Lambda and an HTTP API
with a private integration to the ALB listener. It then checks discovery, CloudWatch
backfill, change detection, the cost cap, API creation, and a full incident: a Lambda code deploy starts failing,
CloudRAG X diagnoses a bad deployment at that function, and the rollback recommendation is not executed; and the same
for an ECS image deploy, where the ALB's per-target-group metrics point at the failing service rather than the
load balancer.

## Limits

- One region per environment; no cross-account roles yet (use one environment per account/region).
- Not yet covered: EKS workloads (use the Kubernetes connector), ECS services without a load balancer get CPU and
  memory only (no request metrics; send OpenTelemetry traces for those), Service Connect / Cloud Map edges,
  WebSocket API metrics, S3, Step Functions, CloudFront, Route 53 health checks, X-Ray traces.
- DynamoDB has no per-table request count or latency without an operation dimension; consumed capacity and
  throttles stand in for load and errors.
- No CloudWatch Logs: log templates come only from alarms and CloudTrail.
- Tested against moto, not yet against a live account. [deploy/aws-live](../deploy/aws-live/README.md) is a kit for
  that first live test: a small sandbox stack, traffic, four scripted faults with ground truth, and a scorer.
