#!/usr/bin/env bash
# ONE-TIME bootstrap. Run with an administrator identity, not the GitHub role
# (the GitHub role cannot grant itself permissions, by design).
#
# It creates the CloudFormation execution role and the GitHub Actions deploy permissions,
# both as code in cloudformation/deployment-execution-role-stack.json. Re-run it only
# when that template changes. Normal deployments never need it.
set -euo pipefail

REGION="${AWS_REGION:-ap-southeast-2}"
ACCOUNT="${AWS_ACCOUNT_ID:-781367205551}"
STACK_NAME="medislot-deployment-bootstrap"
GITHUB_ROLE="MediSlot-GitHubActions-Role"
TEMPLATE="cloudformation/deployment-execution-role-stack.json"
# Inline policies created by earlier hand-applied scripts. The managed policies in the
# template replace them, so they are removed once the new permissions are verified.
LEGACY_INLINE_POLICIES=("MediSlot-GitHubActions-RolePolicy" "MediSlot-CloudWatch-Alarms")

command -v aws >/dev/null 2>&1 || { echo "ERROR: AWS CLI is required." >&2; exit 1; }
command -v jq  >/dev/null 2>&1 || { echo "ERROR: jq is required." >&2; exit 1; }
test -f "$TEMPLATE" || { echo "ERROR: run this script from the MediSlot repository root." >&2; exit 1; }

CALLER_ARN="$(aws sts get-caller-identity --query Arn --output text --region "$REGION")"
CALLER_ACCOUNT="$(aws sts get-caller-identity --query Account --output text --region "$REGION")"
echo "Bootstrap caller: $CALLER_ARN"
[[ "$CALLER_ACCOUNT" == "$ACCOUNT" ]] || { echo "ERROR: expected account $ACCOUNT, got $CALLER_ACCOUNT." >&2; exit 1; }

case "$CALLER_ARN" in
  arn:aws:sts::${ACCOUNT}:assumed-role/${GITHUB_ROLE}/*)
    echo "ERROR: the GitHub deploy role cannot bootstrap itself. Use an administrator identity." >&2
    exit 1
    ;;
esac

aws cloudformation validate-template --template-body "file://$TEMPLATE" --region "$REGION" >/dev/null

echo "Deploying $STACK_NAME..."
aws cloudformation deploy \
  --template-file "$TEMPLATE" \
  --stack-name "$STACK_NAME" \
  --region "$REGION" \
  --capabilities CAPABILITY_NAMED_IAM \
  --no-fail-on-empty-changeset

echo "Verifying the execution role covers every MediSlot call..."
bash scripts/verify-cfn-execution-role.sh

echo "Removing legacy inline policies from $GITHUB_ROLE (now replaced by managed policies)..."
for policy in "${LEGACY_INLINE_POLICIES[@]}"; do
  if aws iam get-role-policy --role-name "$GITHUB_ROLE" --policy-name "$policy" >/dev/null 2>&1; then
    aws iam delete-role-policy --role-name "$GITHUB_ROLE" --policy-name "$policy"
    echo "  removed $policy"
  else
    echo "  $policy not present"
  fi
done

ROLE_ARN="$(aws cloudformation describe-stacks \
  --stack-name "$STACK_NAME" \
  --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='CloudFormationExecutionRoleArn'].OutputValue | [0]" \
  --output text)"

echo "SUCCESS: bootstrap complete."
echo "CloudFormation execution role: $ROLE_ARN"
echo "From now on, GitHub Actions deploys everything. Re-run this script only if"
echo "cloudformation/deployment-execution-role-stack.json changes."
