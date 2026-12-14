# MediSlot: remove customer-managed KMS key

This change removes the customer-managed KMS key that was used only by the
CloudWatch alarm SNS topic. It does not change Lambda notification code,
EventBridge rules, SQS queues, alarm definitions, SNS topic names, or topic ARNs.

## Encryption after this change

- Patient and doctor SNS topics continue to use the AWS-managed SNS key
  `alias/aws/sns`.
- The CloudWatch alarms SNS topic has no SNS SSE-KMS key. This is intentional:
  CloudWatch Alarms cannot publish to an SNS topic encrypted with the AWS-managed
  `alias/aws/sns` key, and this project must not create a customer-managed key.
- SQS continues to use SQS-managed encryption (`SqsManagedSseEnabled: true`).
- DynamoDB continues to use its service-managed encryption (`SSEEnabled: true`).
- RDS remains encrypted (`StorageEncrypted: true`) and uses the AWS-managed RDS
  key because no custom `KmsKeyId` is specified.
- S3 continues to use AES-256 server-side encryption (`SSEAlgorithm: AES256`).

## Safe deployment order

1. Use an AWS administrator identity, open a Bash shell (Git Bash is suitable
   on Windows), and run from the repository root:

   ```bash
   bash scripts/bootstrap-cloudformation-execution-role.sh
   ```

   This updates the CloudFormation execution role. Its KMS permission is limited
   to retiring the existing alarm key and alias; it no longer has permission to
   create or use customer-managed KMS keys.

2. Commit and push the project changes to the deployment branch, or run the
   existing GitHub Actions deployment workflow. The workflow performs this
   migration in two safe stages:
   - If the old `AlarmTopicKey` still exists, it first deploys
     `cloudformation/migrations/messaging-stack-disable-alarm-kms.yaml`.
     This updates the existing alarm topic to remove KMS encryption while
     retaining the old key temporarily.
   - It then deploys the normal `cloudformation/messaging-stack.yaml`, which
     removes the legacy key and alias resources. Future deployments skip the
     migration template because `AlarmTopicKey` no longer exists.

3. Verify the alarms topic no longer reports a `KmsMasterKeyId`:

   ```bash
   aws sns get-topic-attributes \
     --topic-arn arn:aws:sns:ap-southeast-2:781367205551:medislot-dev-alarms \
     --region ap-southeast-2
   ```

4. Verify the email subscription still exists and is confirmed:

   ```bash
   aws sns list-subscriptions-by-topic \
     --topic-arn arn:aws:sns:ap-southeast-2:781367205551:medislot-dev-alarms \
     --region ap-southeast-2
   ```

5. Force a test state change on a development alarm and confirm the email arrives.
   Then confirm CloudWatch alarm history reports that the SNS action executed.

## Important deletion behavior

CloudFormation schedules the old customer-managed KMS key for deletion when it
removes the key resource. AWS KMS enforces a waiting period of 7–30 days (the
default is 30 days). During that waiting period the key is in `PendingDeletion`
and cannot be used. The key is permanently deleted when the waiting period ends.
Do not manually delete the key before the messaging stack update succeeds.

The existing alarm topic name and ARN are retained, so the CloudWatch alarm
`AlarmActions` and the email subscription should remain attached to the same
topic. The SNS topic's `KmsMasterKeyId` property supports an in-place update
without interruption.

## Validation

The new infrastructure guardrail tests are in
`tests/test_no_customer_managed_kms.py`.
