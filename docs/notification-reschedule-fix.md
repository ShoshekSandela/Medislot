# Notification and reschedule visibility fixes

This update is based on the uploaded MediSlot ZIP. It does not modify the RDS
schema or remove existing booking, cancellation, seat-allocation, or saga logic.

## Changes

- Patient booking-history API now selects `appointments.reschedule_count`.
- Doctor daily schedule API now returns `reschedule_count`.
- Doctor appointment list and schedule patient rows show a Rescheduled badge and count.
- Appointment completion and no-show actions publish notification events after the RDS commit.
- Automatic no-show processing publishes the same no-show event after its transaction commits.
- Waitlist offer events include the doctor ID so both parties can be resolved.
- Notification routing sends to both patient and doctor for bookings, reschedules, cancellations, reminders, completion and no-show outcomes. Patient-specific waitlist offers remain patient-only.
- Manual completion/no-show and the automatic no-show sweeper publish outcome events only after the RDS transaction commits.
- Emails are delivered only through Amazon SNS filtered email subscriptions (see `docs/email-notification-setup.md`). The former SES/SMTP path has been removed.

## Deployment prerequisites

1. Deploy the Lambda package containing these changes.
2. Check the Notification Lambda logs and the notifications SQS DLQ.

No SQL migration is required: `reschedule_count` is already used by the reschedule saga.

## Validation

- 64 targeted tests passed: notification, reschedule saga, and appointment tests.
- Python syntax validation passed.
- CloudFormation YAML parsing passed for application, network, messaging, and IAM templates.
- Jinja template parsing passed.
