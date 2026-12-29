# MediSlot Deployment Runbook

Zero-to-running instructions for a fresh AWS account. Follow the steps in order.
Every stack update goes through GitHub Actions and CloudFormation Change Sets — no manual console changes after Milestone 2.

---

## Prerequisites

| Requirement | Notes |
|---|---|
| AWS account | Free tier eligible; account must be less than 12 months old for RDS/EC2 free tier |
| AWS CLI ≥ 2.x | Configured with an administrator identity for the one-time bootstrap only |
| GitHub repository | Fork or clone of this repository |
| GitHub OIDC provider | Must be configured in IAM before the pipeline runs (see Step 1) |

---

## Step 1 — One-time bootstrap (run once, as administrator)

### 1a. Configure the GitHub OIDC trust in IAM

```bash
# Create the OIDC provider for GitHub Actions (only needed once per AWS account)
aws iam create-open-id-connect-provider \
  --url https://token.actions.githubusercontent.com \
  --client-id-list sts.amazonaws.com \
  --thumbprint-list 6938fd4d98bab03faadb97b34396831e3780aea1
```

### 1b. Deploy the bootstrap stack (IAM roles + policies for CloudFormation and GitHub Actions)

```bash
export AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
export AWS_REGION=ap-southeast-2

bash scripts/bootstrap-cloudformation-execution-role.sh
```

This creates:
- `medislot-cloudformation-execution-role` — assumed by CloudFormation during stack updates
- `MediSlot-GitHubActions-Role` — assumed by GitHub Actions via OIDC

### 1c. Provision the JWT signing secret in SSM Parameter Store

```bash
# Generate a 48-character random secret and store it as a SecureString.
# This must be done before the application stack deploys.
JWT_SECRET=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))")
aws ssm put-parameter \
  --name /medislot/dev/jwt/signing-secret \
  --value "$JWT_SECRET" \
  --type SecureString \
  --description "MediSlot JWT signing secret — dev" \
  --region "$AWS_REGION"

# Confirm it was stored
aws ssm get-parameter --name /medislot/dev/jwt/signing-secret --with-decryption \
  --query 'Parameter.Name' --output text
```

**Never commit the secret value. It lives only in SSM.**

---

## Step 2 — Configure GitHub repository secrets

In the GitHub repository → Settings → Secrets and variables → Actions, add:

| Secret name | Value |
|---|---|
| `AWS_ROLE_ARN` | `arn:aws:iam::<ACCOUNT_ID>:role/MediSlot-GitHubActions-Role` |
| `AWS_REGION` | `ap-southeast-2` |
| `LAMBDA_CODE_BUCKET` | Name of the S3 bucket for Lambda packages (created in Step 3) |

The pipeline reads `AWS_ROLE_ARN` to assume the GitHub Actions role via OIDC. No long-lived access keys are stored.

---

## Step 3 — Create the Lambda code S3 bucket (once, before first pipeline run)

```bash
export BUCKET_NAME="medislot-dev-lambda-packages-${AWS_ACCOUNT_ID}"
aws s3 mb "s3://${BUCKET_NAME}" --region "$AWS_REGION"
aws s3api put-bucket-versioning \
  --bucket "$BUCKET_NAME" \
  --versioning-configuration Status=Enabled

echo "Add LAMBDA_CODE_BUCKET=$BUCKET_NAME to GitHub secrets"
```

---

## Step 4 — Run the pipeline (deploys all stacks in order)

Push to `master` via a pull request with at least one peer approval and green CI. The pipeline runs these jobs in order:

```
test-lambdas
  → deploy-messaging   (SNS topics, SQS queues, EventBridge rules)
  → deploy-network     (VPC, subnets, security groups, VPC endpoints)
  → deploy-data        (RDS MySQL, DynamoDB tables, S3 bucket)
  → deploy-iam         (Lambda execution roles)
  → deploy-application (Lambdas, API Gateway, Step Functions, Scheduler schedules)
  → deploy-frontend    (EC2 Flask dashboard)
  → deploy-monitoring  (CloudWatch dashboard and alarms)
```

Each job uses a CloudFormation Change Set — no stack is ever updated directly.

---

## Step 5 — Seed SSM configuration parameters

After the first successful pipeline run, seed the business-rule parameters. The application reads these when `USE_SSM_SETTINGS=1`:

```bash
for name_value in \
  "/medislot/dev/reschedule/cutoff-hours:6" \
  "/medislot/dev/waitlist/max-active:5" \
  "/medislot/dev/waitlist/hold-seconds:900" \
  "/medislot/dev/no-show/grace-minutes:30"
do
  NAME="${name_value%%:*}"
  VALUE="${name_value##*:}"
  aws ssm put-parameter \
    --name "$NAME" \
    --value "$VALUE" \
    --type String \
    --overwrite \
    --region "$AWS_REGION"
done
echo "SSM parameters seeded"
```

The refund tiers parameter is managed by the application stack CloudFormation template and does not need to be seeded manually.

---

## Step 6 — Initialise the database schema

After the application stack is deployed, run the schema initialisation endpoint once:

```bash
export API_BASE_URL=$(aws cloudformation describe-stacks \
  --stack-name medislot-application-dev \
  --query "Stacks[0].Outputs[?OutputKey=='ApiBaseUrl'].OutputValue" \
  --output text)

export DB_INIT_TOKEN="<set DB_INIT_TOKEN env var on the authentication Lambda first>"

curl -s -X POST "${API_BASE_URL}/auth/init-db" \
  -H "x-db-init-token: ${DB_INIT_TOKEN}" \
  -H "Content-Type: application/json" | python3 -m json.tool
```

After confirming the schema is created, **remove** the `DB_INIT_TOKEN` environment variable from the Lambda to disable the endpoint.

Apply any pending database migrations in order:

```bash
ls database/migrations/*.sql | sort | while read f; do
  echo "Applying $f"
  # Connect via a bastion or AWS Systems Manager Session Manager
done
```

---

## Step 7 — Subscribe to alarm notifications (SNS)

Redeploy the monitoring stack with your operator email address so CloudWatch alarms and AWS Budgets alerts are delivered to your inbox:

```bash
aws cloudformation deploy \
  --stack-name medislot-monitoring-dev \
  --template-file cloudformation/monitoring-stack.yaml \
  --parameter-overrides \
      Environment=dev \
      AlarmTopicArn=<alarms-topic-arn-from-messaging-stack> \
      AlarmNotificationEmail=your-email@example.com \
  --no-fail-on-empty-changeset \
  --region "$AWS_REGION"
```

AWS will send a "Confirm subscription" email. Click the link before testing alarms.

---

## Step 8 — Smoke checks after deployment

```bash
# 1. All stacks must be CREATE_COMPLETE or UPDATE_COMPLETE
for stack in messaging network data iam application frontend monitoring; do
  aws cloudformation describe-stacks \
    --stack-name "medislot-${stack}-dev" \
    --query "Stacks[0].StackStatus" --output text
done

# 2. EventBridge rule targets the waitlist queue
aws events list-targets-by-rule --rule medislot-dev-seat-freed \
  --query 'Targets[0].Arn' --output text

# 3. Scheduler schedules exist and are enabled
for sched in hold-expiry reminders no-show; do
  aws scheduler get-schedule --name "medislot-dev-${sched}" \
    --query 'State' --output text
done

# 4. Dashboard is visible
echo "Open: https://${AWS_REGION}.console.aws.amazon.com/cloudwatch/home#dashboards:name=medislot-operations-dev"

# 5. Register a doctor and patient, then test token rejection
curl -s -X POST "${API_BASE_URL}/auth/login" \
  -H "Content-Type: application/json" \
  -d '{"email":"nonexistent@test.com","password":"wrong"}' | python3 -m json.tool
# Expect: 401 {"message": "Invalid email or password"}
```

---

## Teardown

Delete stacks in reverse order. The data stack requires a final RDS snapshot.

```bash
for stack in monitoring frontend application iam data network messaging; do
  aws cloudformation delete-stack \
    --stack-name "medislot-${stack}-dev" \
    --region "$AWS_REGION"
  aws cloudformation wait stack-delete-complete \
    --stack-name "medislot-${stack}-dev" \
    --region "$AWS_REGION"
  echo "Deleted medislot-${stack}-dev"
done

# Remove the Lambda code bucket
aws s3 rm "s3://${BUCKET_NAME}" --recursive
aws s3 rb "s3://${BUCKET_NAME}"

# Remove SSM parameters
aws ssm delete-parameters --names \
  /medislot/dev/jwt/signing-secret \
  /medislot/dev/reschedule/cutoff-hours \
  /medislot/dev/waitlist/max-active \
  /medislot/dev/waitlist/hold-seconds \
  /medislot/dev/no-show/grace-minutes

# Verify no MediSlot resources remain
aws resourcegroupstaggingapi get-resources \
  --tag-filters Key=Project,Values=MediSlot \
  --query 'ResourceTagMappingList[].ResourceARN'
```
