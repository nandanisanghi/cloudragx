# Terraform connector (read-only)

Terraform says what *should* exist; the AWS connector sees what *does*. Pointing an AWS environment at a Terraform
state file gives CloudRAG X both: declared dependencies for the twin, and drift between the two.

## Use it

Add `terraform_state` (a path on the API host) when creating the AWS environment:

```json
{"name": "shop", "mode": "observed",
 "aws": {"region": "eu-west-1", "profile": "cloudragx-readonly", "terraform_state": "/srv/infra/terraform.tfstate"}}
```

Either a state file (format version 4, what `terraform state pull` prints) or the output of `terraform show -json`
works. The file is re-read at every discovery, so a new `terraform apply` is picked up on its own. From the command
line:

```bash
cd backend && uv run python -m cloudragx.cli terraform path/to/terraform.tfstate                 # what it declares
cd backend && uv run python -m cloudragx.cli terraform path/to/terraform.tfstate --region eu-west-1 --profile cloudragx-readonly   # plus drift
```

`GET /api/v1/environments/{id}/terraform/drift` returns the current drift list.

## What it reads

| Terraform | Twin |
|---|---|
| `aws_lambda_function`, `aws_ecs_service`, `aws_autoscaling_group`, `aws_instance` | service nodes |
| `aws_dynamodb_table`, `aws_db_instance` | database nodes |
| `aws_sqs_queue` | message queue nodes |
| `aws_elasticache_cluster` | cache nodes |
| `aws_lb` / `aws_alb`, `aws_apigatewayv2_api`, `aws_api_gateway_rest_api` | gateway nodes |
| `aws_lambda_event_source_mapping` | worker `consumes_from` queue |
| `aws_apigatewayv2_integration`, `aws_api_gateway_integration` | API `calls` its target |
| Lambda environment values naming another resource (name, ARN or URL) | `calls` / `publishes_to` |
| a compute resource's `dependencies` on a data store, when nothing above already links them | `calls` (`via: depends_on`) |

Node keys are AWS resource names, the same keys the AWS connector uses, so declared edges attach to the discovered
nodes and each discovered resource is labelled with its Terraform address. Declared edges carry
`declared: "terraform"` and `via`.

## Drift

| Kind | Meaning |
|---|---|
| `missing` | Terraform manages it, AWS does not have it |
| `unmanaged` | AWS has it, Terraform does not (only for resource types the state manages at all) |
| `config` | a setting differs: Lambda memory/timeout, DynamoDB read/write capacity, RDS class/storage, ElastiCache node type, ASG min/max, ECS desired count |

Each drift item becomes a log line on that resource (`Terraform drift: crx-live-orders: wcu is 1 in AWS but 10 in
Terraform`): INFO for drift already present when the environment connects, WARN for drift that appears later. So a
hand-made change that causes an incident shows up as evidence, and the Ask assistant can find it with `search_logs`.

## Safety

State files can hold secrets. CloudRAG X keeps only resource names, identifiers and the numeric settings above.
Environment variable values are compared against known resource names to find edges and then dropped; they are
never stored, logged or returned. It never runs Terraform and never writes the file. The path is not shown in the UI.

## Tests and limits

`backend/tests/test_terraform_connector.py` covers both file formats, modules, the edge rules, that secret values are
not kept, the drift rules, and drift on the live-kit stack in moto (a table throttled outside Terraform is reported
as WARN drift). Not yet tested against a real Terraform project. Only the AWS provider is understood; remote state
(S3 backend) needs `terraform state pull > file` first.
