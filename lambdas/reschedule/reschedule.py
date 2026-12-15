"""Reschedule saga operations, one per Step Functions task.

The state machine (statemachines/reschedule-saga.asl.json) calls lambda_handler
with {"operation": <name>, "input": <state>}. Order of operations:

  validate -> claim_target -> release_original -> commit_appointment
           -> publish_rescheduled

Compensation when release_original fails:  compensate_target.
Compensation when commit_appointment fails: reclaim_original, then compensate_target.
If the reclaim fails the run ends as ReconciliationRequired (seat counts need a repair).

Each seat change carries a token derived from appointment id and reschedule
count, so a retried task never applies the same change twice.
"""

import logging
import os
from datetime import datetime, timedelta

import boto3

from lambdas.appointment import appointment as appt
from lambdas.common import seats
from lambdas.common.settings import get_setting

logger = logging.getLogger()
logger.setLevel(logging.INFO)

REGION = appt.REGION
SLOTS_TABLE_NAME = os.environ.get("SLOTS_TABLE_NAME", "medislot-dev-slots")
# Business rule: an appointment can be rescheduled at most twice. This is a
# fixed product rule, not a tunable setting, so it is not read from SSM.
MAX_RESCHEDULES_PER_APPOINTMENT = 2
RESCHEDULE_LIMIT_MESSAGE = (
    f"This appointment has already been rescheduled {MAX_RESCHEDULES_PER_APPOINTMENT} times, "
    "which is the maximum allowed. Please cancel it and book a new appointment instead."
)
_store = None


class RescheduleRejected(Exception):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


def get_store():
    global _store
    if _store is None:
        _store = seats.DynamoSlotStore(boto3.resource("dynamodb", region_name=REGION).Table(SLOTS_TABLE_NAME))
    return _store


def set_store(store):
    """Test seam: inject an in-memory slot store."""
    global _store
    _store = store


def validate(state):
    patient_id = int(state["patient_id"])
    appointment_id = int(state["appointment_id"])
    target_slot_time, target_start = appt.normalise_slot_time(state.get("target_slot_time"))

    connection = appt.connect_db()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM appointments WHERE appointment_id = %s", (appointment_id,))
            row = cursor.fetchone()
    finally:
        connection.close()

    if not row or int(row["patient_id"]) != patient_id:
        raise RescheduleRejected(404, "Appointment was not found")
    if str(row["status"]).upper() != "CONFIRMED":
        raise RescheduleRejected(409, "Only confirmed appointments can be rescheduled")

    now = datetime.now(appt.IST).replace(tzinfo=None)
    cutoff_hours = get_setting("reschedule/cutoff-hours", 6)
    if row["start_at_ist"] - now <= timedelta(hours=cutoff_hours):
        raise RescheduleRejected(409, f"Rescheduling is allowed only more than {cutoff_hours} hours before your appointment.")
    if int(row["reschedule_count"] or 0) >= MAX_RESCHEDULES_PER_APPOINTMENT:
        raise RescheduleRejected(409, RESCHEDULE_LIMIT_MESSAGE)
    if target_start <= now:
        raise RescheduleRejected(409, "The target slot is in the past")

    doctor_id = int(row["doctor_id"])
    original_slot_time = appt.appointment_slot_time(row)
    original_key = {"doctorId": str(doctor_id), "slotTime": original_slot_time}
    target_key = {"doctorId": str(doctor_id), "slotTime": target_slot_time}
    if target_key == original_key:
        raise RescheduleRejected(409, "The appointment is already booked into that slot")

    target = get_store().get(target_key)
    if target is None:
        raise RescheduleRejected(409, "The target slot was not found")
    if str(target.get("consultationTypeId")) != str(row["consultation_type_id"]):
        raise RescheduleRejected(409, "The target slot must use the same consultation type")
    if target.get("isBlackout") is True or str(target.get("status", "")).upper() in seats.BLOCKED_STATUSES:
        raise RescheduleRejected(409, "The target slot is unavailable")
    _, target_end = appt.normalise_slot_time(target.get("endTime"))

    connection = appt.connect_db()
    try:
        with connection.cursor() as cursor:
            appt.enforce_weekly_doctor_limit(cursor, patient_id, doctor_id, target_start,
                                             exclude_appointment_id=appointment_id)
    except appt.ApiError as error:
        raise RescheduleRejected(error.status_code, error.message)
    finally:
        connection.close()

    return {
        "appointment_id": appointment_id,
        "patient_id": patient_id,
        "doctor_id": doctor_id,
        "reschedule_count": int(row["reschedule_count"]),
        "consultation_type_id": int(row["consultation_type_id"]),
        "original_slot_id": str(row["slot_id"]),
        "original_key": original_key,
        "target_key": target_key,
        "target_slot_id": str(target["slotId"]),
        "target_hospital_id": int(target["hospitalId"]),
        "target_start": target_start.isoformat(),
        "target_end": target_end.isoformat(),
        "consultation_fee": str(row["consultation_fee"]),
    }


def claim_target(record):
    hop = record["reschedule_count"] + 1
    applied = seats.book_seat(get_store(), record["target_key"],
                              f"claim:{record['appointment_id']}:{hop}")
    return {"claimed": True, "applied": applied}


def release_original(record):
    applied = seats.release_booked(get_store(), record["original_key"],
                                   f"release:{record['appointment_id']}:{record['reschedule_count']}")
    return {"released": True, "applied": applied}


def commit_appointment(record):
    appointment_id = record["appointment_id"]
    hop = record["reschedule_count"] + 1
    connection = appt.connect_db()
    try:
        with connection.cursor() as cursor:
            # Lock the patient first (same order as booking) so the weekly
            # per-doctor count cannot race a concurrent booking.
            cursor.execute("SELECT patient_id FROM patients WHERE patient_id = %s FOR UPDATE",
                           (record["patient_id"],))
            # Lock the appointment row. Patient appointments may overlap across doctors.
            cursor.execute(
                "SELECT slot_id, reschedule_count, status FROM appointments WHERE appointment_id = %s FOR UPDATE",
                (appointment_id,),
            )
            row = cursor.fetchone()
            if not row:
                raise RescheduleRejected(404, "Appointment was not found")
            if str(row["slot_id"]) == record["target_slot_id"] and int(row["reschedule_count"]) == hop:
                connection.commit()
                return {"committed": True, "replayed": True}
            if (str(row["status"]).upper() != "CONFIRMED"
                    or str(row["slot_id"]) != record["original_slot_id"]
                    or int(row["reschedule_count"]) != record["reschedule_count"]):
                raise RescheduleRejected(409, "The appointment changed during rescheduling")
            if int(row["reschedule_count"]) >= MAX_RESCHEDULES_PER_APPOINTMENT:
                raise RescheduleRejected(409, RESCHEDULE_LIMIT_MESSAGE)
            try:
                appt.enforce_weekly_doctor_limit(
                    cursor, record["patient_id"], record["doctor_id"],
                    datetime.fromisoformat(record["target_start"]),
                    exclude_appointment_id=appointment_id,
                )
            except appt.ApiError as error:
                raise RescheduleRejected(error.status_code, error.message)
            cursor.execute(
                """UPDATE appointments
                   SET slot_id = %s, hospital_id = %s, start_at_ist = %s, end_at_ist = %s,
                       reschedule_count = reschedule_count + 1, updated_at = CURRENT_TIMESTAMP
                   WHERE appointment_id = %s AND status = 'CONFIRMED' AND reschedule_count = %s
                     AND reschedule_count < %s""",
                (
                    record["target_slot_id"], record["target_hospital_id"],
                    datetime.fromisoformat(record["target_start"]), datetime.fromisoformat(record["target_end"]),
                    appointment_id, record["reschedule_count"], MAX_RESCHEDULES_PER_APPOINTMENT,
                ),
            )
            if cursor.rowcount != 1:
                raise RescheduleRejected(409, "The appointment changed during rescheduling")
        connection.commit()
        return {"committed": True, "replayed": False}
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def publish_rescheduled(record):
    appt.emit_metric("ReschedulesSucceeded", 1)
    rescheduled_published = appt.publish_event("AppointmentRescheduled", {
        "appointment_id": record["appointment_id"],
        "patient_id": record["patient_id"],
        "doctor_id": record["doctor_id"],
        "slot_id": record["target_slot_id"],
        "previous_slot_id": record["original_slot_id"],
        "start_at_ist": record["target_start"],
        "end_at_ist": record["target_end"],
        "reschedule_count": record["reschedule_count"] + 1,
    })
    if rescheduled_published is False:
        raise RuntimeError("Could not publish AppointmentRescheduled event; retry the saga task")
    # The original seat was released earlier in the saga; offer it to the
    # waitlist exactly as a cancellation does (15-minute hold, then the next
    # patient). The token is unique per reschedule hop, so a retried step never
    # holds a second seat, and a later cancel of this appointment still counts.
    seat_freed = appt.publish_event("SlotSeatFreed", {
        "slot_id": record["original_slot_id"],
        "doctor_id": record["doctor_id"],
        "slot_time": record["original_key"]["slotTime"],
        "appointment_id": record["appointment_id"],
        "freed_seats": 1,
        "hold_token": f"rescheduled:{record['appointment_id']}:{record['reschedule_count']}",
    })
    if seat_freed is False:
        # Do not silently finish the saga with a released but unoffered seat.
        # The unique hold_token makes redelivery/retry safe.
        raise RuntimeError("Could not publish SlotSeatFreed event; retry the saga task")
    return {"published": True, "seat_freed_published": True}


def compensate_target(record):
    hop = record["reschedule_count"] + 1
    applied = seats.release_booked(get_store(), record["target_key"],
                                   f"undo:{record['appointment_id']}:{hop}")
    appt.emit_metric("ReschedulesCompensated", 1)
    return {"compensated": True, "applied": applied}


def reclaim_original(record):
    applied = seats.book_seat(get_store(), record["original_key"],
                              f"reclaim:{record['appointment_id']}:{record['reschedule_count']}")
    return {"reclaimed": True, "applied": applied}


def mark_reconciliation_required(record):
    """Called by the state machine when compensation itself could not finish."""
    appt.emit_metric("ReschedulesNeedReconciliation", 1)
    logger.error("RESCHEDULE RECONCILIATION REQUIRED appointment_id=%s", record["appointment_id"])
    return {"reconciliation_required": True}


OPERATIONS = {
    "claim_target": claim_target,
    "release_original": release_original,
    "commit_appointment": commit_appointment,
    "publish_rescheduled": publish_rescheduled,
    "compensate_target": compensate_target,
    "reclaim_original": reclaim_original,
    "mark_reconciliation_required": mark_reconciliation_required,
}


def lambda_handler(event, context):
    if event.get("httpMethod"):
        # API Gateway entry point (PATCH /appointments/{id}). Identity comes from the authorizer.
        from lambdas.appointment.appointment import get_auth, ApiError, get_path, response
        request_id = getattr(context, "aws_request_id", "unknown")
        patient_id, role = get_auth(event)
        logger.info("RESCHEDULE API REQUEST request_id=%s method=%s path=%s patient_id=%s",
                    request_id, event.get("httpMethod"), get_path(event), patient_id)
        try:
            if not patient_id:
                raise ApiError(401, "Authentication is required")
            if role != "patient":
                raise ApiError(403, "Only patients can reschedule their appointments")
            result = start_reschedule(event, patient_id)
            logger.info("RESCHEDULE API ACCEPTED request_id=%s status=%s",
                        request_id, result.get("statusCode"))
            return result
        except ApiError as error:
            logger.warning("RESCHEDULE API REJECTED request_id=%s status=%s reason=%s",
                           request_id, error.status_code, error.message)
            return response(error.status_code, {"message": error.message})
        except Exception:
            logger.exception("RESCHEDULE API FAILED request_id=%s", request_id)
            return response(500, {"message": "Internal server error"})
    operation = event.get("operation")
    state = event.get("input") or {}
    logger.info("RESCHEDULE operation=%s correlation_id=%s",
                operation, state.get("correlation_id", "none"))
    if operation == "validate":
        return validate(state)
    if operation not in OPERATIONS:
        raise ValueError(f"Unknown reschedule operation: {operation}")
    record = state["validated"]["result"]
    return OPERATIONS[operation](record)


STATE_MACHINE_ARN_ENV = "RESCHEDULE_STATE_MACHINE_ARN"
_sfn = None


def get_sfn():
    global _sfn
    if _sfn is None:
        _sfn = boto3.client("stepfunctions", region_name=REGION)
    return _sfn


def start_reschedule(event, patient_id, *, client=None, state_machine_arn=None):
    """PATCH /appointments/{id}: validate the request shape and start the saga.

    The execution name is deterministic per appointment, reschedule count and
    target slot, so a retried request reuses the same execution instead of starting
    a second saga. Step Functions rejects the duplicate name, which is reported as
    202 Accepted with the existing execution.
    """
    import hashlib
    import json
    from botocore.exceptions import ClientError
    from lambdas.appointment.appointment import ApiError, get_path, parse_body, response

    path_parts = [part for part in get_path(event).split("/") if part]
    if len(path_parts) != 2 or path_parts[0] != "appointments":
        raise ApiError(404, "Route not found")
    try:
        appointment_id = int(path_parts[1])
    except ValueError:
        raise ApiError(400, "appointment_id must be an integer")
    body = parse_body(event)
    target = body.get("target_slot_time")
    appt.normalise_slot_time(target)

    arn = state_machine_arn or os.environ.get(STATE_MACHINE_ARN_ENV, "")
    if not arn:
        raise ApiError(503, "Rescheduling is not configured in this environment")
    # Read the current reschedule count so a later, legitimate reschedule to
    # the same target gets a new Step Functions execution name. A retry of the
    # same request before the saga commits keeps the same name and is idempotent.
    connection = appt.connect_db()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT patient_id, status, reschedule_count, start_at_ist "
                "FROM appointments WHERE appointment_id = %s",
                (appointment_id,),
            )
            appointment = cursor.fetchone()
    finally:
        connection.close()

    if not appointment or int(appointment["patient_id"]) != int(patient_id):
        raise ApiError(404, "Appointment was not found")
    if str(appointment["status"]).upper() != "CONFIRMED":
        raise ApiError(409, "Only confirmed appointments can be rescheduled")
    # Enforce the cutoff before starting Step Functions so patients receive an
    # immediate 409 response and no Saga/seat claim can begin inside the window.
    appointment_start = appointment.get("start_at_ist")
    if not appointment_start:
        raise ApiError(409, "Appointment time is unavailable; rescheduling cannot be verified")
    now_ist = datetime.now(appt.IST).replace(tzinfo=None)
    cutoff_hours = get_setting("reschedule/cutoff-hours", 6)
    if appointment_start - now_ist <= timedelta(hours=cutoff_hours):
        raise ApiError(
            409,
            f"Rescheduling is allowed only more than {cutoff_hours} hours before your appointment.",
        )
    current_reschedule_count = int(appointment.get("reschedule_count") or 0)
    if current_reschedule_count >= MAX_RESCHEDULES_PER_APPOINTMENT:
        # Reject synchronously so the patient sees the reason immediately
        # instead of a "Reschedule started" message for a saga that will fail.
        raise ApiError(409, RESCHEDULE_LIMIT_MESSAGE)

    client = client or get_sfn()
    digest = hashlib.sha256(
        f"{appointment_id}|{current_reschedule_count}|{target}".encode("utf-8")
    ).hexdigest()[:16]
    name = f"resched-{appointment_id}-{current_reschedule_count}-{digest}"
    payload = {"patient_id": patient_id, "appointment_id": appointment_id,
               "target_slot_time": target, "correlation_id": event.get("correlation_id", name)}
    try:
        execution = client.start_execution(stateMachineArn=arn, name=name, input=json.dumps(payload))
        return response(202, {"message": "Reschedule started", "execution_arn": execution["executionArn"]})
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ExecutionAlreadyExists":
            return response(202, {"message": "Reschedule already in progress", "execution_name": name})
        raise
