#!/usr/bin/env bash
# Creates/updates the two SSM parameters the Notification Lambda needs for email:
#   /medislot/<env>/notifications/from-email  (String)       verified SES sender
#   /medislot/<env>/notifications/ses-smtp    (SecureString) {"username","password"}
#
# Interactive:      AWS_REGION=ap-southeast-2 ENVIRONMENT=dev bash scripts/setup-email-notifications.sh
# Non-interactive:  SES_SENDER_EMAIL=... SES_SMTP_USERNAME=... SES_SMTP_PASSWORD=... bash scripts/setup-email-notifications.sh
set -euo pipefail

REGION="${AWS_REGION:-ap-southeast-2}"
ENVIRONMENT="${ENVIRONMENT:-dev}"
FROM_PARAMETER="/medislot/${ENVIRONMENT}/notifications/from-email"
SMTP_PARAMETER="/medislot/${ENVIRONMENT}/notifications/ses-smtp"
EXPECTED_ACCOUNT="${EXPECTED_ACCOUNT:-781367205551}"

command -v aws >/dev/null 2>&1 || { echo "ERROR: AWS CLI is required." >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "ERROR: python3 is required." >&2; exit 1; }

ACCOUNT="$(aws sts get-caller-identity --query Account --output text --region "$REGION")"
echo "Configuring MediSlot email parameters in account ${ACCOUNT}, region ${REGION}, environment ${ENVIRONMENT}."
if [[ -n "$EXPECTED_ACCOUNT" && "$ACCOUNT" != "$EXPECTED_ACCOUNT" ]]; then
  echo "ERROR: You are signed in to account ${ACCOUNT}, but MediSlot is deployed in ${EXPECTED_ACCOUNT}." >&2
  echo "       Sign in to the correct account, or set EXPECTED_ACCOUNT=${ACCOUNT} to override." >&2
  exit 1
fi

SENDER_EMAIL="${SES_SENDER_EMAIL:-}"
SMTP_USERNAME="${SES_SMTP_USERNAME:-}"
SMTP_PASSWORD="${SES_SMTP_PASSWORD:-}"
[[ -n "$SENDER_EMAIL" ]] || read -r -p "Verified SES sender email address: " SENDER_EMAIL
if [[ ! "$SENDER_EMAIL" =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]]; then
  echo "ERROR: Enter a valid verified SES sender email address." >&2
  exit 1
fi
[[ -n "$SMTP_USERNAME" ]] || read -r -p "SES SMTP username: " SMTP_USERNAME
if [[ -z "$SMTP_PASSWORD" ]]; then
  read -r -s -p "SES SMTP password: " SMTP_PASSWORD
  echo
fi
if [[ -z "$SMTP_USERNAME" || -z "$SMTP_PASSWORD" ]]; then
  echo "ERROR: SES SMTP username and password are required." >&2
  exit 1
fi

# Warn (do not fail) if the sender identity is not verified in this region.
SENDER_DOMAIN="${SENDER_EMAIL#*@}"
STATUS="$(aws sesv2 get-email-identity --email-identity "$SENDER_EMAIL" --region "$REGION" \
  --query 'VerifiedForSendingStatus' --output text 2>/dev/null \
  || aws sesv2 get-email-identity --email-identity "$SENDER_DOMAIN" --region "$REGION" \
  --query 'VerifiedForSendingStatus' --output text 2>/dev/null || echo "UNKNOWN")"
if [[ "$STATUS" != "True" ]]; then
  echo "WARNING: ${SENDER_EMAIL} (or ${SENDER_DOMAIN}) is not a verified SES identity in ${REGION}."
  echo "         Verify it in the SES console (${REGION}) or emails will be rejected."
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
    "username": os.environ["SMTP_USERNAME"].strip(),
    "password": os.environ["SMTP_PASSWORD"].strip(),
}, separators=(",", ":")))
PY
)"
aws ssm put-parameter \
  --name "$SMTP_PARAMETER" \
  --type SecureString \
  --value "$SMTP_JSON" \
  --overwrite \
  --region "$REGION" >/dev/null

unset SMTP_PASSWORD SMTP_JSON SES_SMTP_PASSWORD

echo "Created/updated SSM parameters:"
echo "  ${FROM_PARAMETER} (String)"
echo "  ${SMTP_PARAMETER} (SecureString; value hidden)"

# A warm Lambda caches a missing-configuration result for up to 5 minutes.
# Updating its description forces fresh execution environments immediately.
FUNCTION_NAME="medislot-${ENVIRONMENT}-notification"
if aws lambda get-function --function-name "$FUNCTION_NAME" --region "$REGION" >/dev/null 2>&1; then
  aws lambda update-function-configuration --function-name "$FUNCTION_NAME" --region "$REGION" \
    --description "MediSlot notifications (email config updated $(date -u +%Y-%m-%dT%H:%M:%SZ))" >/dev/null \
    && echo "Refreshed ${FUNCTION_NAME} so it picks up the new parameters."
fi

SANDBOX="$(aws sesv2 get-account --region "$REGION" --query 'ProductionAccessEnabled' --output text 2>/dev/null || echo "UNKNOWN")"
if [[ "$SANDBOX" == "False" ]]; then
  echo
  echo "NOTE: SES in ${REGION} is in the sandbox. Every recipient (patient/doctor email) must be a"
  echo "      verified identity, or request production access in the SES console."
fi
echo
echo "Verify with: AWS_REGION=${REGION} ENVIRONMENT=${ENVIRONMENT} bash scripts/check-email-notifications.sh"
