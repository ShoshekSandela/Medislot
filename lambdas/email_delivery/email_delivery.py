"""SES email sender. Runs outside the VPC to reach the regional SES API."""

import html
import json
import logging
import os

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

REGION = os.environ.get("AWS_REGION", "ap-southeast-2")
ENVIRONMENT = os.environ.get("ENVIRONMENT", "dev")
FROM_EMAIL_PARAMETER = os.environ.get(
    "FROM_EMAIL_PARAMETER", f"/medislot/{ENVIRONMENT}/notifications/from-email"
)
_ssm = None
_ses = None


def _from_email():
    global _ssm
    if _ssm is None:
        _ssm = boto3.client("ssm", region_name=REGION)
    value = _ssm.get_parameter(Name=FROM_EMAIL_PARAMETER)["Parameter"]["Value"].strip()
    if not value or "@" not in value:
        raise ValueError("SES sender email parameter is empty or invalid")
    return value


def _content(event_type, role, detail, recipient_name="there"):
    labels = {
        "AppointmentBooked": "Appointment confirmed",
        "AppointmentRescheduled": "Appointment rescheduled",
        "AppointmentCancelled": "Appointment cancelled",
        "WaitlistOfferIssued": "A waitlist seat is available",
        "WaitlistOfferExpired": "Your waitlist offer has expired",
        "ReminderDue": "Upcoming appointment reminder",
    }
    subject = f"MediSlot: {labels.get(event_type, 'Appointment update')}"
    recipient_name = recipient_name or "there"
    lines = [
        f"Hello {recipient_name},",
        "",
        labels.get(event_type, "There is an update to your MediSlot account."),
    ]
    if detail.get("appointment_id") is not None:
        lines.append(f"Appointment ID: {detail['appointment_id']}")
    if detail.get("start_at_ist"):
        lines.append(f"Appointment time (IST): {detail['start_at_ist']}")
    if detail.get("interval"):
        lines.append(f"Reminder window: {detail['interval']}")
    if detail.get("status"):
        lines.append(f"Status: {detail['status']}")
    if detail.get("refund_amount") is not None:
        lines.append(f"Refund amount: {detail['refund_amount']}")
    if detail.get("offer_id"):
        lines.append(f"Waitlist offer ID: {detail['offer_id']}")
    if detail.get("expires_at"):
        lines.append(f"Offer expiry (Unix time): {detail['expires_at']}")
    lines.extend(["", "Please sign in to MediSlot to view the latest details.", "", "MediSlot Team"])
    text_body = "\n".join(lines)
    html_body = "<html><body><pre style=\"font-family:Arial,sans-serif;white-space:pre-wrap\">" + html.escape(text_body) + "</pre></body></html>"
    return subject, text_body, html_body


def lambda_handler(event, context):
    recipient = (event.get("recipient") or {}).get("email", "").strip()
    if not recipient or "@" not in recipient:
        raise ValueError("A valid recipient email is required")
    event_type = event.get("event_type", "Notification")
    role = event.get("role", "patient")
    detail = event.get("detail") or {}
    subject, text_body, html_body = _content(
        event_type, role, detail, (event.get("recipient") or {}).get("name")
    )
    global _ses
    if _ses is None:
        _ses = boto3.client("ses", region_name=REGION)
    result = _ses.send_email(
        Source=_from_email(),
        Destination={"ToAddresses": [recipient]},
        Message={
            "Subject": {"Data": subject, "Charset": "UTF-8"},
            "Body": {
                "Text": {"Data": text_body, "Charset": "UTF-8"},
                "Html": {"Data": html_body, "Charset": "UTF-8"},
            },
        },
    )
    logger.info("Email accepted by SES event=%s role=%s message_id=%s",
                event_type, role, result.get("MessageId"))
    return {"statusCode": 200, "message_id": result.get("MessageId")}
