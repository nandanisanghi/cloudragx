# Live AWS test kit

> First time? Follow [docs/live-aws-runbook.md](../../docs/live-aws-runbook.md): account and IAM setup, read-only
> monitoring, approved fixes and the final demonstration, in order.

This kit tests CloudRAG X's **read-only AWS connector on a real account** for the first time. So far it has only
been run against moto, which mocks the AWS APIs. The kit deploys a small test application into a **sandbox** account,
sends it steady traffic, injects four known faults one at a time, and writes down the ground truth. CloudRAG X watches
the account through its own read-only identity; `score_live.py` then scores its incidents against that ground truth.

```
HTTP API (crx-live-http) -> crx-live-api (Lambda) -> crx-live-orders (DynamoDB)
                                   |
                                   v
                          crx-live-events (SQS) -> crx-live-worker (Lambda) -> crx-live-orders
```

| fault | what the kit does | root CloudRAG X should name | correct fix in its catalog |
|---|---|---|---|
| `bad-deploy` | deploys an API release that fails about 40 % of requests | `crx-live-api` | `rollback_deployment` |
| `slow-config` | adds `SLOW_MS=2500` to the API's configuration | `crx-live-api` | `rollback_config` |
| `ddb-throttle` | cuts the table's write capacity from 10 to 1 | `crx-live-orders` | `rollback_config` or `scale_service` |
| `consumer-stop` | disables the worker's SQS event source mapping | `crx-live-worker` | `rollback_config` (re-enables the mapping) |

What this measures: detection delay, root-cause top-1/top-3, fault class, whether the top recommendation is a correct
fix, and false alarms. By default CloudRAG X only **recommends** on an observed AWS environment. The kit restores each
fault itself after 15 minutes.

**Optional second phase: approved fixes.** `deploy` publishes a known-good Lambda version and tags the kit's
resources `cloudragx:remediate=true`. With a third identity holding only
[cloudragx-remediation-policy.json](cloudragx-remediation-policy.json) (write access to `crx-live-*` only),
`CLOUDRAGX_ALLOW_REAL_ACTIONS=true`, and the environment switched to mutable, a human can approve CloudRAG X's fix
and it is applied, verified and, if verification fails, rolled back. See [docs/aws-remediation.md](../../docs/aws-remediation.md).
Run the read-only phase first.

## Safety and cost

- **Use a sandbox account, not production.** The kit only touches resources in its own stack (`crx-live-app`), and
  every command that changes AWS needs `--yes` and first prints the account and region.
- Use **two identities**. A deploy profile (yours, with rights to create the stack) runs `kit.py`. A separate
  **read-only** identity, holding only [cloudragx-readonly-policy.json](cloudragx-readonly-policy.json), is what
  CloudRAG X uses. Never give CloudRAG X the deploy profile.
- Set up an **AWS Budgets alert** (for example $10) before you start.
- **Rough cost estimate (not a quote, check Billing afterwards):** at 2 requests/s for ~10 hours, about 72,000 API
  calls, 144,000 Lambda invocations, 144,000 DynamoDB writes and 72,000 SQS messages, plus CloudWatch `GetMetricData`
  for about 15 metrics a minute. In an account still in the free tier, most of this is covered. Outside it, the run
  should come to a few US dollars. The table is provisioned at 5 RCU / 10 WCU. Everything is removed with `teardown`.
- If `protocol` is stopped with Ctrl-C, it restores the fault in progress. If the process is killed hard, run
  `restore <fault>` yourself; the last `inject` line in `ground_truth.jsonl` tells you which.
- DynamoDB limits how often capacity can be *decreased* per day, which caps `ddb-throttle` repetitions (2 per day is
  fine).

## Steps

Run the commands from `backend/`, which has boto3 (`uv sync --extra aws --extra llm`). On Windows machines where
Application Control blocks the `.exe` launchers, use `uv run python -m ...` as below.

1. **Read-only identity for CloudRAG X.** In the IAM console, create a user or role with exactly
   `cloudragx-readonly-policy.json`, then configure it locally yourself (`aws configure --profile cloudragx-readonly`,
   or SSO). Type the keys yourself; nothing in this kit asks for them.
2. **Check the template** (free, read-only):
   `uv run python ../deploy/aws-live/kit.py --profile <deploy-profile> --region us-east-1 validate`
3. **Deploy** (about 2 minutes):
   `uv run python ../deploy/aws-live/kit.py --profile <deploy-profile> --region us-east-1 --yes deploy`
4. **Start traffic** in its own terminal and leave it running for the whole test:
   `uv run python ../deploy/aws-live/kit.py --profile <deploy-profile> --region us-east-1 traffic --rps 2 --minutes 720`
5. **Wait about 2 hours.** CloudRAG X backfills 3 hours of CloudWatch history when it connects, and its detectors need
   a normal baseline.
6. **Start CloudRAG X and connect the account:** `uv run python -m cloudragx.cli serve --port 8000`, then
   **Settings → Connect an AWS account** with region `us-east-1` and profile `cloudragx-readonly`. Note the
   environment id. Check on the Digital Twin page that the five resources and their edges appear (the graph
   above). Ignore any other resources from the same region.
7. **Run the protocol** (about 6.5 hours: a 30-minute fault-free control window, then 8 faults, each on for
   15 minutes with 30 minutes to recover between them, in a seeded random order):
   `uv run python ../deploy/aws-live/kit.py --profile <deploy-profile> --region us-east-1 --yes protocol --reps 2`
   (`protocol --dry-run` prints the order without touching AWS.)
8. **Score** after the last fault has had 15 minutes to clear. Set `CLOUDRAGX_EMAIL` / `CLOUDRAGX_PASSWORD` (your
   local CloudRAG X login) or `CLOUDRAGX_TOKEN`, then:
   `uv run python ../deploy/aws-live/score_live.py --env-id <id> --ground-truth ground_truth.jsonl --out live-results`
9. **Clean up:** stop traffic, then
   `uv run python ../deploy/aws-live/kit.py --profile <deploy-profile> --region us-east-1 --yes teardown`,
   and delete the read-only IAM identity if you no longer need it.

## What to expect (written before any live run)

These are predictions from reading the connector, so the live run can confirm or refute them:

- **Detection takes about 4–6 minutes.** CloudWatch publishes 1-minute data with a 1–3 minute lag, and the detectors
  need 3 consecutive minutes.
- **`bad-deploy` should be the easiest.** The new code hash shows up as a deploy change on `crx-live-api` at the next
  discovery poll.
- **`slow-config` is visible as a change only because it adds a new variable.** The connector tracks Lambda
  environment variable *names*, not values, so changing an existing value would leave no change event.
- **`ddb-throttle`:** `UpdateTable` reaches CloudRAG X only through CloudTrail, which can lag by up to ~15 minutes, so
  the diagnosis may run without it. DynamoDB has no per-table latency metric, so the evidence is throttles and
  consumed capacity.
- **`consumer-stop`:** the connector records each event source mapping's state in the worker's configuration, so
  disabling it shows up as a config change on `crx-live-worker` at the next discovery. The symptom (`queue_depth`)
  still sits on the queue, so CloudRAG X may name `crx-live-events` instead.

## Tests

`backend/tests/test_aws_live_kit.py` runs the kit against moto. It deploys the template through moto's
CloudFormation (the HTTP API and Lambda tags are created by direct calls, because moto's CloudFormation skips them).
It then checks that the connector sees exactly the intended graph, that each fault changes the intended setting and
nothing else, that restore undoes it, that deploy and config faults appear as change events, and that the scorer
works. This shows the kit and connector agree with each other on moto. It does not show that the template deploys on
real AWS: run `validate` and `deploy` for that.
