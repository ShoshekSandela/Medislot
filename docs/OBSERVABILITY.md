# Observability

CloudWatch only. X-Ray is intentionally excluded from this project.

## Correlation IDs

`lambdas/common/structured_log.py` produces one JSON log line per operation with
`correlation_id`, `service`, `operation` and `status`. The id comes from the `X-Correlation-Id`
header, the saga input, or the Lambda request id. Downstream events carry the saga input's
`correlation_id`.

Limitation: this gives application-level correlation across log groups, not an automatic
distributed trace graph.

Adopted so far: reschedule, hold offers, authentication, authorizer.
Still to adopt: appointment, doctor, patient, slot materialiser, waitlist, notification, reminder, no-show.

## Custom metrics (namespace `MediSlot/Bookings`)

All metrics include the `Environment` dimension.

| Metric | Emitted by | Status |
|---|---|---|
| `AppointmentsBooked` | appointment Lambda, after RDS commit | **implemented** |
| `BookingsRejectedFull` | appointment Lambda, when slot capacity is reached | **implemented** |
| `BookingConflictRetries` | appointment Lambda, after optimistic concurrency retry | **implemented** |
| `ReschedulesSucceeded` | reschedule Lambda, publish step | **implemented** |
| `ReschedulesCompensated` | reschedule Lambda, compensation path | **implemented** |
| `ReschedulesNeedReconciliation` | reschedule Lambda, reconciliation task | **implemented** |
| `CancellationsByTier` | appointment Lambda, with `Tier` and `CancellationType` dimensions | **implemented** |
| `RefundAmountTotal` | appointment Lambda, with `Currency=INR` dimension | **implemented** |
| `WaitlistPromotions` | hold_offers Lambda, when an offer is issued | **implemented** |
| `OffersExpired` | hold_offers Lambda, expiry sweeper | **implemented** |
| `SlotUtilisationPercent` | appointment Lambda, after booking | **implemented** |
| `NoShowRate` | no_show Lambda, sweeper | **implemented** |
| `NotificationsDispatched` | notification Lambda, after dispatch | **implemented** |
| `LoginSuccesses` | authentication Lambda, on successful login | **implemented** |
| `LoginFailures` | authentication Lambda, on bad credentials (401) | **implemented** |
| `TokenRejections` | authorizer Lambda, on invalid/expired/revoked JWT | **implemented** |

## Dashboard and alarms

`cloudformation/monitoring-stack.yaml` defines dashboard `medislot-operations-<env>` and alarms:

| Alarm | Condition | SNS delivery |
|---|---|---|
| `medislot-<env>-dlq-notifications` | Notification DLQ depth > 0 | `medislot-<env>-alarms` topic |
| `medislot-<env>-dlq-waitlist` | Waitlist DLQ depth > 0 | `medislot-<env>-alarms` topic |
| `medislot-<env>-reschedule-compensated` | Any reschedule saga compensation | `medislot-<env>-alarms` topic |
| `medislot-<env>-reschedule-reconciliation` | Compensation could not complete | `medislot-<env>-alarms` topic |
| `medislot-<env>-api-5xx-rate` | API Gateway 5xx rate > threshold | `medislot-<env>-alarms` topic |
| `medislot-<env>-rds-cpu` | RDS CPU > 70% | `medislot-<env>-alarms` topic |
| `medislot-<env>-slots-conditional-failures` | DynamoDB conditional failures > threshold | `medislot-<env>-alarms` topic |
| `medislot-<env>-appointment-error-rate` | Appointment Lambda error rate > threshold | `medislot-<env>-alarms` topic |
| `medislot-<env>-reschedule-error-rate` | Reschedule Lambda error rate > threshold | `medislot-<env>-alarms` topic |

Thresholds are CloudFormation parameters, not hardcoded values.

## SNS alarm delivery

The `AlarmsTopic` (`medislot-<env>-alarms`) receives all CloudWatch alarm state changes and AWS Budgets threshold notifications. To subscribe an operator email address, deploy the monitoring stack with the `AlarmNotificationEmail` parameter set. AWS sends a "Confirm subscription" email; the subscriber must click the link before notifications are delivered.
