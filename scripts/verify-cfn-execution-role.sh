#!/usr/bin/env bash
# Preflight for the deploy pipeline.
#
# Every `aws cloudformation deploy` in .github/workflows/deploy.yaml runs as the
# CloudFormation execution role. If a template adds a new resource type and nobody
# updates the role, the failure otherwise shows up halfway through a deploy, leaving
# stacks in ROLLBACK_FAILED. This asks IAM directly whether the role allows the
# representative calls each stack makes, and fails the pipeline before any stack is touched.
set -euo pipefail

REGION="${AWS_REGION:-ap-southeast-2}"
ACCOUNT="${AWS_ACCOUNT_ID:-781367205551}"
ENV_NAME="dev"
ROLE_ARN="${CFN_EXECUTION_ROLE_ARN:-arn:aws:iam::${ACCOUNT}:role/medislot-cloudformation-execution-role}"

CALLER_ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
if [[ "$CALLER_ACCOUNT" != "$ACCOUNT" ]]; then
  echo "ERROR: expected account $ACCOUNT, got $CALLER_ACCOUNT" >&2
  exit 1
fi

# Format: action|resource ARN. Resources use the exact names the templates generate for $ENV_NAME.
CHECKS=(
  "ec2:CreateVpc|*"
  "ec2:CreateVpcEndpoint|*"
  "ec2:RunInstances|*"
  "rds:CreateDBInstance|arn:aws:rds:${REGION}:${ACCOUNT}:db:medislot-${ENV_NAME}-mysql"
  "rds:CreateDBSubnetGroup|arn:aws:rds:${REGION}:${ACCOUNT}:subgrp:medislot-${ENV_NAME}-subnets"
  "dynamodb:CreateTable|arn:aws:dynamodb:${REGION}:${ACCOUNT}:table/medislot-${ENV_NAME}-slots"
  "s3:CreateBucket|arn:aws:s3:::medislot-data-${ENV_NAME}-applicationfilesbucket-example"
  "secretsmanager:CreateSecret|arn:aws:secretsmanager:${REGION}:${ACCOUNT}:secret:medislot/${ENV_NAME}/frontend-secret-key-example"
  "secretsmanager:CreateSecret|arn:aws:secretsmanager:${REGION}:${ACCOUNT}:secret:rds!db-example"
  # Temporary migration-only access: CloudFormation must retire the old alarm CMK.
  "kms:DescribeKey|arn:aws:kms:${REGION}:${ACCOUNT}:key/434b60ab-995c-4065-852d-9d944bf7811b"
  "kms:ScheduleKeyDeletion|arn:aws:kms:${REGION}:${ACCOUNT}:key/434b60ab-995c-4065-852d-9d944bf7811b"
  "kms:DeleteAlias|arn:aws:kms:${REGION}:${ACCOUNT}:key/434b60ab-995c-4065-852d-9d944bf7811b"
  "kms:DeleteAlias|arn:aws:kms:${REGION}:${ACCOUNT}:alias/medislot-dev-alarms"
  "lambda:CreateFunction|arn:aws:lambda:${REGION}:${ACCOUNT}:function:medislot-${ENV_NAME}-appointment"
  "lambda:CreateEventSourceMapping|*"
  "apigateway:POST|arn:aws:apigateway:${REGION}::/restapis"
  "states:CreateStateMachine|arn:aws:states:${REGION}:${ACCOUNT}:stateMachine:medislot-${ENV_NAME}-reschedule-saga"
  "events:PutRule|arn:aws:events:${REGION}:${ACCOUNT}:rule/medislot-${ENV_NAME}-notification-events"
  "scheduler:CreateSchedule|arn:aws:scheduler:${REGION}:${ACCOUNT}:schedule/default/medislot-${ENV_NAME}-reminders"
  "sns:CreateTopic|arn:aws:sns:${REGION}:${ACCOUNT}:medislot-${ENV_NAME}-alarms"
  "sqs:CreateQueue|arn:aws:sqs:${REGION}:${ACCOUNT}:medislot-${ENV_NAME}-notifications-dlq"
  "ssm:PutParameter|arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/medislot/${ENV_NAME}/refund/tiers"
  "logs:CreateLogGroup|arn:aws:logs:${REGION}:${ACCOUNT}:log-group:/aws/apigateway/medislot-${ENV_NAME}"
  "cloudwatch:PutMetricAlarm|arn:aws:cloudwatch:${REGION}:${ACCOUNT}:alarm:medislot-${ENV_NAME}-dlq-notifications"
  "cloudwatch:PutDashboard|arn:aws:cloudwatch::${ACCOUNT}:dashboard/medislot-operations-${ENV_NAME}"
  "iam:CreateRole|arn:aws:iam::${ACCOUNT}:role/medislot-${ENV_NAME}-preflight-example"
  "iam:CreateInstanceProfile|arn:aws:iam::${ACCOUNT}:instance-profile/medislot-${ENV_NAME}-preflight-example"
)

echo "Checking ${#CHECKS[@]} representative calls against $ROLE_ARN"
FAILED=0
for check in "${CHECKS[@]}"; do
  action="${check%%|*}"
  resource="${check#*|}"
  decision="$(aws iam simulate-principal-policy \
    --policy-source-arn "$ROLE_ARN" \
    --action-names "$action" \
    --resource-arns "$resource" \
    --region "$REGION" \
    --query 'EvaluationResults[0].EvalDecision' \
    --output text)"
  if [[ "$decision" == "allowed" ]]; then
    echo "  ok      $action  ($resource)"
  else
    echo "  DENIED  $action  ($resource) -> $decision" >&2
    FAILED=1
  fi
done

if [[ "$FAILED" -ne 0 ]]; then
  cat >&2 << 'MSG'

ERROR: The CloudFormation execution role is missing permissions the templates need.
The execution role must have the temporary permissions to retire the existing alarm KMS key.
Update cloudformation/deployment-execution-role-stack.json, then re-run the one-time bootstrap script:
  bash scripts/bootstrap-cloudformation-execution-role.sh
MSG
  exit 1
fi

echo "SUCCESS: CloudFormation execution role covers all checked calls."
