"""Notification dispatcher.

Input: SQS batch whose bodies are EventBridge event envelopes. Each event is
mapped to recipients, and each recipient receives a formatted email through
Amazon SNS (filtered per-person email subscriptions, see
lambdas/common/sns_email.py). DispatchLog protects against duplicate delivery.
"""

import json
import logging
import os
import time

import boto3

from lambdas.appointment import appointment as appt
from lambdas.common import repos, sns_email
from lambdas.notification import email_templates

logger = logging.getLogger()
logger.setLevel(logging.INFO)

REGION = appt.REGION
DISPATCH_TABLE_NAME = os.environ.get("DISPATCH_LOG_TABLE_NAME", "medislot-dev-dispatch-log")
PATIENT_TOPIC_ARN = os.environ.get("PATIENT_TOPIC_ARN", "")
DOCTOR_TOPIC_ARN = os.environ.get("DOCTOR_TOPIC_ARN", "")
DISPATCH_TTL_SECONDS = 7 * 24 * 60 * 60
ALARM_DISPATCH_TTL_SECONDS = 30 * 24 * 60 * 60

_log = None
_sns = None


def roles_for(detail_type, detail):
    """Recipients from the Frozen Rule Set notification table."""
    if detail_type in {"AppointmentBooked", "AppointmentRescheduled", "AppointmentCompleted", "AppointmentNoShow"}:
        return ["patient", "doctor"]
    if detail_type == "AppointmentCancelled":
        return ["patient", "doctor"]
    if detail_type in {"WaitlistOfferIssued", "WaitlistOfferExpired", "WaitlistJoined",
                       "WaitlistCancelledByDoctor"}:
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
    if detail_type == "WaitlistCancelledByDoctor":
        # One email per waitlist entry, however often the clean-up is retried.
        return f"waitlist-cancel-{detail['patient_id']}-{detail['waitlist_sort_key']}"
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


def dispatch(detail_type, detail, *, dispatch_log=None, publish=None, now_epoch=None):
    """Publish one SNS email notification per recipient, exactly once.

    Each recipient has its own dispatch-log claim, so an SQS retry after a
    partial failure only re-sends to the recipients that were not delivered.
    """
    dispatch_log = dispatch_log or get_log()
    publish = publish or _sns_publish
    now_epoch = now_epoch or int(time.time())
    sns_sent = 0

    for role in roles_for(detail_type, detail):
        dispatch_id = (
            f"{reference_for(detail_type, detail)}#{detail_type.upper()}#"
            f"{interval_for(detail_type, detail)}#{role}"
        )
        if not dispatch_log.claim(dispatch_id, now_epoch, now_epoch + DISPATCH_TTL_SECONDS):
            logger.info("SNS notification already dispatched dispatch_id=%s", dispatch_id)
            continue
        try:
            publish(
                _topic_for(role),
                {"event": detail_type, "role": role, "detail": detail},
                detail_type,
            )
            dispatch_log.mark_sent(dispatch_id)
            sns_sent += 1
        except Exception:
            release = getattr(dispatch_log, "release_claim", None)
            if release:
                release(dispatch_id)
            raise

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
    sns_email.ensure_subscription(_sns, topic_arn, email)
    subject, text_body = _email_content(role, event_type, detail, recipient, summary)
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
    """Return (subject, text_body) for the SNS email."""
    return email_templates.build_email(role, event_type, detail, recipient, summary)


def get_log():
    global _log
    if _log is None:
        _log = repos.DynamoDispatchLog(boto3.resource("dynamodb", region_name=REGION).Table(DISPATCH_TABLE_NAME))
    return _log


def _active_doctors():
    """Return registered email recipients for operational alarm notifications."""
    connection = appt.connect_db()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT doctor_id, email, first_name, last_name
                     FROM doctors
                    WHERE profile_status = 'ACTIVE'
                      AND email IS NOT NULL AND TRIM(email) <> ''
                    ORDER BY doctor_id"""
            )
            return cursor.fetchall() or []
    finally:
        connection.close()


def _alarm_text(alarm):
    name = alarm.get("AlarmName") or "MediSlot CloudWatch alarm"
    state = alarm.get("NewStateValue") or alarm.get("StateValue") or "UNKNOWN"
    reason = alarm.get("NewStateReason") or alarm.get("StateReason") or "No state reason was provided."
    description = alarm.get("AlarmDescription") or ""
    region = alarm.get("Region") or REGION
    changed = alarm.get("StateChangeTime") or "Unknown"
    metric = alarm.get("Trigger") or {}
    metric_name = metric.get("MetricName")
    namespace = metric.get("Namespace")
    lines = [
        "MediSlot operational alert",
        "",
        f"Alarm: {name}",
        f"State: {state}",
        f"Description: {description or 'Not provided'}",
        f"Reason: {reason}",
        f"Metric: {namespace}/{metric_name}" if namespace or metric_name else "Metric: See CloudWatch alarm details",
        f"Region: {region}",
        f"State changed at: {changed}",
    ]
    alarm_arn = alarm.get("AlarmArn")
    if alarm_arn:
        lines.extend(["", f"Open in AWS CloudWatch: https://{region}.console.aws.amazon.com/cloudwatch/home?region={region}#alarmsV2:alarm/{name}"])
    lines.extend(["", "This is an automated MediSlot system alert. Please review the CloudWatch alarm and follow the operational runbook."])
    return name, state, "\n".join(lines)


def dispatch_alarm(alarm, *, doctors=None, dispatch_log=None, publish=None, now_epoch=None):
    """Email CloudWatch alarm state changes to every active doctor's registered email."""
    state = str(alarm.get("NewStateValue") or alarm.get("StateValue") or "UNKNOWN").upper()
    if state not in {"ALARM", "OK"}:
        logger.info("Skipping CloudWatch alarm state=%s alarm=%s", state, alarm.get("AlarmName"))
        return 0

    doctors = _active_doctors() if doctors is None else doctors
    dispatch_log = dispatch_log or get_log()
    now_epoch = int(time.time()) if now_epoch is None else int(now_epoch)
    publish = publish or _publish_alarm_email
    alarm_name, state, body = _alarm_text(alarm)
    identity = "|".join((
        str(alarm.get("AlarmArn") or alarm_name),
        state,
        str(alarm.get("StateChangeTime") or alarm.get("StateUpdatedTimestamp") or "unknown"),
    ))
    sent = 0
    for doctor in doctors:
        email = sns_email.normalise_email(doctor.get("email"))
        doctor_id = doctor.get("doctor_id")
        if not email or doctor_id is None:
            continue
        dispatch_id = f"CLOUDWATCH#{identity}#DOCTOR#{int(doctor_id)}"
        if not dispatch_log.claim(dispatch_id, now_epoch, now_epoch + ALARM_DISPATCH_TTL_SECONDS):
            continue
        try:
            publish(email, alarm_name, state, body)
            dispatch_log.mark_sent(dispatch_id)
            sent += 1
        except Exception:
            release = getattr(dispatch_log, "release_claim", None)
            if release:
                release(dispatch_id)
            raise

    if sent:
        logger.info("CloudWatch alarm email dispatched alarm=%s state=%s doctor_count=%s", alarm_name, state, sent)
    else:
        logger.warning("No active doctor email recipients for CloudWatch alarm=%s", alarm_name)
    return sent


def _publish_alarm_email(email, alarm_name, state, body):
    """Publish through the filtered doctor SNS topic; no manual email entry is needed."""
    global _sns
    if not DOCTOR_TOPIC_ARN:
        raise RuntimeError("DOCTOR_TOPIC_ARN is not configured for alarm email delivery")
    if _sns is None:
        _sns = boto3.client("sns", region_name=REGION)
    email = sns_email.normalise_email(email)
    sns_email.ensure_subscription(_sns, DOCTOR_TOPIC_ARN, email)
    subject = f"MediSlot {state}: {alarm_name}"
    _sns.publish(
        TopicArn=DOCTOR_TOPIC_ARN,
        Subject=sns_email.sns_subject(subject),
        Message=body,
        MessageAttributes={
            "eventType": {"DataType": "String", "StringValue": "CloudWatchAlarm"},
            "recipient": {"DataType": "String", "StringValue": email},
            "role": {"DataType": "String", "StringValue": "doctor"},
        },
    )
    logger.info("CloudWatch alarm email published alarm=%s state=%s recipient=%s", alarm_name, state, email)


def lambda_handler(event, context):
    # CloudWatch alarm SNS notifications arrive directly through an SNS trigger.
    sns_records = [record for record in event.get("Records", []) if "Sns" in record]
    if sns_records:
        for record in sns_records:
            try:
                alarm = json.loads(record["Sns"].get("Message") or "{}")
                dispatch_alarm(alarm)
            except Exception:
                logger.exception("CloudWatch alarm email dispatch failed")
                raise
        return {"alarms_processed": len(sns_records)}

    # Appointment/waitlist notifications continue to arrive through SQS.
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
