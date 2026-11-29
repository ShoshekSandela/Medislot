#!/usr/bin/env bash
# Clears a MediSlot monitoring stack stuck in a failed state (for example ROLLBACK_FAILED
# or DELETE_FAILED from an earlier missing-permission run), so the deploy step can recreate it.
#
# Only monitoring stacks are allowed. They hold alarms and a dashboard and no data, so
# deleting and recreating them is safe. Data stacks are never touched by this script.
set -euo pipefail

STACK_NAME="${1:?usage: recover-failed-stack.sh <stack-name>}"
REGION="${AWS_REGION:-ap-southeast-2}"
ROLE_ARN="${CFN_EXECUTION_ROLE_ARN:?CFN_EXECUTION_ROLE_ARN must be set}"

if [[ ! "$STACK_NAME" =~ ^medislot-monitoring-(dev|test|prod)$ ]]; then
  echo "Refusing to auto-recover '$STACK_NAME': only stateless monitoring stacks may be recovered here." >&2
  exit 1
fi

get_status() {
  aws cloudformation describe-stacks \
    --stack-name "$STACK_NAME" \
    --region "$REGION" \
    --query 'Stacks[0].StackStatus' \
    --output text 2>/dev/null || echo "NONE"
}

show_failed_resources() {
  aws cloudformation list-stack-resources \
    --stack-name "$STACK_NAME" \
    --region "$REGION" \
    --query "StackResourceSummaries[?ends_with(ResourceStatus, 'FAILED')].[LogicalResourceId,ResourceStatus,ResourceStatusReason]" \
    --output table 2>/dev/null || true
}

STATUS="$(get_status)"
echo "Current status of $STACK_NAME: $STATUS"

case "$STATUS" in
  NONE|CREATE_COMPLETE|UPDATE_COMPLETE)
    echo "Nothing to recover."
    exit 0
    ;;
  DELETE_IN_PROGRESS)
    echo "Delete already running, waiting for it to finish..."
    ;;
  *_IN_PROGRESS)
    echo "ERROR: $STATUS is still running. Wait for it to finish, then re-run." >&2
    exit 1
    ;;
  *)
    echo "Deleting failed stack $STACK_NAME using the CloudFormation execution role..."
    aws cloudformation delete-stack \
      --stack-name "$STACK_NAME" \
      --role-arn "$ROLE_ARN" \
      --region "$REGION"
    ;;
esac

if aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME" --region "$REGION"; then
  echo "SUCCESS: $STACK_NAME deleted. The deploy step will recreate it."
  exit 0
fi

echo "ERROR: $STACK_NAME did not delete. Failed resources:" >&2
show_failed_resources
exit 1
