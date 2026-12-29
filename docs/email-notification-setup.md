# MediSlot email notifications (Amazon SNS)

Patients and doctors receive their notifications by email through **Amazon SNS**.
No SES setup, SMTP credentials, GitHub secrets or CloudShell scripts are needed.

## How it works (all in code)

1. **Subscription.** When a patient or doctor registers, the Authentication
   Lambda subscribes their email to the role topic
   (`medislot-dev-patient-notifications` / `medislot-dev-doctor-notifications`)
   with a filter policy `{"recipient": ["<their email>"]}`. Existing users are
   subscribed automatically before their next notification.
2. **Confirmation (one click per person, required by AWS).** AWS sends an email
   titled *"AWS Notification - Subscription Confirmation"*. The user clicks
   **Confirm subscription** once. Emails are delivered from then on. Unconfirmed
   subscriptions expire after 3 days; MediSlot re-sends the confirmation on the
   person's next notification after that.
3. **Delivery.** The Notification Lambda publishes each message with the
   attribute `recipient=<email>`, so only that person receives it. The text uses
   the formal template in `lambdas/notification/email_templates.py`.

## Events and recipients

| Event | Patient | Doctor |
|---|---|---|
| Appointment booked | yes | yes |
| Appointment cancelled (by patient or doctor) | yes | yes |
| Appointment rescheduled | yes | yes |
| Appointment completed | yes | yes |
| Appointment no-show (doctor or automatic sweeper) | yes | yes |
| Reminder (24 h and 2 h before) | yes | yes |
| Joined a waitlist | yes | – |
| Waitlist seat offered / offer expired | yes | – |

## Limits of SNS email

- Plain-text emails sent from `no-reply@sns.amazonaws.com` with an AWS
  unsubscribe link at the bottom. If someone unsubscribes, they stop receiving
  emails until they are subscribed again.
- The one-time confirmation click cannot be skipped in code.
- Any email subscription added manually to these topics **without** a filter
  policy receives every notification. Remove such test subscriptions in the SNS
  console (Topics → Subscriptions).

## Checking delivery

CloudWatch log group `/aws/lambda/medislot-dev-notification`:

- `SNS email subscription requested … recipient=…` – confirmation email sent
- `SNS email notification published role=… event=… recipient=…` – email sent

In the SNS console (Topics → *patient/doctor topic* → Subscriptions) each user
shows as **Confirmed** or **Pending confirmation**.

Amazon SES is not used. The earlier SES (SMTP) path, its `email_delivery`
Lambda, VPC endpoint, IAM permissions and setup scripts have been removed.

## CloudWatch alarm emails to doctors

CloudWatch alarm state changes are also connected to the notification Lambda:

1. Every CloudWatch alarm publishes to `medislot-<env>-alarms`.
2. The application stack subscribes `medislot-<env>-notification` to that alarm topic.
3. The notification Lambda reads the alarm payload and queries `doctors` for all
   doctors whose `profile_status` is `ACTIVE` and whose email is present.
4. It automatically ensures a filtered email subscription for each registered
   doctor on `medislot-<env>-doctor-notifications`, then publishes the alarm
   details only to that doctor's email address.
5. Both `ALARM` and recovery-to-`OK` state changes are emailed. Duplicate SNS
   deliveries are protected by the DispatchLog. `INSUFFICIENT_DATA` is ignored.

No doctor email address is hard-coded in CloudFormation or entered manually in
SNS. As with other MediSlot SNS email notifications, AWS requires each doctor
to confirm their email subscription once. If the subscription is still pending,
SNS will send the confirmation email but will not deliver the alarm email until
that doctor clicks **Confirm subscription**. The next alarm notification is
then delivered automatically.

The GitHub Actions deployment passes `AlarmTopicArn` into the application
stack and creates the Lambda subscription. Deploy the updated application
stack after merging/pushing these changes. In SNS, the `medislot-<env>-alarms`
topic should then show one **Lambda** subscription; doctor email subscriptions
appear under `medislot-<env>-doctor-notifications` as each recipient is
registered/first notified.

CloudWatch log group `/aws/lambda/medislot-<env>-notification` records
`CloudWatch alarm email published` for each doctor recipient and
`CloudWatch alarm email dispatched` after successful fan-out.


## Important: SNS email confirmation and retry behavior

SNS email subscriptions are not active until each recipient clicks the one-time
"Confirm subscription" link sent by AWS. The notification dispatcher now checks
the subscription ARN before publishing: `PendingConfirmation` is treated as a
retryable failure, not as a successful delivery. Confirm the patient and doctor
subscriptions in SNS. If an appointment event has already exhausted its SQS
receive attempts and moved to `medislot-dev-notifications-dlq`, redrive that DLQ
message after confirming the subscription. Check CloudWatch logs for
`SNS subscription ... is pending confirmation` and `SNS email notification published`.
