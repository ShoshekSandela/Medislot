#!/usr/bin/env bash
set -euo pipefail

REGION="${AWS_REGION:-ap-southeast-2}"
ACCOUNT="292341339141"
STACK_NAME="medislot-deployment-bootstrap"
EXPECTED_GITHUB_ROLE="MediSlot-GitHubActions-Role"
TEMPLATE="cloudformation/deployment-execution-role-stack.json"

command -v aws >/dev/null 2>&1 || { echo "ERROR: AWS CLI is required." >&2; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "ERROR: jq is required." >&2; exit 1; }
test -f "$TEMPLATE" || { echo "ERROR: Run this script from the MediSlot repository root." >&2; exit 1; }

CALLER_ARN="$(aws sts get-caller-identity --query Arn --output text --region "$REGION")"
CALLER_ACCOUNT="$(aws sts get-caller-identity --query Account --output text --region "$REGION")"
echo "Bootstrap caller: $CALLER_ARN"
[[ "$CALLER_ACCOUNT" == "$ACCOUNT" ]] || { echo "ERROR: Expected AWS account $ACCOUNT, got $CALLER_ACCOUNT." >&2; exit 1; }
case "$CALLER_ARN" in
  arn:aws:sts::${ACCOUNT}:assumed-role/${EXPECTED_GITHUB_ROLE}/*)
    echo "ERROR: The GitHub deployment role cannot bootstrap its own missing PassRole permission." >&2
    echo "Run this script with an authorized AWS administrator/operator identity. This is a code-driven bootstrap; no console policy editing is required." >&2
    exit 1
    ;;
esac

aws cloudformation validate-template \
  --template-body "file://$TEMPLATE" \
  --region "$REGION" >/dev/null

aws cloudformation deploy \
  --template-file "$TEMPLATE" \
  --stack-name "$STACK_NAME" \
  --region "$REGION" \
  --capabilities CAPABILITY_NAMED_IAM \
  --no-fail-on-empty-changeset

ROLE_ARN="$(aws cloudformation describe-stacks \
  --stack-name "$STACK_NAME" \
  --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='CloudFormationExecutionRoleArn'].OutputValue | [0]" \
  --output text)"
[[ -n "$ROLE_ARN" && "$ROLE_ARN" != "None" ]] || { echo "ERROR: CloudFormation execution role output was not found." >&2; exit 1; }

echo "SUCCESS: Bootstrap stack deployed."
echo "CloudFormation execution role: $ROLE_ARN"
echo "GitHub Actions can now pass this role only to cloudformation.amazonaws.com."
