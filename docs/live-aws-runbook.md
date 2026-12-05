# Live AWS runbook: connect, monitor, fix with approval, demonstrate

This is the step-by-step order for running CloudRAG X against a real AWS account for the first time. It uses the test
application in [deploy/aws-live](../deploy/aws-live/README.md). Every command is PowerShell, run from the project root
(`cloudragx-main`). Steps marked **you** need your AWS login or keys: never paste keys into a chat, a file in this
project, or the CloudRAG X UI. They live only in `%USERPROFILE%\.aws\credentials`.

Expected cost: a few US dollars at most for a full day (see the kit README). Delete everything at the end (Phase 5).

## Phase 1: AWS account connection

**1.1 Account (you).** Use a separate sandbox account, not one that runs anything real. Turn on MFA for the root user.
In Billing → Budgets, create a monthly cost budget of $10 with an email alert.

**1.2 Three IAM users (you, in the IAM console).** Each is a separate identity with one job.

| User | Permissions | Used by |
|---|---|---|
| `crx-deploy` | `AdministratorAccess` (sandbox only: it creates the test stack and its IAM role) | `kit.py` only |
| `cloudragx-readonly` | inline policy = [cloudragx-readonly-policy.json](../deploy/aws-live/cloudragx-readonly-policy.json) | CloudRAG X watching |
| `cloudragx-actions` | inline policy = [cloudragx-remediation-policy.json](../deploy/aws-live/cloudragx-remediation-policy.json) | CloudRAG X applying approved fixes (Phase 3 only) |

For each: IAM → Users → Create user (no console access) → Add permissions → for the two CloudRAG X users choose
"Create inline policy" → JSON → paste the file's contents. Then Security credentials → Create access key → "Command
Line Interface". Keep the window open for the next step.

**1.3 Store the keys on this laptop (you).** In your own terminal, once per user; it asks for the key, the secret,
the region (`us-east-1`) and output (`json`):

```powershell
aws configure --profile crx-deploy
```

```powershell
aws configure --profile cloudragx-readonly
```

```powershell
aws configure --profile cloudragx-actions
```

**1.4 Check (safe to let Claude run).** Each prints the account and user name, nothing secret:

```powershell
aws sts get-caller-identity --profile cloudragx-readonly
```

**1.5 Deploy the test application.** Validate first (free), then create the stack (about 2 minutes):

```powershell
uv run --directory backend python ../deploy/aws-live/kit.py --profile crx-deploy validate
```

```powershell
uv run --directory backend python ../deploy/aws-live/kit.py --profile crx-deploy --yes deploy
```

`deploy` also tags the resources `cloudragx:remediate=true` and publishes a known-good Lambda version, which the
Lambda rollback in Phase 3 restores.

**1.6 Read-only connection.** Restart the API so it has the latest code, sign in, open **Settings → Connect an AWS
account**, enter region `us-east-1` and profile `cloudragx-readonly`, press **Connect**. The new environment becomes
the selected one in the top bar.

## Phase 2: live monitoring

**2.1 Traffic.** In a second terminal, keep steady traffic running (Ctrl-C to stop):

```powershell
uv run --directory backend python ../deploy/aws-live/kit.py --profile crx-deploy traffic --rps 2 --minutes 240
```

**2.2 What to check.**

- **Digital Twin:** five nodes, `crx-live-http → crx-live-api → crx-live-orders`, `crx-live-api → crx-live-events`,
  `crx-live-worker → crx-live-events / crx-live-orders`.
- **Signals:** after 5–10 minutes (CloudWatch publishes per minute, with a delay), request rate, errors, duration,
  queue depth and DynamoDB capacity appear.
- **Settings:** the CloudWatch cost estimate, and no "Last collection error".
- **Ask:** with the AWS environment selected, "abhi kya toot raha hai?" should say nothing is open.
- Let it run **30 minutes with no fault**. Any incident now is a false alarm: note it.

The kit has Lambda, DynamoDB and SQS. ECS is monitored too, but the kit does not create an ECS service (Fargate costs
more); point CloudRAG X at an account that already has one to watch ECS.

**2.3 First live incident (still read-only).**

```powershell
uv run --directory backend python ../deploy/aws-live/kit.py --profile crx-deploy --yes inject bad-deploy
```

Within about 5–10 minutes an incident should open on `crx-live-api` with a deploy change as evidence and
`rollback_deployment` as the recommendation. Because the environment is still read-only, the fix is only recommended.
Undo it yourself:

```powershell
uv run --directory backend python ../deploy/aws-live/kit.py --profile crx-deploy --yes restore bad-deploy
```

## Phase 3: remediation with approval

**3.1 Server switch.** Add this line to `backend/.env` (create the file if needed) and restart the API:

```
CLOUDRAGX_ALLOW_REAL_ACTIONS=true
```

**3.2 Environment switch.** Settings → **Approved fixes on AWS** → profile `cloudragx-actions` → **Enable approved
fixes**. The badge turns to "fixes ON". "Turn off (read-only)" undoes it at any time.

**3.3 One fault at a time.** For each fault: inject, wait for the incident, approve, watch recovery.

| Fault | Inject | CloudRAG X's fix after you approve | Recovery check |
|---|---|---|---|
| Bad release | `inject bad-deploy` | Lambda code back to the published good version | error rate back to baseline |
| Slow config | `inject slow-config` | Lambda configuration back to the good version (removes `SLOW_MS`) | duration back to baseline |
| DynamoDB throttling | `inject ddb-throttle` | write capacity 1 → 10 | throttles stop |
| Stopped consumer | `inject consumer-stop` | SQS event source mapping re-enabled | queue depth falls |

The inject command is the same as in 2.3 with the fault's name. Approve from the yellow **"Fix waiting for your
approval"** bar on the Ask page, or on the Actions page. The incident moves to EXECUTING, then VERIFYING, then
RESOLVED. If verification fails, CloudRAG X applies the fix's inverse and marks it ROLLED_BACK.

After each fault, if CloudRAG X did not fix it, restore it yourself (`restore <fault>`). DynamoDB allows only a few
capacity decreases per day, so run `ddb-throttle` at most twice a day.

## Phase 4: final demonstration

With traffic running and approved fixes on:

1. Show the healthy twin and Signals.
2. `inject bad-deploy` (or `slow-config`).
3. On Ask: "abhi kya toot raha hai?", then "ye kyun hua aur fix kya hai?". The answer names `crx-live-api`, the
   deploy change, and `rollback_deployment`, each with a link to its evidence.
4. Press **Approve** on the yellow bar.
5. Watch the incident page go EXECUTING → VERIFYING → RESOLVED, and the error rate fall on Signals.
6. Show the audit log (Settings) with your approval and the execution.

Record the screen; it is the evidence for the paper's live case study. For the scored run use
`kit.py protocol` and `score_live.py` as in the kit README.

## Phase 5: clean up

```powershell
uv run --directory backend python ../deploy/aws-live/kit.py --profile crx-deploy --yes teardown
```

Then in IAM delete the three users' access keys (or the users), and remove `CLOUDRAGX_ALLOW_REAL_ACTIONS=true` from
`backend/.env`.
