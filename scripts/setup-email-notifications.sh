#!/usr/bin/env bash
set -euo pipefail

REGION="${AWS_REGION:-ap-southeast-2}"
ENVIRONMENT="${ENVIRONMENT:-dev}"
FROM_PARAMETER="/medislot/${ENVIRONMENT}/notifications/from-email"
SMTP_PARAMETER="/medislot/${ENVIRONMENT}/notifications/ses-smtp"

command -v aws >/dev/null 2>&1 || { echo "ERROR: AWS CLI is required." >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "ERROR: python3 is required." >&2; exit 1; }

ACCOUNT="$(aws sts get-caller-identity --query Account --output text --region "$REGION")"
echo "Configuring MediSlot email parameters in account ${ACCOUNT}, region ${REGION}, environment ${ENVIRONMENT}."

read -r -p "Verified SES sender email address: " SENDER_EMAIL
if [[ ! "$SENDER_EMAIL" =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]]; then
  echo "ERROR: Enter a valid verified SES sender email address." >&2
  exit 1
fi

read -r -p "SES SMTP username: " SMTP_USERNAME
read -r -s -p "SES SMTP password: " SMTP_PASSWORD
echo
if [[ -z "$SMTP_USERNAME" || -z "$SMTP_PASSWORD" ]]; then
  echo "ERROR: SES SMTP username and password are required." >&2
  exit 1
fi

aws ssm put-parameter \
  --name "$FROM_PARAMETER" \
  --type String \
  --value "$SENDER_EMAIL" \
  --overwrite \
  --region "$REGION" >/dev/null

SMTP_JSON="$(SMTP_USERNAME="$SMTP_USERNAME" SMTP_PASSWORD="$SMTP_PASSWORD" python3 - <<'PY'
import json
import os
print(json.dumps({
    "username": os.environ["SMTP_USERNAME"],
    "password": os.environ["SMTP_PASSWORD"],
}, separators=(",", ":")))
PY
)"
aws ssm put-parameter \
  --name "$SMTP_PARAMETER" \
  --type SecureString \
  --value "$SMTP_JSON" \
  --overwrite \
  --region "$REGION" >/dev/null

unset SMTP_PASSWORD SMTP_JSON

echo "Created/updated SSM parameters:"
echo "  ${FROM_PARAMETER} (String)"
echo "  ${SMTP_PARAMETER} (SecureString; value hidden)"
echo
echo "Next: deploy the application stack so the Notification Lambda receives the explicit parameter names and EMAIL_NOTIFICATIONS_ENABLED=true."
echo "Verify SES sender identity and request SES production access if the account is still in the SES sandbox."
