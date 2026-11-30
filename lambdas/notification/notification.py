"""Notification dispatcher.

Input: SQS batch whose bodies are EventBridge event envelopes. Each event is
mapped to recipients, and each recipient receives a formatted email through
Amazon SNS (filtered per-person email subscriptions, see
lambdas/common/sns_email.py). DispatchLog protects against duplicate delivery.

The optional Amazon SES path below is kept but disabled by default
(EMAIL_NOTIFICATIONS_ENABLED=false).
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
from lambdas.common import repos, sns_email
from lambdas.notification import email_templates

logger = logging.getLogger()
logger.setLevel(logging.INFO)

REGION = appt.REGION
DISPATCH_TABLE_NAME = os.environ.get("DISPATCH_LOG_TABLE_NAME", "medislot-dev-dispatch-log")
PATIENT_TOPIC_ARN = os.environ.get("PATIENT_TOPIC_ARN", "")
DOCTOR_TOPIC_ARN = os.environ.get("DOCTOR_TOPIC_ARN", "")
EMAIL_FROM_PARAMETER = os.environ.get("EMAIL_FROM_PARAMETER", f"/medislot/{os.environ.get('ENVIRONMENT', 'dev')}/notifications/from-email")
SMTP_CREDENTIALS_PARAMETER = os.environ.get("SMTP_CREDENTIALS_PARAMETER", f"/medislot/{os.environ.get('ENVIRONMENT', 'dev')}/notifications/ses-smtp")
# Preferred configuration (set by CloudFormation from GitHub secrets):
EMAIL_FROM_ADDRESS = os.environ.get("EMAIL_FROM_ADDRESS", "").strip()
SMTP_CREDENTIALS_SECRET_ARN = os.environ.get("SMTP_CREDENTIALS_SECRET_ARN", "").strip()
SMTP_HOST = f"email-smtp.{REGION}.amazonaws.com"
SMTP_PORT = 587
EMAIL_NOTIFICATIONS_ENABLED = os.environ.get("EMAIL_NOTIFICATIONS_ENABLED", "false").strip().lower() == "true"
DISPATCH_TTL_SECONDS = 7 * 24 * 60 * 60
# After a configuration error, wait this long before reading SSM again so a
# batch of messages does not hammer SSM while email is not configured.
CONFIG_RECHECK_SECONDS = 300

_log = None
_sns = None
_ssm = None
_email_from = None
_smtp_credentials = None
_secrets = None
_config_error = None
_config_error_until = 0


class NonRetryableEmailError(RuntimeError):
    """An email failure that an SQS retry cannot fix."""


class EmailConfigurationError(NonRetryableEmailError):
    """Email delivery is not configured (missing/invalid SSM parameters).

    Retrying the SQS message cannot succeed until an operator fixes the
    configuration, so the dispatcher skips the email (SNS is still delivered)
    instead of returning the record for retry and filling the logs with
    tracebacks every visibility timeout.
    """


def _setup_hint():
    return (
        "Add SES_SENDER_EMAIL, SES_SMTP_USERNAME and SES_SMTP_PASSWORD to the GitHub "
        "repository secrets and redeploy, or run "
        f"AWS_REGION={REGION} ENVIRONMENT={os.environ.get('ENVIRONMENT', 'dev')} "
        "bash scripts/setup-email-notifications.sh (same AWS account and region as this Lambda)."
    )


def _remember_config_error(error):
    global _config_error, _config_error_until
    _config_error = error
    _config_error_until = time.time() + CONFIG_RECHECK_SECONDS
    return error


def _raise_cached_config_error():
    global _config_error
    if _config_error is not None:
        if time.time() < _config_error_until:
            raise _config_error
        _config_error = None


def roles_for(detail_type, detail):
    """Recipients from the Frozen Rule Set notification table."""
    if detail_type in {"AppointmentBooked", "AppointmentRescheduled", "AppointmentCompleted", "AppointmentNoShow"}:
        return ["patient", "doctor"]
    if detail_type == "AppointmentCancelled":
        return ["patient", "doctor"]
    if detail_type in {"WaitlistOfferIssued", "WaitlistOfferExpired", "WaitlistJoined"}:
        # Waitlist messages are patient-specific and must not be sent to the doctor.
        return ["patient"]
    if detail_type == "ReminderDue":
        return ["patient", "doctor"]
    return []


def reference_for(detail_type, detail):
    if detail_type == "WaitlistJoined":
        return f"waitlist-{detail['patient_id']}-{detail['slot_id']}-{detail.get('joined_at', '')}"
    if detail_type in {"WaitlistOfferIssued", "WaitlistOfferExpired"}:
        return f"offer-{detail['offer_id']}"
    return f"appt-{detail['appointment_id']}"


def interval_for(detail_type, detail):
    # Each reschedule of the same appointment is a separate notification.
    # Without the count, the 2nd reschedule reused the 1st one's dispatch id and
    # was silently skipped as "already dispatched".
    if detail_type == "AppointmentRescheduled" and detail.get("reschedule_count") is not None:
        return f"R{int(detail['reschedule_count'])}"
    return str(detail.get("interval", "EVENT")).upper()


def _topic_for(role):
    return PATIENT_TOPIC_ARN if role == "patient" else DOCTOR_TOPIC_ARN


def dispatch(detail_type, detail, *, dispatch_log=None, publish=None, send_email=None, now_epoch=None):
    """Deliver SNS and email independently so email retries never duplicate SNS.

    SNS retains the original dispatch id for backward compatibility with existing
    dispatch-log entries. Email has its own idempotency key. If SES fails after
    SNS succeeds, only the email claim is released and the SQS record is retried.
    Failures that a retry cannot fix (missing SSM configuration, rejected SMTP
    credentials, SES permanent rejections) are logged once as a warning and
    skipped so the record is not retried until it reaches the DLQ.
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
                except NonRetryableEmailError as error:
                    release = getattr(dispatch_log, "release_claim", None)
                    if release:
                        release(email_id)
                    logger.warning(
                        "Email skipped (not retried): %s "
                        "role=%s event=%s dispatch_id=%s",
                        error, role, detail_type, email_id,
                    )
                    try:
                        appt.emit_metric("EmailDeliverySkipped", 1)
                    except Exception:  # metrics must never block notifications
                        logger.debug("EmailDeliverySkipped metric failed", exc_info=True)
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
    """Deliver one notification to one person by email through Amazon SNS.

    The message is the readable email text (same template as before). The
    ``recipient`` message attribute matches only that person's filtered email
    subscription, which is created automatically if it does not exist yet.
    """
    global _sns
    if not topic_arn:
        raise RuntimeError("SNS topic ARN is not configured for notification delivery")
    if _sns is None:
        _sns = boto3.client("sns", region_name=REGION)
    role = message["role"]
    detail = message.get("detail") or {}
    recipient, summary = _email_context(role, detail)
    email = sns_email.normalise_email(recipient["email"])
    sns_email.ensure_subscription(_sns, topic_arn, email, dispatch_log=get_log(), now_epoch=int(time.time()))
    subject, text_body, _ = _email_content(role, event_type, detail, recipient, summary)
    _sns.publish(
        TopicArn=topic_arn,
        Subject=sns_email.sns_subject(subject),
        Message=text_body,
        MessageAttributes={
            "eventType": {"DataType": "String", "StringValue": event_type},
            "recipient": {"DataType": "String", "StringValue": email},
            "role": {"DataType": "String", "StringValue": role},
        },
    )
    logger.info("SNS email notification published role=%s event=%s recipient=%s", role, event_type, email)


def _sender_address():
    global _email_from, _ssm
    if _email_from:
        return _email_from
    if EMAIL_FROM_ADDRESS:
        if "@" not in EMAIL_FROM_ADDRESS:
            raise _remember_config_error(EmailConfigurationError(
                f"EMAIL_FROM_ADDRESS is not an email address. {_setup_hint()}"))
        _email_from = EMAIL_FROM_ADDRESS
        return _email_from
    _raise_cached_config_error()
    if _ssm is None:
        _ssm = boto3.client("ssm", region_name=REGION)
    try:
        response = _ssm.get_parameter(Name=EMAIL_FROM_PARAMETER, WithDecryption=True)
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        if code == "ParameterNotFound":
            raise _remember_config_error(EmailConfigurationError(
                f"SES sender parameter is missing: {EMAIL_FROM_PARAMETER} (region {REGION}). {_setup_hint()}"
            )) from error
        raise
    value = response["Parameter"]["Value"].strip()
    if not value or "@" not in value:
        raise _remember_config_error(EmailConfigurationError(
            f"SES sender parameter {EMAIL_FROM_PARAMETER} is empty or not an email address. {_setup_hint()}"
        ))
    _email_from = value
    return _email_from


SUMMARY_SQL = """
    SELECT a.appointment_id, a.start_at_ist, a.end_at_ist, a.status, a.consultation_fee,
           a.reschedule_count,
           p.first_name AS patient_first_name, p.last_name AS patient_last_name,
           d.first_name AS doctor_first_name, d.last_name AS doctor_last_name,
           h.hospital_name, h.branch_name, h.city,
           ct.type_name AS consultation_type, ct.duration_minutes,
           (SELECT GROUP_CONCAT(s.specialisation_name ORDER BY s.specialisation_name SEPARATOR ', ')
              FROM doctor_specialisations ds
              JOIN specialisations s ON s.specialisation_id = ds.specialisation_id
             WHERE ds.doctor_id = a.doctor_id) AS specialisations
      FROM appointments a
      JOIN patients p ON p.patient_id = a.patient_id
      JOIN doctors d ON d.doctor_id = a.doctor_id
      JOIN hospitals h ON h.hospital_id = a.hospital_id
      JOIN consultation_types ct ON ct.consultation_type_id = a.consultation_type_id
     WHERE a.appointment_id = %s
"""


def _email_context(role, detail):
    """Resolve the recipient and the appointment summary from RDS (one connection)."""
    key = "patient_id" if role == "patient" else "doctor_id"
    recipient_id = detail.get(key)
    if recipient_id is None and detail.get("appointment_id") is not None:
        recipient_id = appt_parties(detail["appointment_id"]).get(key)
    if recipient_id is None:
        raise RuntimeError(f"Cannot resolve {role} id for notification")

    connection = appt.connect_db()
    try:
        with connection.cursor() as cursor:
            table = "patients" if role == "patient" else "doctors"
            cursor.execute(
                f"SELECT email, first_name, last_name FROM {table} WHERE {key} = %s",
                (int(recipient_id),),
            )
            recipient = cursor.fetchone()
            if not recipient or not recipient.get("email"):
                raise RuntimeError(f"No email address found for {role} id={recipient_id}")
            summary = {}
            if detail.get("appointment_id") is not None:
                try:
                    cursor.execute(SUMMARY_SQL, (int(detail["appointment_id"]),))
                    summary = cursor.fetchone() or {}
                except Exception:
                    # The email is still useful without the enriched details.
                    logger.warning("Appointment summary lookup failed appointment_id=%s",
                                   detail.get("appointment_id"), exc_info=True)
                    summary = {}
            return recipient, summary
    finally:
        connection.close()


def _email_content(role, event_type, detail, recipient, summary=None):
    """Return (subject, text_body, html_body)."""
    return email_templates.build_email(role, event_type, detail, recipient, summary)


def _smtp_from_secret():
    """Load SES SMTP credentials from the Secrets Manager secret CloudFormation created."""
    global _secrets
    if _secrets is None:
        _secrets = boto3.client("secretsmanager", region_name=REGION)
    try:
        value = _secrets.get_secret_value(SecretId=SMTP_CREDENTIALS_SECRET_ARN)["SecretString"]
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            raise _remember_config_error(EmailConfigurationError(
                f"SES SMTP secret {SMTP_CREDENTIALS_SECRET_ARN} was not found. {_setup_hint()}")) from error
        raise
    return value, "the SES SMTP secret"


def _smtp_authentication():
    """Load SES SMTP credentials (Secrets Manager first, then SSM SecureString)."""
    global _smtp_credentials, _ssm
    if _smtp_credentials:
        return _smtp_credentials
    _raise_cached_config_error()
    if SMTP_CREDENTIALS_SECRET_ARN:
        raw, source = _smtp_from_secret()
        return _parse_smtp_credentials(raw, source)
    if _ssm is None:
        _ssm = boto3.client("ssm", region_name=REGION)
    try:
        response = _ssm.get_parameter(Name=SMTP_CREDENTIALS_PARAMETER, WithDecryption=True)
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        if code == "ParameterNotFound":
            raise _remember_config_error(EmailConfigurationError(
                f"SES SMTP credentials parameter is missing: {SMTP_CREDENTIALS_PARAMETER} "
                f"(region {REGION}). {_setup_hint()}"
            )) from error
        raise
    return _parse_smtp_credentials(response["Parameter"]["Value"], SMTP_CREDENTIALS_PARAMETER)


def _parse_smtp_credentials(raw, source):
    global _smtp_credentials
    try:
        credentials = json.loads(raw)
        username = credentials["username"].strip()
        password = credentials["password"].strip()
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError) as error:
        raise _remember_config_error(EmailConfigurationError(
            f"{source} must be JSON with username and password. {_setup_hint()}"
        )) from error
    if not username or not password:
        raise _remember_config_error(EmailConfigurationError(
            f"SES SMTP username/password in {source} are empty. {_setup_hint()}"
        ))
    _smtp_credentials = (username, password)
    return _smtp_credentials


def _send_email(role, event_type, detail):
    # Resolve configuration first: a missing parameter fails fast without a DB call.
    sender = _sender_address()
    username, password = _smtp_authentication()
    recipient, summary = _email_context(role, detail)
    subject, text_body, html_body = _email_content(role, event_type, detail, recipient, summary)
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = f"MediSlot <{sender}>"
    message["To"] = recipient["email"]
    message.set_content(text_body)
    message.add_alternative(html_body, subtype="html")
    tls_context = ssl.create_default_context()
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as smtp:
            smtp.ehlo()
            smtp.starttls(context=tls_context)
            smtp.ehlo()
            smtp.login(username, password)
            smtp.send_message(message)
    except smtplib.SMTPAuthenticationError as error:
        # Wrong SMTP credentials will not fix themselves on retry.
        global _smtp_credentials
        _smtp_credentials = None
        raise _remember_config_error(EmailConfigurationError(
            f"SES rejected the SMTP credentials in {SMTP_CREDENTIALS_PARAMETER}. "
            f"Create new SES SMTP credentials in {REGION}. {_setup_hint()}"
        )) from error
    except (smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError) as error:
        smtp_code = getattr(error, "smtp_code", None)
        if smtp_code is None and isinstance(error, smtplib.SMTPRecipientsRefused):
            smtp_code = min((code for code, _ in error.recipients.values()), default=None)
        if smtp_code is not None and 500 <= int(smtp_code) < 600:
            # e.g. 554 "Email address is not verified" while SES is in the sandbox.
            raise NonRetryableEmailError(
                f"SES permanently rejected the message (SMTP {smtp_code}) for {recipient['email']}. "
                f"Verify the sender identity in SES {REGION}; while SES is in the sandbox the "
                "recipient address must be verified too. Detail: "
                f"{getattr(error, 'smtp_error', b'')!r}"
            ) from error
        raise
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
