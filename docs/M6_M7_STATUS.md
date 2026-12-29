# Milestones 6 and 7: implementation status

This status reflects the source tree in this ZIP. Source implementation and local tests do not prove that the AWS stacks have been deployed or that the live environment has passed its integration checks.

## Milestone 6 — Reschedule Saga, Waitlist and Notifications

### Implemented in source

- `PATCH /appointments/{id}` starts the Step Functions reschedule saga.
- Saga validates ownership, same consultation type, reschedule count and the six-hour cutoff; it claims the target seat, releases the original seat, commits the RDS appointment update and compensates on failure.
- Waitlist join, leave, list and offer acceptance endpoints are implemented. The five-active-waitlist limit is enforced.
- A freed seat is held before the first waiting patient is offered it. Hold expiry releases the seat and passes the offer to the next patient.
- Normal booking checks held seats, so a seat under an exclusive offer is not bookable by another patient.
- EventBridge routes appointment, waitlist and reminder events through SQS to the Notification Lambda; the notification queue and waitlist queue each have a DLQ.
- DynamoDB dispatch log provides idempotent per-recipient notification dispatch.
- Reminder dispatcher runs every five minutes and emits the 24-hour and two-hour reminder windows. The frozen rule set specifies patient-only reminders.
- No-show sweeper runs every fifteen minutes and marks confirmed appointments more than thirty minutes past their end as `NO_SHOW`.
- Required Milestone 6 metrics are emitted: `ReschedulesCompensated`, `WaitlistPromotions`, `OffersExpired` and `NotificationsDispatched` (plus success/reconciliation/no-show metrics).
- Patient UI now exposes **MILESTONE 6 → Waitlists & Offers** in the sidebar. Full slots have a **Join waitlist** action; the waitlist page shows queue position, pending offer expiry, **Accept offer**, and **Leave waitlist** actions.
- Patient Booking History now has a **Reschedule** action. It loads available slots for the same doctor and consultation type and submits the target through the saga API.
- Pending offer identifiers and expiry times are returned to the patient UI. Patient Lambda now has narrowly scoped query access to the hold-offer GSI and receives the configured table names from CloudFormation.

### Validation performed in this ZIP

- Backend tests: `python -m pytest tests/ -q` — **86 passed**.
- Python compilation: `python -m compileall -q lambdas frontend/app` — passed.
- CloudFormation YAML parsing: all seven YAML templates parsed successfully.
- Frontend route/template tests were added for the Milestone 6 navigation, waitlist page and reschedule page. They were not executed in this container because Flask and the frontend requirements are not installed here; CI installs those dependencies.
- The unit-level reschedule compensation test forces a release failure and verifies that the patient retains exactly one appointment. The unit-level waitlist tests verify that one freed seat creates only one live offer for three waiting patients.

### Not verified / still required before calling Milestone 6 complete in AWS

- Deploy the updated IAM, application and messaging stacks through the existing GitHub Actions / CloudFormation Change Set pipeline.
- Verify the reschedule Step Functions execution in AWS, including the compensation branch. The optional deployed fault-injection script remains skipped until a safe deployed fault-injection mechanism is approved; the compensation path is covered by CI unit tests.
- Run the deployed waitlist exclusivity integration script with a full slot, three patient tokens and a doctor token.
- Confirm all eight notification cases arrive at the correct SNS topics and the dispatch log prevents duplicates. The project brief explicitly says SNS notifications are in scope; real email/SMS delivery is out of scope.
- Check notification and waitlist DLQs, scheduled hold expiry, reminders and no-show sweeper in CloudWatch.

## Milestone 7 — Observability, Web App, Hardening and Final Submission

The source includes the monitoring stack, operations dashboard, alarms, doctor portal, patient profile/search/booking/history/refund views, and role-specific Flask workspaces. These source files still need live verification against the deployed API and AWS resources.

Remaining evidence-oriented tasks include CloudWatch dashboard population, alarm delivery, end-to-end X-Ray traces if enabled by the brief/environment, IAM audit, CloudFormation drift detection, RDS backup and DynamoDB PITR verification, DR restore drill with measured restore time, cost review, full teardown/redeploy, and final GitHub submission checks.

## Notification scope note

The capstone's Frozen Rule Set requires SNS delivery and explicitly excludes real email/SMS delivery. Notification emails are delivered through Amazon SNS filtered email subscriptions only; the former SES SMTP extension has been removed.
