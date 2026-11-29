#!/usr/bin/env bash
# Deterministic CloudFormation deploy wrapper with recovery for first-deploy
# stacks left in REVIEW_IN_PROGRESS by an earlier aws cloudformation deploy.
set -euo pipefail
TEMPLATE_FILE=""; STACK_NAME=""; REGION="${AWS_REGION:-ap-southeast-2}"; ROLE_ARN=""; NO_FAIL_EMPTY=0
CAPABILITIES=(); PARAMETERS=()
usage(){ echo "Usage: $0 --template-file FILE --stack-name NAME [--region REGION] [--role-arn ARN] [--capabilities CAP...] [--parameter-overrides Key=Value ...] [--no-fail-on-empty-changeset]" >&2; exit 2; }
while (($#)); do
 case "$1" in
  --template-file) TEMPLATE_FILE="${2:?}"; shift 2;;
  --stack-name) STACK_NAME="${2:?}"; shift 2;;
  --region) REGION="${2:?}"; shift 2;;
  --role-arn) ROLE_ARN="${2:?}"; shift 2;;
  --capabilities) shift; while (($#)) && [[ "$1" != --* ]]; do CAPABILITIES+=("$1"); shift; done;;
  --parameter-overrides) shift; while (($#)) && [[ "$1" != --* ]]; do PARAMETERS+=("$1"); shift; done;;
  --no-fail-on-empty-changeset) NO_FAIL_EMPTY=1; shift;;
  *) echo "ERROR: unsupported argument: $1" >&2; usage;;
 esac
done
[[ -n "$TEMPLATE_FILE" && -f "$TEMPLATE_FILE" && -n "$STACK_NAME" ]] || usage
command -v aws >/dev/null || { echo 'ERROR: AWS CLI is required.' >&2; exit 1; }
command -v jq >/dev/null || { echo 'ERROR: jq is required.' >&2; exit 1; }
STACK_JSON="$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --region "$REGION" --output json 2>/dev/null || true)"
CURRENT_STATUS="$(printf '%s' "$STACK_JSON" | jq -r '.Stacks[0].StackStatus // empty' 2>/dev/null || true)"
CHANGE_SET_ID=""
if [[ "$CURRENT_STATUS" == "REVIEW_IN_PROGRESS" ]]; then
 echo "Detected REVIEW_IN_PROGRESS for $STACK_NAME; looking for an available initial CREATE change set..."
 CHANGE_SETS="$(aws cloudformation list-change-sets --stack-name "$STACK_NAME" --region "$REGION" --output json)"
 # In REVIEW_IN_PROGRESS, CloudFormation has created a stack shell for an
 # initial CREATE change set. Some AWS CLI/API responses omit ChangeSetType
 # from ListChangeSets summaries (and even DescribeChangeSet can return null),
 # so do not filter on that field. The stack state itself establishes that
 # this is the initial, not-yet-executed creation. Reuse the newest available
 # completed change set and let execute-change-set validate it.
 CHANGE_SET_ID="$(printf '%s' "$CHANGE_SETS" | jq -r '[.Summaries[] | select(.Status=="CREATE_COMPLETE" and .ExecutionStatus=="AVAILABLE")] | sort_by(.CreationTime) | last | .ChangeSetId // empty')"
 if [[ -z "$CHANGE_SET_ID" ]]; then
  echo "ERROR: $STACK_NAME is REVIEW_IN_PROGRESS but has no available CREATE change set. Inspect list-change-sets and stack events." >&2; exit 1
 fi
 echo "Reusing available CREATE change set: $CHANGE_SET_ID"
elif [[ -z "$CURRENT_STATUS" || "$CURRENT_STATUS" == "DELETE_COMPLETE" ]]; then
 ACTION=CREATE
else
 ACTION=UPDATE
fi
if [[ -n "$CURRENT_STATUS" && "$CURRENT_STATUS" == *_IN_PROGRESS && "$CURRENT_STATUS" != "REVIEW_IN_PROGRESS" ]]; then
 echo "ERROR: $STACK_NAME is currently $CURRENT_STATUS. Wait for that operation to finish." >&2; exit 1
fi
if [[ -z "$CHANGE_SET_ID" ]]; then
 ACTION="${ACTION:-UPDATE}"
 if [[ "$CURRENT_STATUS" == "ROLLBACK_COMPLETE" ]]; then echo "ERROR: $STACK_NAME is ROLLBACK_COMPLETE; it must be deleted before recreation." >&2; exit 1; fi
 echo "Detected stack state: ${CURRENT_STATUS:-NOT_FOUND}; deployment action: $ACTION"
 CHANGE_SET_NAME="medislot-${ACTION,,}-$(date -u +%Y%m%dT%H%M%S)-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}"
 ARGS=(cloudformation create-change-set --stack-name "$STACK_NAME" --change-set-name "$CHANGE_SET_NAME" --change-set-type "$ACTION" --template-body "file://$TEMPLATE_FILE" --region "$REGION" --description 'MediSlot deployment via deterministic change-set wrapper' --output json)
 [[ -z "$ROLE_ARN" ]] || ARGS+=(--role-arn "$ROLE_ARN")
 ((${#CAPABILITIES[@]})) || true
 if ((${#CAPABILITIES[@]})); then ARGS+=(--capabilities "${CAPABILITIES[@]}"); fi
 PARAM_FILE=""
 if ((${#PARAMETERS[@]})); then
  PARAM_FILE="$(mktemp)"; trap '[[ -z "$PARAM_FILE" ]] || rm -f "$PARAM_FILE"' EXIT
  jq -n --args '$ARGS.positional | map(capture("^(?<key>[^=]+)=(?<value>.*)$") | {ParameterKey:.key,ParameterValue:.value})' -- "${PARAMETERS[@]}" > "$PARAM_FILE"
  ARGS+=(--parameters "file://$PARAM_FILE")
 fi
 echo "Creating $ACTION change set for $STACK_NAME..."
 CREATE_JSON="$(aws "${ARGS[@]}")"
 CHANGE_SET_ID="$(printf '%s' "$CREATE_JSON" | jq -er '.Id')"
 for attempt in $(seq 1 90); do
  CHANGE_JSON="$(aws cloudformation describe-change-set --change-set-name "$CHANGE_SET_ID" --stack-name "$STACK_NAME" --region "$REGION" --output json)"
  STATUS="$(printf '%s' "$CHANGE_JSON" | jq -r '.Status // "UNKNOWN"')"
  [[ "$STATUS" == CREATE_COMPLETE || "$STATUS" == FAILED ]] && break
  sleep 3
 done
 if [[ "$STATUS" != CREATE_COMPLETE ]]; then
  REASON="$(printf '%s' "$CHANGE_JSON" | jq -r '.StatusReason // "No status reason returned."')"
  if [[ "$REASON" == *"didn't contain changes"* || "$REASON" == *"No updates are to be performed"* ]]; then
   aws cloudformation delete-change-set --change-set-name "$CHANGE_SET_ID" --stack-name "$STACK_NAME" --region "$REGION" >/dev/null 2>&1 || true
   echo "No changes detected for $STACK_NAME."; [[ "$NO_FAIL_EMPTY" -eq 1 ]] && exit 0
  fi
  echo "ERROR: change set status $STATUS: $REASON" >&2; exit 1
 fi
 CHANGE_JSON="$(aws cloudformation describe-change-set --change-set-name "$CHANGE_SET_ID" --stack-name "$STACK_NAME" --region "$REGION" --output json)"
 COUNT="$(printf '%s' "$CHANGE_JSON" | jq '.Changes | length')"
 if [[ "$COUNT" == 0 ]]; then
  aws cloudformation delete-change-set --change-set-name "$CHANGE_SET_ID" --stack-name "$STACK_NAME" --region "$REGION" >/dev/null 2>&1 || true
  echo "No changes detected for $STACK_NAME."; [[ "$NO_FAIL_EMPTY" -eq 1 ]] && exit 0; exit 1
 fi
fi
echo "Executing change set $CHANGE_SET_ID for $STACK_NAME..."
aws cloudformation execute-change-set --change-set-name "$CHANGE_SET_ID" --stack-name "$STACK_NAME" --region "$REGION"
for attempt in $(seq 1 180); do
 JSON="$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --region "$REGION" --output json)"
 STATUS="$(printf '%s' "$JSON" | jq -r '.Stacks[0].StackStatus // "UNKNOWN"')"
 case "$STATUS" in
  CREATE_COMPLETE|UPDATE_COMPLETE) echo "Successfully created/updated stack - $STACK_NAME ($STATUS)"; exit 0;;
  CREATE_FAILED|CREATE_ROLLBACK_COMPLETE|CREATE_ROLLBACK_FAILED|ROLLBACK_COMPLETE|ROLLBACK_FAILED|UPDATE_ROLLBACK_COMPLETE|UPDATE_ROLLBACK_FAILED|DELETE_FAILED)
   REASON="$(printf '%s' "$JSON" | jq -r '.Stacks[0].StackStatusReason // "Check stack events."')"; echo "ERROR: stack ended in $STATUS: $REASON" >&2
   aws cloudformation describe-stack-events --stack-name "$STACK_NAME" --region "$REGION" --query 'StackEvents[?ResourceStatus==`CREATE_FAILED` || ResourceStatus==`UPDATE_FAILED` || ResourceStatus==`DELETE_FAILED`].[Timestamp,LogicalResourceId,ResourceStatus,ResourceStatusReason]' --output table >&2 || true; exit 1;;
  *) if ((attempt%6==0)); then echo "Stack status: $STATUS"; fi; sleep 5;;
 esac
done
echo "ERROR: timed out waiting for $STACK_NAME. Inspect stack events." >&2; exit 1
