# Where to find Milestone 6 in the MediSlot UI

Milestone numbers are project checkpoints, not separate dashboards. The Milestone 6 patient features are available in the existing patient workspace:

1. Sign in as a patient.
2. In the left sidebar, find the **MILESTONE 6** label and open **Waitlists & Offers**.
3. To join a queue, open **Find doctors**, select a doctor and date, and choose **Join waitlist** on a fully booked slot.
4. Return to **Waitlists & Offers** to see your queue position. When a seat is offered, the page displays its expiry and an **Accept offer** action. Offers are exclusive for the configured hold duration (15 minutes by default).
5. To reschedule an existing booking, open **My Booking History**, select **Reschedule** on a future confirmed appointment, choose a date and an available slot of the same consultation type, and submit. The Step Functions saga keeps the original booking unless the target booking succeeds.

The doctor workspace already exposes appointment outcome actions (Completed / No Show), cancellation and refund views. Notifications are published to the SNS topics as required by the capstone brief; real email/SMS delivery is optional and disabled by default.
