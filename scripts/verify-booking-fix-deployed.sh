#!/usr/bin/env bash
# Checks the code that is ACTUALLY running in the appointment Lambda (not your
# local copy) for the Health Camp and patient-overlap fixes.
# Run in AWS CloudShell:  bash scripts/verify-booking-fix-deployed.sh
set -euo pipefail
REGION="${AWS_REGION:-ap-southeast-2}"
FUNCTION="${FUNCTION:-medislot-${ENVIRONMENT:-dev}-appointment}"
WORK="$(mktemp -d)"

echo "Function : $FUNCTION ($REGION)"
aws lambda get-function --function-name "$FUNCTION" --region "$REGION" \
  --query '{Modified:Configuration.LastModified,Sha256:Configuration.CodeSha256}' --output table
URL=$(aws lambda get-function --function-name "$FUNCTION" --region "$REGION" --query 'Code.Location' --output text)
curl -fsS -o "$WORK/code.zip" "$URL"
unzip -q -o "$WORK/code.zip" 'lambdas/appointment/appointment.py' -d "$WORK"
FILE="$WORK/lambdas/appointment/appointment.py"

check() {
  if grep -q "$2" "$FILE"; then echo "  [OK]      $1"; else echo "  [MISSING] $1"; MISSING=1; fi
}
MISSING=0
echo "Deployed code contains:"
check "Health Camp: other seats in same session allowed" 'AND slot_id <> %s'
check "Patient cannot double-book across doctors"        'def ensure_no_patient_overlap'
check "Specific doctor-conflict message"                 'def doctor_conflict_message'
rm -rf "$WORK"

if [ "$MISSING" = 1 ]; then
  echo
  echo "The live Lambda is running OLD code. Commit and push your changes, then"
  echo "check the GitHub Actions run (job 'deploy-application') finished green."
  exit 1
fi
echo
echo "All fixes are live."
