# Cost Review

## AWS Budgets configuration

A monthly cost budget is defined in `cloudformation/monitoring-stack.yaml` as `MediSlotMonthlyBudget`.

| Setting | Value |
|---|---|
| Budget name | `medislot-dev-monthly-budget` |
| Budget type | COST (actual spend) |
| Time unit | MONTHLY |
| Ceiling | $10 USD |
| Alert 1 | 80% of monthly ceiling — SNS delivery to `medislot-dev-alarms` topic |
| Alert 2 | 100% of monthly ceiling — SNS delivery to `medislot-dev-alarms` topic |
| Cost filter | Tag `Project=MediSlot` |

The `Project=MediSlot` tag is applied to every resource in every CloudFormation stack. This allows the Cost Explorer tag filter to isolate MediSlot spend from any other resources in the account.

---

## Resource-by-resource cost breakdown

Figures are based on the AWS Free Tier limits and the ap-southeast-2 (Sydney) pricing page as of November 2026. Items marked **Free tier** are $0 for the first 12 months on a new account.

### Compute

| Resource | Configuration | Monthly cost |
|---|---|---|
| EC2 `t3.micro` (web app) | 1 instance, ~730 hrs/month | **Free tier** (750 hrs/month included) |
| Lambda | All functions combined; ~1 M invocations/month at development volume | **Free tier** (1 M invocations + 400,000 GB-s included) |

### Database

| Resource | Configuration | Monthly cost |
|---|---|---|
| RDS MySQL `db.t3.micro` | Single-AZ, 20 GB gp3, automated backups 1-day retention | **Free tier** (750 hrs/month + 20 GB storage included) |
| DynamoDB | PAY_PER_REQUEST; ~100 K WCU + 500 K RCU/month at development volume | **Free tier** (25 WCU + 25 RCU/month on-demand free; development volume stays within this) |

### Storage

| Resource | Configuration | Monthly cost |
|---|---|---|
| S3 (Lambda packages + profile photos + frontend zip) | < 1 GB | **Free tier** (5 GB included) |
| RDS automated backup storage | Retained for 1 day | **Free tier** (included with RDS instance) |

### Messaging and eventing

| Resource | Configuration | Monthly cost |
|---|---|---|
| SNS (3 topics) | < 10 K notifications/month | **Free tier** (1 M notifications included) |
| SQS (2 queues + 2 DLQs) | < 100 K requests/month | **Free tier** (1 M requests included) |
| EventBridge | < 100 K events/month on default bus | **Free tier** (custom events on default bus are free) |
| EventBridge Scheduler | 3 schedules, ~100 K invocations/month | **Free tier** (1 M invocations included) |
| Step Functions Standard | < 10 K state transitions/month | **Free tier** (4,000 state transitions included per month) |

### Networking — VPC interface endpoints (largest non-free-tier cost)

Each VPC interface endpoint costs $0.013 per AZ per hour (Sydney) = ~$9.50/month per endpoint in one AZ.

| Endpoint | Purpose |
|---|---|
| `com.amazonaws.ap-southeast-2.secretsmanager` | Lambda → Secrets Manager |
| `com.amazonaws.ap-southeast-2.ssm` | Lambda → SSM Parameter Store |
| `com.amazonaws.ap-southeast-2.sqs` | Lambda → SQS |
| `com.amazonaws.ap-southeast-2.sns` | Notification Lambda → SNS |
| `com.amazonaws.ap-southeast-2.states` | Appointment Lambda → Step Functions |
| `com.amazonaws.ap-southeast-2.scheduler` | Scheduler invocations |

Estimated endpoint cost: **6 endpoints × $9.50 = ~$57/month** if all endpoints are deployed as interface endpoints. However, the network stack can be reviewed to determine which services actually require interface endpoints versus gateway endpoints (which are free). S3 and DynamoDB use gateway endpoints and are free. The remaining endpoints are the primary cost driver.

> **Recommendation:** During development with a single developer and low traffic, reduce costs by temporarily removing interface endpoints and relying on public internet routing (not recommended for production), or by consolidating to fewer endpoints. For the submission environment the endpoints are retained as specified.

### Observability

| Resource | Configuration | Monthly cost |
|---|---|---|
| CloudWatch Logs | Lambda + API Gateway logs; < 1 GB/month | **Free tier** (5 GB ingestion + 5 GB storage included) |
| CloudWatch custom metrics | `MediSlot/Bookings` namespace; ~15 metrics | ~$0.30/month ($0.02 per custom metric after 10 free) |
| CloudWatch alarms | 8 alarms | ~$0.80/month ($0.10 per alarm after 10 free; first 10 are free) |
| X-Ray | Not used in this project (intentional; see `docs/OBSERVABILITY.md`) | $0 |

### AWS Budgets

| Resource | Monthly cost |
|---|---|
| 1 budget with 2 alert thresholds | **Free** (first 2 budgets per account are free) |

---

## Total estimated monthly cost

| Category | Estimated cost |
|---|---|
| EC2, Lambda, RDS, DynamoDB, S3, SNS, SQS, EventBridge, Step Functions | **$0** (free tier) |
| VPC interface endpoints (6, one AZ each) | **~$57** |
| CloudWatch custom metrics + alarms | **~$1.10** |
| **Total** | **~$58/month** |

The VPC endpoints are the dominant cost. This is expected and documented in the project brief. All other services operate within AWS Free Tier at development volume.

---

## Notes

- All figures are estimates. Actual billing data must be confirmed from the AWS Cost Explorer console after at least one week of running, filtered by the `Project=MediSlot` tag.
- The $10 monthly budget ceiling in AWS Budgets will fire at $8 (80%) and $10 (100%). Given the ~$58 endpoint estimate, the budget ceiling should be raised to at least $65 before running for a full month, or the number of VPC endpoints should be reduced.
- After evaluation is complete, all resources must be deleted following the teardown procedure in `docs/RUNBOOK.md`. Endpoints billing stops immediately on deletion.
