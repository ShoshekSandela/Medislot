#!/usr/bin/env bash
set -euo pipefail

cat >&2 <<'MSG'
This legacy script is disabled. Do not attach CloudWatch permissions as an inline
policy to MediSlot-GitHubActions-Role.

CloudWatch alarm permissions belong to the CloudFormation execution role and are
already defined in cloudformation/deployment-execution-role-stack.json under
ExecPolicyServerlessMessaging.

Run the one-time bootstrap with an AWS administrator identity:
  AWS_ACCOUNT_ID=781367205551 AWS_REGION=ap-southeast-2 \
    bash scripts/bootstrap-cloudformation-execution-role.sh
MSG
exit 1
