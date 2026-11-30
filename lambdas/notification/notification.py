"""Notification dispatcher.

Input: SQS batch whose bodies are EventBridge event envelopes. Each event is
mapped to recipients; each recipient receives the existing SNS notification and
an email through Amazon SES. DispatchLog protects against duplicate delivery.
"""

import json
import logging
import os
import smtplib
import ssl
import time
from email.message import EmailMessage

import boto3
from botocore.exceptions import ClientError

from lambdas.appointment import appointment as appt
from lambdas.common import repos

logger = logging.getLogger()
logger.setLevel(logging.INFO)

REGION = appt.REGION
DISPATCH_TABLE_NAME = os.environ.get("DISPATCH_LOG_TABLE_NAME", "medislot-dev-dispatch-log")
PATIENT_TOPIC_ARN = os.environ.get("PATIENT_TOPIC_ARN", "")
DOCTOR_TOPIC_ARN = os.environ.get("DOCTOR_TOPIC_ARN", "")
EMAIL_FROM_PARAMETER = os.environ.get("EMAIL_FROM_PARAMETER", f"/medislot/{os.environ.get('ENVIRONMENT', 'dev')}/notifications/from-email")
SMTP_CREDENTIALS_PARAMETER = os.environ.get("SMTP_CREDENTIALS_PARAMETER", f"/medislot/{os.environ.get('ENVIRONMENT', 'dev')}/notifications/ses-smtp")
SMTP_HOST = f"email-smtp.{REGION}.amazonaws.com"
SMTP_PORT = 587
EMAIL_NOTIFICATIONS_ENABLED = os.environ.get("EMAIL_NOTIFICATIONS_ENABLED", "false").strip().lower() == "true"
DISPATCH_TTL_SECONDS = 7 * 24 * 60 * 60

_log = None
_sns = None
_ssm = None
_email_from = None
_smtp_credentials = None


def roles_for(detail_type, detail):
    """Recipients from the Frozen Rule Set notification table."""
    if detail_type in {"AppointmentBooked", "AppointmentRescheduled", "AppointmentCompleted", "AppointmentNoShow"}:
        return ["patient", "doctor"]
    if detail_type == "AppointmentCancelled":
        return ["patient", "doctor"]
    if detail_type in {"WaitlistOfferIssued", "WaitlistOfferExpired"}:
        # Offers contain a patient-specific action and must not be sent to the doctor.
        return ["patient"]
    if detail_type == "ReminderDue":
        return ["patient", "doctor"]
    return []


def reference_for(detail_type, detail):
    if detail_type in {"WaitlistOfferIssued", "WaitlistOfferExpired"}:
        return f"offer-{detail['offer_id']}"
    return f"appt-{detail['appointment_id']}"


def interval_for(detail_type, detail):
    return str(detail.get("interval", "EVENT")).upper()


def _topic_for(role):
    return PATIENT_TOPIC_ARN if role == "patient" else DOCTOR_TOPIC_ARN


def dispatch(detail_type, detail, *, dispatch_log=None, publish=None, send_email=None, now_epoch=None):
    """Deliver SNS and email independently so email retries never duplicate SNS.

    SNS retains the original dispatch id for backward compatibility with existing
    dispatch-log entries. Email has its own idempotency key. If SES fails after
    SNS succeeds, only the email claim is released and the SQS record is retried.
    """
    dispatch_log = dispatch_log or get_log()
    publish = publish or _sns_publish
    send_email = send_email or _send_email
    now_epoch = now_epoch or int(time.time())
    sns_sent = 0

    for role in roles_for(detail_type, detail):
        base_id = (
            f"{reference_for(detail_type, detail)}#{detail_type.upper()}#"
            f"{interval_for(detail_type, detail)}#{role}"
        )

        # Required SNS notification. Preserve the historical key so deployments
        # do not resend notifications already marked SENT by older code.
        if dispatch_log.claim(base_id, now_epoch, now_epoch + DISPATCH_TTL_SECONDS):
            try:
                publish(
                    _topic_for(role),
                    {"event": detail_type, "role": role, "detail": detail},
                    detail_type,
                )
                dispatch_log.mark_sent(base_id)
                sns_sent += 1
            except Exception:
                release = getattr(dispatch_log, "release_claim", None)
                if release:
                    release(base_id)
                raise
        else:
            logger.info("SNS notification already dispatched dispatch_id=%s", base_id)

        # Email has a separate claim. A failed email is retried from SQS without
        # republishing the SNS notification that was already delivered.
        if EMAIL_NOTIFICATIONS_ENABLED:
            email_id = f"{base_id}#EMAIL"
            if dispatch_log.claim(email_id, now_epoch, now_epoch + DISPATCH_TTL_SECONDS):
                try:
                    send_email(role, detail_type, detail)
                    dispatch_log.mark_sent(email_id)
                except Exception:
                    release = getattr(dispatch_log, "release_claim", None)
                    if release:
                        release(email_id)
                    logger.exception(
                        "Email delivery failed; SQS retry will retry email only "
                        "role=%s event=%s dispatch_id=%s",
                        role, detail_type, email_id,
                    )
                    raise
            else:
                logger.info("Email notification already dispatched dispatch_id=%s", email_id)

    if sns_sent:
        appt.emit_metric("NotificationsDispatched", sns_sent)
    return sns_sent


def _sns_publish(topic_arn, message, event_type):
    """Publish the required SNS notification. Email is delivered separately."""
    global _sns
    if not topic_arn:
        raise RuntimeError("SNS topic ARN is not configured for notification delivery")
    if _sns is None:
        _sns = boto3.client("sns", region_name=REGION)
    _sns.publish(
        TopicArn=topic_arn,
        Message=json.dumps(message, default=str),
        Subject=event_type[:99],
        MessageAttributes={"eventType": {"DataType": "String", "StringValue": event_type}},
    )


def _sender_address():
    global _email_from, _ssm
    if _email_from:
        return _email_from
    if _ssm is None:
        _ssm = boto3.client("ssm", region_name=REGION)
    try:
        response = _ssm.get_parameter(Name=EMAIL_FROM_PARAMETER, WithDecryption=True)
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        if code == "ParameterNotFound":
            raise RuntimeError(
                f"SES sender parameter is missing: {EMAIL_FROM_PARAMETER} "
                f"(region {REGION}). Run "
                f"AWS_REGION={REGION} ENVIRONMENT={os.environ.get('ENVIRONMENT', 'dev')} "
                "bash scripts/setup-email-notifications.sh from the repository root."
            ) from error
        raise
    _email_from = response["Parameter"]["Value"].strip()
    if not _email_from or "@" not in _email_from:
        raise RuntimeError("The SES sender email SSM parameter is empty or invalid")
    return _email_from


def _recipient_email(role, detail):
    """Resolve the actual recipient email from the MediSlot RDS profile tables."""
    key = "patient_id" if role == "patient" else "doctor_id"
    recipient_id = detail.get(key)
    if recipient_id is None and detail.get("appointment_id") is not None:
        parties = appt_parties(detail["appointment_id"])
        recipient_id = parties.get(key)
    if recipient_id is None:
        raise RuntimeError(f"Cannot resolve {role} id for notification")

    connection = appt.connect_db()
    try:
        with connection.cursor() as cursor:
            table = "patients" if role == "patient" else "doctors"
            id_column = "patient_id" if role == "patient" else "doctor_id"
            cursor.execute(
                f"SELECT email, first_name, last_name FROM {table} WHERE {id_column} = %s",
                (int(recipient_id),),
            )
            row = cursor.fetchone()
            if not row or not row.get("email"):
                raise RuntimeError(f"No email address found for {role} id={recipient_id}")
            return row
    finally:
        connection.close()


def _email_content(role, event_type, detail, recipient):
    labels = {
        "AppointmentBooked": "Appointment confirmed",
        "AppointmentRescheduled": "Appointment rescheduled",
        "AppointmentCancelled": "Appointment cancelled",
        "WaitlistOfferIssued": "A waitlist slot is available",
        "WaitlistOfferExpired": "Your waitlist offer has expired",
        "ReminderDue": "Appointment reminder",
        "AppointmentCompleted": "Appointment completed",
        "AppointmentNoShow": "Appointment marked as no-show",
    }
    title = labels.get(event_type, event_type.replace("_", " ").title())
    appointment_id = detail.get("appointment_id")
    offer_id = detail.get("offer_id")
    start = detail.get("start_at_ist") or detail.get("slot_time") or "Not available"
    end = detail.get("end_at_ist")
    status = detail.get("status") or detail.get("interval")
    greeting = recipient.get("first_name") or ("Patient" if role == "patient" else "Doctor")
    lines = [f"Hello {greeting},", "", title, ""]
    if appointment_id is not None:
        lines.append(f"Appointment reference: {appointment_id}")
    if offer_id is not None:
        lines.append(f"Waitlist offer reference: {offer_id}")
    lines.append(f"Date and time (IST): {start}")
    if end:
        lines.append(f"End time (IST): {end}")
    if status:
        lines.append(f"Status / reminder: {status}")
    lines.extend(["", "Please sign in to MediSlot to view the latest appointment details.", "", "MediSlot"])
    body = "\n".join(lines)
    safe_body = (body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                 .replace('"', "&quot;").replace("'", "&#39;").replace("\n", "<br>"))
    return title, body, f"<html><body>{safe_body}</body></html>"


def _smtp_authentication():
    """Load SES SMTP credentials from an encrypted SSM SecureString parameter."""
    global _smtp_credentials, _ssm
    if _smtp_credentials:
        return _smtp_credentials
    if _ssm is None:
        _ssm = boto3.client("ssm", region_name=REGION)
    try:
        response = _ssm.get_parameter(Name=SMTP_CREDENTIALS_PARAMETER, WithDecryption=True)
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        if code == "ParameterNotFound":
            raise RuntimeError(
                f"SES SMTP credentials parameter is missing: {SMTP_CREDENTIALS_PARAMETER} "
                f"(region {REGION}). Run "
                f"AWS_REGION={REGION} ENVIRONMENT={os.environ.get('ENVIRONMENT', 'dev')} "
                "bash scripts/setup-email-notifications.sh from the repository root."
            ) from error
        raise
    try:
        credentials = json.loads(response["Parameter"]["Value"])
        username = credentials["username"].strip()
        password = credentials["password"].strip()
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise RuntimeError("SES SMTP SSM parameter must contain JSON username and password") from error
    if not username or not password:
        raise RuntimeError("SES SMTP username/password are empty")
    _smtp_credentials = (username, password)
    return _smtp_credentials


def _send_email(role, event_type, detail):
    recipient = _recipient_email(role, detail)
    subject, text_body, html_body = _email_content(role, event_type, detail, recipient)
    message = EmailMessage()
    message["Subject"] = f"MediSlot: {subject}"
    message["From"] = _sender_address()
    message["To"] = recipient["email"]
    message.set_content(text_body)
    message.add_alternative(html_body, subtype="html")
    username, password = _smtp_authentication()
    tls_context = ssl.create_default_context()
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as smtp:
        smtp.ehlo()
        smtp.starttls(context=tls_context)
        smtp.ehlo()
        smtp.login(username, password)
        smtp.send_message(message)
    logger.info("Email accepted by SES SMTP role=%s event=%s recipient=%s",
                role, event_type, recipient["email"])



def get_log():
    global _log
    if _log is None:
        _log = repos.DynamoDispatchLog(boto3.resource("dynamodb", region_name=REGION).Table(DISPATCH_TABLE_NAME))
    return _log


def lambda_handler(event, context):
    failures = []
    for record in event.get("Records", []):
        try:
            envelope = json.loads(record["body"])
            detail_type = envelope["detail-type"]
            detail = envelope.get("detail") or {}
            if detail_type == "AppointmentCancelled" and "patient_id" not in detail:
                detail = {**detail, **appt_parties(detail["appointment_id"])}
            dispatch(detail_type, detail)
        except Exception:
            logger.exception("Notification failed messageId=%s", record.get("messageId"))
            failures.append({"itemIdentifier": record.get("messageId")})
    return {"batchItemFailures": failures}


def appt_parties(appointment_id):
    connection = appt.connect_db()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT patient_id, doctor_id FROM appointments WHERE appointment_id = %s",
                           (int(appointment_id),))
            row = cursor.fetchone() or {}
            return {"patient_id": row.get("patient_id"), "doctor_id": row.get("doctor_id")}
    finally:
        connection.close()
