#!/usr/bin/env bash
set -euo pipefail

EXPECTED_ACCOUNT="292341339141"
REGION="ap-southeast-2"
ROLE_NAME="MediSlot-GitHubActions-Role"
POLICY_NAME="MediSlot-CloudWatch-Alarms"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
POLICY_FILE="$SCRIPT_DIR/../iam/cloudwatch-alarm-policy.json"

ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
if [[ "$ACCOUNT" != "$EXPECTED_ACCOUNT" ]]; then
  echo "Wrong AWS account: expected $EXPECTED_ACCOUNT, got $ACCOUNT" >&2
  exit 1
fi

echo "Applying CloudWatch alarm permissions to $ROLE_NAME..."
aws iam put-role-policy \
  --role-name "$ROLE_NAME" \
  --policy-name "$POLICY_NAME" \
  --policy-document "file://$POLICY_FILE"

echo "Verifying PutMetricAlarm on the failed notification DLQ alarm..."
DECISION="$(aws iam simulate-principal-policy \
  --policy-source-arn "arn:aws:iam::$EXPECTED_ACCOUNT:role/$ROLE_NAME" \
  --action-names cloudwatch:PutMetricAlarm \
  --resource-arns "arn:aws:cloudwatch:$REGION:$EXPECTED_ACCOUNT:alarm:medislot-dev-dlq-notifications" \
  --region "$REGION" \
  --query 'EvaluationResults[0].EvalDecision' \
  --output text)"

echo "Simulation result: $DECISION"
if [[ "$DECISION" != "allowed" ]]; then
  echo "Not fixed yet. Check permissions boundary, Organizations SCP, and explicit denies." >&2
  exit 2
fi
echo "SUCCESS: PutMetricAlarm is allowed. Retry the monitoring stack deployment."
