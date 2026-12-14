# Milestone 7: Doctor notifications and custom CloudWatch metrics

## Doctor email notifications

The notification flow is:

1. Appointment and reminder events are published to EventBridge.
2. The notification rule sends matching events to the notifications SQS queue.
3. `lambdas.notification.notification` resolves both patient and doctor IDs and email addresses from RDS.
4. It publishes a role-specific message to the patient or doctor SNS topic. The `recipient` message attribute ensures only that person's filtered email subscription receives it.
5. The dispatch log prevents duplicate recipient/event delivery. Failed records are returned to SQS for retry and eventually move to the notification DLQ after the configured receive limit.

Doctors receive emails for appointment booking, rescheduling, cancellation, completion, no-show, and reminders. Waitlist join/offer/expiry emails remain patient-only. Doctor email subscriptions are created at registration and lazily if needed. **The doctor must click SNS's one-time subscription-confirmation email before SNS can deliver notifications.** This is an AWS email-subscription requirement, not a code-side confirmation that can be bypassed.

## Custom metrics

Namespace: `MediSlot/Bookings`

Every metric includes the `Environment` dimension. Additional dimensions are listed below.

| Metric | Unit / statistic | Emitted when |
|---|---|---|
| `AppointmentsBooked` | Count / Sum | RDS booking has committed |
| `BookingsRejectedFull` | Count / Sum | A booking is rejected because booked + held seats reach capacity |
| `BookingConflictRetries` | Count / Sum | Booking seat-claim contention/retry attempts are recorded |
| `ReschedulesSucceeded` | Count / Sum | Reschedule saga publishes the successful reschedule event |
| `ReschedulesCompensated` | Count / Sum | Saga compensation releases the target seat |
| `CancellationsByTier` | Count / Sum; dimensions `Tier`, `CancellationType` | A new cancellation is committed |
| `RefundAmountTotal` | INR / Sum; dimension `Currency=INR` | A new cancellation refund is recorded |
| `WaitlistPromotions` | Count / Sum | A waitlist offer has been persisted successfully |
| `OffersExpired` | Count / Sum | A pending offer is changed to expired |
| `SlotUtilisationPercent` | Percent / Average | A booking commits; value is the post-booking booked-seat/capacity percentage for that slot |
| `NoShowRate` | Percent / Average | No-show sweeper calculates NO_SHOW / (COMPLETED + NO_SHOW) for eligible past appointments |
| `NotificationsDispatched` | Count / Sum | Notification SNS publish succeeds for a recipient |

The operations dashboard includes a dedicated Milestone 7 widget with all 12 metrics. Existing operational widgets and alarms remain in place. The metrics are custom application metrics; AWS service metrics (Lambda, API Gateway, DynamoDB, SQS, RDS, Step Functions) remain separate.

## Deployment / verification notes

- Deploy the updated Lambda package and `cloudformation/monitoring-stack.yaml` to the same AWS region as the application (the project's configured region is `ap-southeast-2`).
- Confirm each doctor's SNS subscription shows `Confirmed` under the doctor notifications topic.
- Generate representative booking, cancellation, reschedule, waitlist, no-show, and notification events before expecting datapoints. CloudWatch does not show a metric series until the application emits it.
- The `NotificationsDispatched` metric means SNS accepted the publish; it does not prove that the recipient opened the email.
