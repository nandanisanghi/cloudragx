# AWS remediation (approved fixes)

By default an AWS environment is read-only: CloudRAG X diagnoses and recommends. This page describes the opt-in
mode in which a human approves CloudRAG X's recommended fix and CloudRAG X applies it, verifies recovery from
CloudWatch, and rolls it back if verification fails.

## Four locks

Nothing changes in AWS unless all four are open.

| Lock | Who opens it | How |
|---|---|---|
| Server switch | whoever runs the API | `CLOUDRAGX_ALLOW_REAL_ACTIONS=true` in `backend/.env` |
| Environment | an admin | `PATCH /api/v1/environments/{id}` with `{"actions_profile": "<profile>", "mutability": "mutable"}` |
| Approval | a responder (an admin for L4) | approve the action on the Approvals page; on real infrastructure the policy gate **never** auto-approves, whatever `auto_remediate` says |
| Resource opt-in | whoever owns the resource | tag it `cloudragx:remediate=true`; untagged resources are refused |

`actions_profile` must be a different AWS profile from the read-only connector profile; the API refuses the same
name. It should hold a write policy scoped to the resources you opt in. For the live test kit that is
[deploy/aws-live/cloudragx-remediation-policy.json](../deploy/aws-live/cloudragx-remediation-policy.json), which can
only touch `crx-live-*` functions, their event source mappings and the `crx-live-*` table. Setting
`"mutability": "read_only"` turns it off again immediately.

## What it can do

| Resource | Action | What happens | Inverse (used on failed verification) |
|---|---|---|---|
| Lambda | `rollback_deployment` | publishes the current state as a version, then restores the code of the newest earlier published version whose code differs | restore code from that snapshot version |
| Lambda | `rollback_config` | if an SQS event source mapping is disabled, re-enables it; otherwise restores environment variables, memory and timeout from the newest earlier published version whose configuration differs | disable the mapping again / restore config from the snapshot |
| DynamoDB | `rollback_config` | restores the provisioned read/write capacity from before the last recorded capacity change | set the capacity back |
| ECS | `rollback_deployment`, `scale_service`, `restart_service` | previous task definition revision / desired count / forced new deployment | previous task definition / previous count / none |
| Auto Scaling group | `scale_service`, `restart_service` | desired capacity within MinSize..MaxSize / instance refresh | previous capacity / none |

Anything else returns "not supported" and the incident stays with a recommendation.

**Lambda rollback needs published versions.** CloudRAG X restores from versions, so publish one for each release
(the kit's `deploy` publishes a known-good baseline). Environment variable values are copied from one version to
another inside AWS; CloudRAG X never reads them into its database, and the inverse is a version number.

## Tests and limits

`backend/tests/test_aws_actuator.py` runs each live-kit fault on moto, applies the fix CloudRAG X would recommend,
checks AWS really changed back, applies the inverse, and checks the four locks. **It has not been run against a real
AWS account.** The first real run should be the kit's read-only phase, then the remediation phase in the same sandbox.

- DynamoDB limits capacity decreases per day, so the inverse of a capacity increase can be refused by AWS.
- Lambda code is fetched from the presigned URL that `GetFunction` returns for the earlier version (HTTPS only).
- The actuator waits up to about 2 minutes for a Lambda update and 5 minutes for a table update before returning;
  verification then judges recovery from metrics, as in the simulator.
