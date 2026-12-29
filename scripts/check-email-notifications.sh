#!/usr/bin/env bash
set -euo pipefail

REGION="${AWS_REGION:-ap-southeast-2}"
ENVIRONMENT="${ENVIRONMENT:-dev}"
FUNCTION_NAME="medislot-${ENVIRONMENT}-notification"
FROM_PARAMETER="/medislot/${ENVIRONMENT}/notifications/from-email"
SMTP_PARAMETER="/medislot/${ENVIRONMENT}/notifications/ses-smtp"

command -v aws >/dev/null 2>&1 || { echo "ERROR: AWS CLI is required." >&2; exit 1; }
ACCOUNT="$(aws sts get-caller-identity --query Account --output text --region "$REGION")"
echo "Checking MediSlot email configuration: account=${ACCOUNT}, region=${REGION}, environment=${ENVIRONMENT}"

check_parameter() {
  local name="$1"
  local expected_type="$2"
  local actual_type
  actual_type="$(aws ssm get-parameter --name "$name" --query 'Parameter.Type' --output text --region "$REGION" 2>/dev/null || true)"
  if [[ -z "$actual_type" || "$actual_type" == "None" ]]; then
    echo "MISSING: ${name}"
    return 1
  fi
  if [[ "$actual_type" != "$expected_type" ]]; then
    echo "WRONG TYPE: ${name} is ${actual_type}; expected ${expected_type}"
    return 1
  fi
  echo "OK: ${name} (${actual_type})"
}

failed=0
check_parameter "$FROM_PARAMETER" "String" || failed=1
check_parameter "$SMTP_PARAMETER" "SecureString" || failed=1

echo
echo "Checking deployed Lambda environment..."
if aws lambda get-function-configuration --function-name "$FUNCTION_NAME" --region "$REGION"   --query 'Environment.Variables.{enabled:EMAIL_NOTIFICATIONS_ENABLED,from:EMAIL_FROM_PARAMETER,smtp:SMTP_CREDENTIALS_PARAMETER}'   --output json; then
  :
else
  echo "Could not read Lambda configuration. Deploy the application stack first."
  failed=1
fi

if [[ "$failed" -ne 0 ]]; then
  echo
  echo "Email setup is incomplete. Run:"
  echo "  AWS_REGION=${REGION} ENVIRONMENT=${ENVIRONMENT} bash scripts/setup-email-notifications.sh"
  exit 1
fi

echo
echo "SSM parameter names and types are present. This does not verify SMTP credentials or SES recipient eligibility."
echo "Confirm the sender identity is verified in SES ${REGION}, and that SES is out of sandbox or the recipient is verified."
