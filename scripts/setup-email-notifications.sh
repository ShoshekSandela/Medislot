#!/usr/bin/env bash
set -euo pipefail

REGION="${AWS_REGION:-ap-southeast-2}"
ENVIRONMENT="${ENVIRONMENT:-dev}"
BASE="/medislot/${ENVIRONMENT}/notifications"

read -r -p "Verified SES sender email: " SENDER_EMAIL
if [[ ! "$SENDER_EMAIL" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]]; then
  echo "Enter a valid verified sender email address." >&2
  exit 1
fi

read -r -p "SES SMTP username: " SMTP_USERNAME
read -r -s -p "SES SMTP password: " SMTP_PASSWORD
echo

if [[ -z "$SMTP_USERNAME" || -z "$SMTP_PASSWORD" ]]; then
  echo "SMTP username and password are required." >&2
  exit 1
fi

export SMTP_USERNAME SMTP_PASSWORD
SMTP_JSON="$(python3 - <<'PY'
import json
import os
print(json.dumps({
    "username": os.environ["SMTP_USERNAME"],
    "password": os.environ["SMTP_PASSWORD"],
}))
PY
)"

aws ssm put-parameter \
  --name "${BASE}/from-email" \
  --type String \
  --value "$SENDER_EMAIL" \
  --overwrite \
  --region "$REGION" >/dev/null

aws ssm put-parameter \
  --name "${BASE}/ses-smtp" \
  --type SecureString \
  --value "$SMTP_JSON" \
  --overwrite \
  --region "$REGION" >/dev/null

unset SMTP_USERNAME SMTP_PASSWORD SMTP_JSON

echo "Created ${BASE}/from-email and ${BASE}/ses-smtp in ${REGION}."
echo "Next: deploy the network stack (SES SMTP VPC endpoint), then the application stack."
