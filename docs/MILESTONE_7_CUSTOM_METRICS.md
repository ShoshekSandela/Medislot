# Milestone 7 – Custom CloudWatch business metrics

MediSlot publishes application-level metrics in the `MediSlot/Bookings` namespace.
Every metric includes the `Environment` dimension. These are custom metrics, separate
from AWS service metrics such as Lambda Invocations, API Gateway Count, DynamoDB
ConsumedCapacity, SQS queue depth, Step Functions executions, and RDS CPU.

| # | Metric | Unit | Meaning |
|---:|---|---|---|
| 1 | `AppointmentsBooked` | Count | Appointment rows successfully committed to RDS |
| 2 | `BookingsRejectedFull` | Count | Booking attempts rejected because the selected slot has no remaining capacity |
| 3 | `BookingConflictRetries` | Count | Optimistic-concurrency retries while reserving a slot |
| 4 | `ReschedulesSucceeded` | Count | Reschedule saga completed successfully |
| 5 | `ReschedulesCompensated` | Count | Reschedule saga compensated/rolled back |
| 6 | `CancellationsByTier` | Count | Cancellations grouped by refund tier and cancellation type |
| 7 | `RefundAmountTotal` | None (INR dimension) | Total calculated refund amount; this is the amount recorded by MediSlot, not a payment-provider settlement confirmation |
| 8 | `WaitlistPromotions` | Count | Waitlist patients promoted to an available seat |
| 9 | `OffersExpired` | Count | Waitlist seat offers that expired |
| 10 | `SlotUtilisationPercent` | Percent | Booked seats divided by slot capacity, sampled after successful booking |
| 11 | `NoShowRate` | Percent | NO_SHOW appointments divided by completed attendance outcomes (COMPLETED + NO_SHOW) whose appointment end plus grace period has passed |
| 12 | `NotificationsDispatched` | Count | Notifications successfully dispatched by the notification Lambda |

`ReschedulesNeedReconciliation` is also emitted as an additional operational signal
for failed saga compensation/reconciliation; it is not counted in the 12 business
metrics above.

## Reschedule rule

The reschedule Lambda reads `reschedule/cutoff-hours` through the shared settings
helper. The default is **6 hours**. A confirmed appointment can be rescheduled when
its start time is at least 6 hours away; the exact 6-hour boundary is allowed. Inside
that window, the request is rejected. The setting can be overridden using the
`MEDISLOT_RESCHEDULE_CUTOFF_HOURS` environment variable, or the SSM parameter
`/medislot/<environment>/reschedule/cutoff-hours` when `USE_SSM_SETTINGS=1`.

An appointment can be rescheduled at most twice, independently of the time cutoff.

## Implementation and dashboard coverage

All 12 metrics above are emitted by the application code and represented in the
`medislot-operations-${Environment}` CloudWatch dashboard defined in
`cloudformation/monitoring-stack.yaml`:

| Metric | Emission point | Dashboard panel |
|---|---|---|
| `AppointmentsBooked` | After the appointment transaction commits in the appointment Lambda | Booking volume, full-slot rejections and utilisation |
| `BookingsRejectedFull` | When the selected slot has no remaining capacity | Booking volume, full-slot rejections and utilisation |
| `BookingConflictRetries` | After optimistic seat reservation attempts | Booking volume, full-slot rejections and utilisation |
| `ReschedulesSucceeded` | After the reschedule saga completes successfully | Reschedule compensation and reconciliation |
| `ReschedulesCompensated` | When the reschedule saga runs compensation | Reschedule compensation and reconciliation |
| `CancellationsByTier` | After a cancellation is recorded, with `Tier` and `CancellationType` dimensions | Cancellation tiers and refund amount (INR) |
| `RefundAmountTotal` | After the refund amount is calculated and cancellation is recorded, with `Currency=INR` | Cancellation tiers and refund amount (INR) |
| `WaitlistPromotions` | When a waitlist offer is created for a patient | Waitlist promotions and expiries |
| `OffersExpired` | When a waitlist offer expires | Waitlist promotions and expiries |
| `SlotUtilisationPercent` | After a booking commits; booked seats divided by slot capacity | Booking volume, full-slot rejections and utilisation |
| `NoShowRate` | During the no-show sweeper; NO_SHOW outcomes divided by COMPLETED + NO_SHOW outcomes | Notifications dispatched and no-shows |
| `NotificationsDispatched` | After successful notification dispatch | Notifications dispatched and no-shows |

The metric publisher uses the `MediSlot/Bookings` namespace and adds the
`Environment` dimension to each metric. Metrics are best-effort: a CloudWatch
publishing error is logged and does not roll back a booking or cancellation.
