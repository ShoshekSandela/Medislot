"""MediSlot appointment booking, cancellation and refund API.

Routes:
  POST /appointments                       Patient booking
  GET  /appointments                       Caller-scoped appointment list
  GET  /appointments/{appointment_id}      Caller-scoped appointment detail
  POST /appointments/{appointment_id}/cancel
  POST /appointments/doctor-cancel-slot    Doctor cancels one generated slot
  GET  /appointments/refunds                Patient refund ledger

Slot identity is the DynamoDB composite key: doctorId + slotTime.
All appointment wall-clock values are stored in IST (Asia/Kolkata).
"""

import base64
import hashlib
import json
import logging
import os
import random
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import boto3
import pymysql
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

REGION = os.environ.get("AWS_REGION", "ap-southeast-2")
IST = timezone(timedelta(hours=5, minutes=30))
ENVIRONMENT = os.environ.get("ENVIRONMENT", "dev")
MAX_RETRIES = int(os.environ.get("BOOKING_MAX_RETRIES", "5"))
# Business rule: a patient may hold at most 3 ACTIVE appointments at a time.
# Active = CONFIRMED (or legacy BOOKED) and not yet started. The environment
# variable can only lower the limit, never raise it above 3.
MAX_ACTIVE_APPOINTMENTS_LIMIT = 3
MAX_ACTIVE_APPOINTMENTS = max(1, min(
    MAX_ACTIVE_APPOINTMENTS_LIMIT,
    int(os.environ.get("MAX_ACTIVE_APPOINTMENTS_PER_PATIENT", str(MAX_ACTIVE_APPOINTMENTS_LIMIT))),
))
ACTIVE_LIMIT_MESSAGE = (
    f"You already have {MAX_ACTIVE_APPOINTMENTS} active appointments, which is the maximum allowed. "
    "Please cancel an upcoming appointment, or wait until one is completed, before booking another."
)
# Business rule: a patient may have at most N appointments with the same doctor
# in one calendar week (Monday 00:00 to Sunday 23:59 IST), counted by the week
# the appointment STARTS in. Cancelled appointments do not count; completed and
# no-show appointments in that week do, because they used the doctor's time.
MAX_APPOINTMENTS_PER_DOCTOR_PER_WEEK = max(1, int(
    os.environ.get("MAX_APPOINTMENTS_PER_DOCTOR_PER_WEEK", "3")
))
WEEKLY_LIMIT_STATUSES = ("CONFIRMED", "BOOKED", "COMPLETED", "NO_SHOW")
IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60

secrets_client = boto3.client("secretsmanager", region_name=REGION)
ssm_client = boto3.client("ssm", region_name=REGION)
events_client = boto3.client("events", region_name=REGION)
cloudwatch_client = boto3.client("cloudwatch", region_name=REGION)
dynamodb = boto3.resource("dynamodb", region_name=REGION)

slots_table = dynamodb.Table(os.environ.get("SLOTS_TABLE_NAME", "medislot-dev-slots"))
idempotency_table = dynamodb.Table(
    os.environ.get("IDEMPOTENCY_TABLE_NAME", "medislot-dev-idempotency")
)


class ApiError(Exception):
    def __init__(self, status_code, message, details=None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.details = details


def response(status_code, payload):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(payload, default=str),
    }


def connect_db():
    secret_arn = os.environ["DB_SECRET_ARN"]
    secret_response = secrets_client.get_secret_value(SecretId=secret_arn)
    secret = json.loads(secret_response["SecretString"])
    return pymysql.connect(
        host=os.environ["DB_HOST"],
        user=secret.get("username") or secret.get("user"),
        password=secret["password"],
        database=os.environ.get("DB_NAME", "medislot"),
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
        connect_timeout=5,
        read_timeout=15,
        write_timeout=15,
        init_command="SET time_zone = '+05:30'",
    )


def parse_body(event):
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    try:
        body = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        raise ApiError(400, "Request body must contain valid JSON")
    if not isinstance(body, dict):
        raise ApiError(400, "Request body must be a JSON object")
    return body


def get_auth(event):
    authorizer = (event.get("requestContext") or {}).get("authorizer") or {}
    if isinstance(authorizer.get("lambda"), dict):
        authorizer = {**authorizer, **authorizer["lambda"]}
    claims = authorizer.get("claims")
    if isinstance(claims, dict):
        authorizer = {**authorizer, **claims}

    identity = authorizer.get("profileId") or authorizer.get("principalId") or authorizer.get("sub")
    role = str(authorizer.get("role") or authorizer.get("custom:role") or "").strip().lower()
    try:
        identity = int(identity)
    except (TypeError, ValueError):
        identity = None
    if not identity or identity <= 0:
        return None, role
    return identity, role


def get_path(event):
    path = event.get("path") or event.get("rawPath") or "/"
    stage = (event.get("requestContext") or {}).get("stage")
    if stage and path.startswith(f"/{stage}/"):
        path = path[len(stage) + 1:]
    return path.rstrip("/") or "/"


def normalise_slot_time(value):
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "slot_time is required in ISO-8601 format")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ApiError(400, "slot_time must be a valid ISO-8601 date and time")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    parsed = parsed.astimezone(IST).replace(microsecond=0)
    return parsed.isoformat(timespec="seconds"), parsed.replace(tzinfo=None)


def ist_week_bounds(start_at_ist):
    """Return [Monday 00:00, next Monday 00:00) in IST for a naive IST datetime."""
    week_start = datetime.combine(
        (start_at_ist - timedelta(days=start_at_ist.weekday())).date(), datetime.min.time()
    )
    return week_start, week_start + timedelta(days=7)


def weekly_doctor_limit_message(week_start):
    week_end = week_start + timedelta(days=6)
    return (
        f"You can book at most {MAX_APPOINTMENTS_PER_DOCTOR_PER_WEEK} appointments with the same "
        f"doctor in one week (Monday to Sunday). The week of {week_start:%d %b} to "
        f"{week_end:%d %b %Y} is already full. Please choose a slot in another week."
    )


def enforce_weekly_doctor_limit(cursor, patient_id, doctor_id, start_at_ist, exclude_appointment_id=None):
    """Raise 409 when the patient already has the weekly maximum with this doctor.

    Callers must already hold the patient row lock (SELECT ... FOR UPDATE) so
    two concurrent requests cannot both pass the count.
    """
    week_start, week_end = ist_week_bounds(start_at_ist)
    placeholders = ", ".join(["%s"] * len(WEEKLY_LIMIT_STATUSES))
    sql = (
        "SELECT COUNT(*) AS doctor_week_count FROM appointments "
        "WHERE patient_id = %s AND doctor_id = %s "
        f"AND status IN ({placeholders}) "
        "AND start_at_ist >= %s AND start_at_ist < %s"
    )
    params = [int(patient_id), int(doctor_id), *WEEKLY_LIMIT_STATUSES, week_start, week_end]
    if exclude_appointment_id is not None:
        sql += " AND appointment_id <> %s"
        params.append(int(exclude_appointment_id))
    cursor.execute(sql, tuple(params))
    count = int((cursor.fetchone() or {}).get("doctor_week_count") or 0)
    if count >= MAX_APPOINTMENTS_PER_DOCTOR_PER_WEEK:
        raise ApiError(409, weekly_doctor_limit_message(week_start))


def emit_metric(name, value=1, dimensions=None, unit="Count"):
    try:
        metric_dimensions = [{"Name": "Environment", "Value": ENVIRONMENT}]
        for key, item in (dimensions or {}).items():
            metric_dimensions.append({"Name": key, "Value": str(item)})
        cloudwatch_client.put_metric_data(
            Namespace="MediSlot/Bookings",
            MetricData=[{
                "MetricName": name,
                "Dimensions": metric_dimensions,
                "Value": float(value),
                "Unit": unit,
            }],
        )
    except Exception:
        # Metrics must never break a booking or cancellation.
        logger.exception("Could not publish CloudWatch metric %s", name)


def publish_event(detail_type, detail):
    entry = {
        "EventBusName": "default",
        "Source": "medislot.appointments",
        "DetailType": detail_type,
        "Time": datetime.now(timezone.utc),
        "Detail": json.dumps(detail, default=str),
    }
    for attempt in range(3):
        try:
            result = events_client.put_events(Entries=[entry])
            if not result.get("FailedEntryCount", 0):
                return True
            logger.warning(
                "EventBridge rejected %s attempt=%s entries=%s",
                detail_type, attempt + 1, result.get("Entries"),
            )
        except Exception:
            logger.exception(
                "Could not publish EventBridge event %s attempt=%s",
                detail_type, attempt + 1,
            )
        if attempt < 2:
            time.sleep(0.1 * (attempt + 1))
    logger.error("EventBridge publish failed after retries detail_type=%s", detail_type)
    return False


def get_slot(doctor_id, slot_time):
    result = slots_table.get_item(
        Key={"doctorId": str(doctor_id), "slotTime": slot_time},
        ConsistentRead=True,
    )
    slot = result.get("Item")
    if not slot:
        raise ApiError(404, "Appointment slot was not found")
    return slot


def reserve_slot(doctor_id, slot_time):
    """Reserve exactly one seat using optimistic concurrency and bounded retry."""
    retries = 0
    allowed_statuses = {
        "AVAILABLE", "OPEN", "PARTIALLY_BOOKED", "BOOKED",
        "FULL", "FULL_BOOKED", "FULLY_BOOKED",
    }
    for attempt in range(MAX_RETRIES):
        slot = get_slot(doctor_id, slot_time)
        current_status = str(slot.get("status", "AVAILABLE")).upper()
        if current_status not in allowed_statuses or slot.get("isBlackout") is True:
            raise ApiError(409, "This appointment slot is blocked or unavailable")

        capacity = int(slot.get("capacity", 1))
        booked = booked_count_value(slot.get("bookedCount", 0))
        # Seats held for a waitlist offer are not bookable by anyone else.
        held = booked_count_value(slot.get("heldCount", 0))
        revision = int(slot.get("seatRevision", 0) or 0)
        if capacity < 1 or booked + held >= capacity:
            emit_metric("BookingConflictRetries", retries)
            emit_metric("BookingsRejectedFull", 1)
            raise ApiError(409, "This appointment slot is full")

        next_booked = booked + 1
        next_status = slot_status_for_counts(next_booked, capacity)
        try:
            slots_table.update_item(
                Key={"doctorId": str(doctor_id), "slotTime": slot_time},
                UpdateExpression=(
                    "SET #booked = :next_booked, #status = :next_status, "
                    "#revision = :next_revision"
                ),
                ConditionExpression=(
                    "#booked = :current_booked AND #booked < :capacity "
                    "AND (attribute_not_exists(#revision) OR #revision = :revision) "
                    "AND #status IN (:available, :open, :partial, :booked, :full, :full_booked, :fully_booked) "
                    "AND (attribute_not_exists(#blackout) OR #blackout = :false)"
                ),
                ExpressionAttributeNames={
                    "#booked": "bookedCount",
                    "#revision": "seatRevision",
                    "#status": "status",
                    "#blackout": "isBlackout",
                },
                ExpressionAttributeValues={
                    ":next_booked": next_booked,
                    ":current_booked": booked,
                    ":capacity": capacity,
                    ":revision": revision,
                    ":next_revision": revision + 1,
                    ":next_status": next_status,
                    ":available": "AVAILABLE",
                    ":open": "OPEN",
                    ":partial": "PARTIALLY_BOOKED",
                    ":booked": "BOOKED",
                    ":full": "FULL",
                    ":full_booked": "FULL_BOOKED",
                    ":fully_booked": "FULLY_BOOKED",
                    ":false": False,
                },
            )
            emit_metric("BookingConflictRetries", retries)
            return slot, retries
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            retries += 1
            logger.info(
                "Booking slot contention doctor_id=%s slot_time=%s retry=%s",
                doctor_id, slot_time, retries,
            )
            if attempt + 1 < MAX_RETRIES:
                time.sleep(min(0.025 * (2 ** attempt) + random.uniform(0, 0.025), 0.25))

    emit_metric("BookingConflictRetries", retries)
    latest = get_slot(doctor_id, slot_time)
    if booked_count_value(latest.get("bookedCount", 0)) >= int(latest.get("capacity", 1)):
        emit_metric("BookingsRejectedFull", 1)
        raise ApiError(409, "This appointment slot is full")
    raise ApiError(409, "Booking could not be completed due to concurrent requests. Please retry.")


def release_reserved_seat(doctor_id, slot_time, slot_id):
    """Compensate a failed RDS insert using the same numeric CAS as booking."""
    slot = get_slot(doctor_id, slot_time)
    booked = booked_count_value(slot.get("bookedCount", 0))
    revision = int(slot.get("seatRevision", 0) or 0)
    if booked <= 0:
        return
    next_booked = max(0, booked - 1)
    slots_table.update_item(
        Key={"doctorId": str(doctor_id), "slotTime": slot_time},
        UpdateExpression=(
            "SET #booked = :next_booked, #status = :next_status, "
            "#revision = :next_revision"
        ),
        ConditionExpression=(
            "slotId = :slot_id AND #booked = :current_booked AND #booked > :zero AND "
            "(attribute_not_exists(#revision) OR #revision = :revision)"
        ),
        ExpressionAttributeNames={
            "#booked": "bookedCount", "#status": "status", "#revision": "seatRevision"
        },
        ExpressionAttributeValues={
            ":next_booked": next_booked,
            ":current_booked": booked,
            ":zero": 0,
            ":next_status": slot_status_for_counts(next_booked, slot.get("capacity", 1)),
            ":next_revision": revision + 1,
            ":revision": revision,
            ":slot_id": slot_id,
        },
    )


def booked_count_value(value):
    """Read current numeric counters and legacy map/list counters safely."""
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError("bookedCount must not be a boolean")
    if isinstance(value, (int, float, Decimal)):
        return max(0, int(value))
    if isinstance(value, dict):
        # Support common legacy map shapes before falling back to a map of
        # appointment IDs, where each entry represents one occupied seat.
        for key in ("count", "booked", "bookedCount", "booked_count", "total"):
            if key in value:
                return booked_count_value(value[key])
        for key in ("appointments", "bookings", "appointmentIds", "bookingIds"):
            if key in value:
                return booked_count_value(value[key])
        return len(value)
    if isinstance(value, (list, tuple, set)):
        return len(value)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        raise ValueError("Unsupported bookedCount value")


def slot_status_for_counts(booked, capacity):
    """Return the persisted slot state from the numeric seat counters."""
    booked = max(0, int(booked))
    capacity = max(1, int(capacity))
    if booked >= capacity:
        return "FULLY_BOOKED"
    if booked > 0:
        return "PARTIALLY_BOOKED"
    return "AVAILABLE"


BLOCKED_SLOT_STATUSES = {
    "BLACKOUT", "INACTIVE", "SLOT_CANCELLED_BY_DOCTOR", "CANCELLED", "CANCELLING",
}


def release_cancelled_seat_once(appointment_id, doctor_id, slot_time, slot_id, cancellation_type="PATIENT"):
    """Free one seat for one cancelled appointment, exactly once.

    Uses a single conditional UpdateItem on the slot, the same write pattern the
    booking path uses. It no longer uses TransactWriteItems. Idempotency lives on
    the slot itself:

      * ``releasedAppointments`` (string set) records every released appointment.
        The write adds this appointment's id in the same request that decrements
        ``bookedCount``, and the condition ``NOT contains(...)`` rejects a second
        release of the same appointment.
      * ``seatRevision`` is checked and bumped, so a release and a booking cannot
        interleave on the same slot.

    Appointments released by the previous transactional code are recognised by
    their ``SEAT_RELEASE#<appointment_id>`` marker and are never released again.
    Returns True when this call freed a seat, False when nothing was freed.
    """
    legacy_marker = f"SEAT_RELEASE#{appointment_id}"
    if idempotency_table.get_item(Key={"idemKey": legacy_marker}, ConsistentRead=True).get("Item"):
        return False

    token = str(appointment_id)
    key = {"doctorId": str(doctor_id), "slotTime": slot_time}

    for attempt in range(5):
        slot = slots_table.get_item(Key=key, ConsistentRead=True).get("Item")
        if not slot:
            raise ApiError(409, "The appointment slot no longer exists")

        if token in (slot.get("releasedAppointments") or set()):
            return False

        raw_booked = slot.get("bookedCount", 0)
        if isinstance(raw_booked, bool) or not isinstance(raw_booked, (int, Decimal)):
            # Legacy Map/List counters are not repaired automatically: a
            # wrong guess would change the seat count. Fail loudly instead.
            raise ApiError(409, "Slot seat counter needs manual repair before this cancellation can be applied")
        booked = int(raw_booked)
        if booked <= 0:
            return False

        revision = int(slot.get("seatRevision", 0) or 0)
        capacity = max(1, int(slot.get("capacity", 1) or 1))
        current_status = str(slot.get("status", "AVAILABLE")).upper()
        next_booked = booked - 1

        if str(cancellation_type).upper() == "DOCTOR":
            next_status = "SLOT_CANCELLED_BY_DOCTOR"
        elif slot.get("isBlackout") is True or current_status in BLOCKED_SLOT_STATUSES:
            # Never reopen a blackout, inactive, or doctor-cancelled slot.
            next_status = current_status
        else:
            next_status = slot_status_for_counts(next_booked, capacity)

        values = {
            ":booked": booked,
            ":next_booked": next_booked,
            ":next_status": next_status,
            ":next_revision": revision + 1,
            ":token": token,
            ":appt": {token},
        }
        if "seatRevision" in slot:
            revision_condition = "#revision = :revision"
            values[":revision"] = revision
        else:
            revision_condition = "attribute_not_exists(#revision)"

        try:
            slots_table.update_item(
                Key=key,
                UpdateExpression=(
                    "SET #booked = :next_booked, #status = :next_status, "
                    "#revision = :next_revision ADD #released :appt"
                ),
                ConditionExpression=(
                    f"#booked = :booked AND {revision_condition} "
                    "AND NOT contains(#released, :token)"
                ),
                ExpressionAttributeNames={
                    "#booked": "bookedCount",
                    "#status": "status",
                    "#revision": "seatRevision",
                    "#released": "releasedAppointments",
                },
                ExpressionAttributeValues=values,
            )
            logger.info(
                "Cancelled appointment seat released appointment_id=%s doctor_id=%s "
                "booked_count=%s->%s status=%s->%s attempt=%s",
                appointment_id, doctor_id, booked, next_booked,
                current_status, next_status, attempt + 1,
            )
            return True
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                logger.exception("Seat release update failed appointment_id=%s", appointment_id)
                raise
            # Either a concurrent booking/release changed the slot, or this
            # appointment was just released by a duplicate request. Re-read and
            # decide again; the idempotency check at the top handles the latter.
            logger.info(
                "Seat release conflict appointment_id=%s attempt=%s", appointment_id, attempt + 1,
            )
            time.sleep(min(0.025 * (2 ** attempt) + random.uniform(0, 0.025), 0.25))

    raise ApiError(503, "Slot availability changed during cancellation. Retry the cancellation.")


def appointment_slot_time(appointment_row):
    """Return the DynamoDB slotTime key for a persisted appointment row.

    The slotId stored in RDS encodes the slot's composite identity as
    ``doctorId#hospitalId#consultationTypeId#slotTime`` (e.g.
    ``42#7#3#2026-12-01T09:00:00+05:30``).  Extracting the last segment gives
    the exact string stored as the DynamoDB sort key, avoiding any risk of
    timezone rounding when reconstructing it from start_at_ist.

    For legacy rows whose slot_id is an opaque identifier that does not embed
    the time, the function falls back to deriving the key from start_at_ist
    (the MySQL DATETIME column, which pymysql returns without tzinfo).
    """
    slot_id = str(appointment_row.get("slot_id") or "")
    if "#" in slot_id:
        candidate = slot_id.rsplit("#", 1)[-1]
        try:
            # Validate the candidate is a parseable ISO-8601 datetime.
            datetime.fromisoformat(candidate.replace("Z", "+00:00"))
            return candidate
        except ValueError:
            pass
    # Fallback: reconstruct from the MySQL DATETIME (naive → attach IST).
    start = appointment_row["start_at_ist"]
    if start.tzinfo is None:
        start = start.replace(tzinfo=IST)
    slot_time, _ = normalise_slot_time(start.isoformat(timespec="seconds"))
    return slot_time


def _format_ist_time(value):
    """Format a database datetime as a human-readable IST time (e.g. 9:00 AM)."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        return str(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=IST)
    else:
        value = value.astimezone(IST)
    # %-I is not supported on every platform (notably Windows).
    return value.strftime("%I:%M %p").lstrip("0")


def doctor_conflict_message(cursor, appointment_id):
    """Name the other session that blocks the doctor, so the cause is visible."""
    cursor.execute(
        """SELECT a.start_at_ist, a.end_at_ist, ct.type_name
             FROM appointments a
             LEFT JOIN consultation_types ct ON ct.consultation_type_id = a.consultation_type_id
            WHERE a.appointment_id = %s""",
        (int(appointment_id),),
    )
    row = cursor.fetchone() or {}
    if not row.get("start_at_ist"):
        return "This doctor already has a different session booked during the selected time."
    kind = f" ({row['type_name']})" if row.get("type_name") else ""
    return (
        f"This doctor already has a different session{kind} booked from "
        f"{_format_ist_time(row['start_at_ist'])} to {_format_ist_time(row['end_at_ist'])} (IST) "
        "that overlaps the selected time. Please choose another slot."
    )


def request_hash(patient_id, doctor_id, slot_time):
    value = f"{patient_id}|{doctor_id}|{slot_time}"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def start_idempotency(idem_key, patient_id, body_hash, request_id):
    expires_at = int(time.time()) + IDEMPOTENCY_TTL_SECONDS
    try:
        idempotency_table.put_item(
            Item={
                "idemKey": idem_key,
                "patientId": str(patient_id),
                "requestHash": body_hash,
                "status": "PROCESSING",
                "requestId": request_id,
                "expiresAt": expires_at,
            },
            ConditionExpression="attribute_not_exists(idemKey)",
        )
        return None
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise

    existing = idempotency_table.get_item(
        Key={"idemKey": idem_key}, ConsistentRead=True
    ).get("Item")
    if not existing:
        raise ApiError(409, "The booking request is already being processed. Please retry.")

    if str(existing.get("patientId")) != str(patient_id) or existing.get("requestHash") != body_hash:
        raise ApiError(409, "This Idempotency-Key was already used for a different request")

    if existing.get("status") == "COMPLETE" and existing.get("response"):
        return json.loads(existing["response"])

    # Recover safely if the Lambda committed the RDS appointment but stopped
    # before it could mark the DynamoDB idempotency record COMPLETE.
    if existing.get("status") == "PROCESSING":
        connection = connect_db()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT appointment_id, patient_id, doctor_id, hospital_id,
                              consultation_type_id, slot_id, start_at_ist, end_at_ist,
                              consultation_fee, status
                       FROM appointments WHERE idempotency_key = %s LIMIT 1""",
                    (idem_key,),
                )
                row = cursor.fetchone()
        finally:
            connection.close()
        if row and int(row["patient_id"]) == int(patient_id):
            recovered = {
                "appointment_id": int(row["appointment_id"]),
                "patient_id": int(row["patient_id"]),
                "doctor_id": int(row["doctor_id"]),
                "hospital_id": int(row["hospital_id"]),
                "consultation_type_id": int(row["consultation_type_id"]),
                "slot_id": str(row["slot_id"]),
                "start_at_ist": row["start_at_ist"].isoformat(),
                "end_at_ist": row["end_at_ist"].isoformat(),
                "consultation_fee": str(row["consultation_fee"]),
                "status": row["status"],
            }
            complete_idempotency(idem_key, recovered)
            return recovered

    raise ApiError(409, "The booking request is still being processed. Please retry shortly.")


def complete_idempotency(idem_key, payload):
    idempotency_table.update_item(
        Key={"idemKey": idem_key},
        UpdateExpression="SET #status = :complete, #response = :response",
        ExpressionAttributeNames={"#status": "status", "#response": "response"},
        ExpressionAttributeValues={
            ":complete": "COMPLETE",
            ":response": json.dumps(payload, default=str),
        },
    )


def remove_idempotency(idem_key, request_id):
    try:
        idempotency_table.delete_item(
            Key={"idemKey": idem_key},
            ConditionExpression="requestId = :request_id",
            ExpressionAttributeValues={":request_id": request_id},
        )
    except ClientError:
        logger.exception("Could not remove failed idempotency record key=%s", idem_key)


def book_appointment(event, patient_id, request_id):
    body = parse_body(event)
    try:
        doctor_id = int(body.get("doctor_id"))
    except (TypeError, ValueError):
        raise ApiError(400, "doctor_id must be a positive integer")
    if doctor_id <= 0:
        raise ApiError(400, "doctor_id must be a positive integer")

    slot_time, mysql_start = normalise_slot_time(body.get("slot_time"))
    idem_key = (
        (event.get("headers") or {}).get("Idempotency-Key")
        or (event.get("headers") or {}).get("idempotency-key")
        or body.get("idempotency_key")
    )
    if not isinstance(idem_key, str) or not idem_key.strip() or len(idem_key) > 128:
        raise ApiError(400, "Provide an Idempotency-Key header (maximum 128 characters)")
    idem_key = idem_key.strip()
    body_hash = request_hash(patient_id, doctor_id, slot_time)
    replay = start_idempotency(idem_key, patient_id, body_hash, request_id)
    if replay is not None:
        return response(200, {
            "message": "Original appointment returned for idempotent replay",
            "appointment": replay,
            "idempotent_replay": True,
        })

    reserved = False
    rds_committed = False
    slot_id = None
    try:
        # Check the current slot only after idempotency replay detection. A
        # replay must still return its original appointment even if the slot
        # has since become full or was later deactivated.
        slot = get_slot(doctor_id, slot_time)
        if slot.get("slotId") and body.get("slot_id") and str(body["slot_id"]) != str(slot["slotId"]):
            raise ApiError(400, "slot_id does not match the selected doctor and appointment time")
        if slot.get("endTime"):
            _, mysql_end = normalise_slot_time(slot["endTime"])
        else:
            raise ApiError(409, "The selected slot has no end time")
        if mysql_start <= datetime.now(IST).replace(tzinfo=None):
            raise ApiError(409, "Appointments in the past cannot be booked")
        if mysql_end <= mysql_start:
            raise ApiError(409, "The selected slot has an invalid end time")

        slot_id = str(slot.get("slotId") or "")
        if not slot_id:
            raise ApiError(409, "The selected slot is missing its slot identifier")
        slot, retry_count = reserve_slot(doctor_id, slot_time)
        reserved = True
        connection = connect_db()
        try:
            with connection.cursor() as cursor:
                # Serialize bookings for one patient so the patient limit is exact.
                cursor.execute(
                    "SELECT patient_id, account_status FROM patients WHERE patient_id = %s FOR UPDATE",
                    (patient_id,),
                )
                patient = cursor.fetchone()
                if not patient or str(patient.get("account_status", "ACTIVE")).upper() != "ACTIVE":
                    raise ApiError(403, "An active patient account is required to book appointments")

                cursor.execute(
                    """SELECT d.profile_status,
                              h.is_active AS hospital_active,
                              ct.is_active AS consultation_active
                       FROM doctors d
                       JOIN hospitals h ON h.hospital_id = %s
                       JOIN consultation_types ct ON ct.consultation_type_id = %s
                       WHERE d.doctor_id = %s
                         AND (ct.doctor_id IS NULL OR ct.doctor_id = d.doctor_id)
                       LIMIT 1""",
                    (int(slot["hospitalId"]), int(slot["consultationTypeId"]), doctor_id),
                )
                service = cursor.fetchone()
                if (
                    not service
                    or str(service["profile_status"]).upper() != "ACTIVE"
                    or not service["hospital_active"]
                    or not service["consultation_active"]
                ):
                    raise ApiError(409, "The doctor, hospital or consultation type is not active")

                # Serialize bookings for the same doctor before checking time
                # conflicts. This prevents two different patients from passing
                # the overlap check concurrently.
                cursor.execute(
                    "SELECT doctor_id FROM doctors WHERE doctor_id = %s FOR UPDATE",
                    (doctor_id,),
                )
                if not cursor.fetchone():
                    raise ApiError(409, "The selected doctor is no longer available")

                # Reject any overlapping active appointment for this doctor.
                # Half-open intervals allow back-to-back appointments:
                # 10:00-10:30 and 10:30-11:00 do not overlap.
                # Appointments in the SAME slot are seats of one session (e.g. a
                # Health Camp with capacity 10), not a conflict: the DynamoDB
                # seat counter in reserve_slot() already caps them at capacity.
                cursor.execute(
                    """SELECT appointment_id
                       FROM appointments
                       WHERE doctor_id = %s
                         AND status IN ('CONFIRMED', 'BOOKED')
                         AND start_at_ist < %s
                         AND end_at_ist > %s
                         AND slot_id <> %s
                       LIMIT 1
                       FOR UPDATE""",
                    (doctor_id, mysql_end, mysql_start, slot_id),
                )
                conflict = cursor.fetchone()
                if conflict:
                    raise ApiError(409, doctor_conflict_message(cursor, conflict["appointment_id"]))

                # start_at_ist is IST wall-clock time while RDS NOW() is UTC,
                # so compare against the current IST time computed here.
                now_ist = datetime.now(IST).replace(tzinfo=None)
                cursor.execute(
                    """SELECT COUNT(*) AS active_count
                       FROM appointments
                       WHERE patient_id = %s
                         AND status IN ('CONFIRMED', 'BOOKED')
                         AND start_at_ist >= %s""",
                    (patient_id, now_ist),
                )
                active_count = int(cursor.fetchone()["active_count"])
                if active_count >= MAX_ACTIVE_APPOINTMENTS:
                    raise ApiError(409, ACTIVE_LIMIT_MESSAGE)

                enforce_weekly_doctor_limit(cursor, patient_id, doctor_id, mysql_start)

                cursor.execute(
                    """SELECT appointment_id FROM appointments
                       WHERE patient_id = %s AND slot_id = %s AND status IN ('CONFIRMED', 'BOOKED')
                       LIMIT 1""",
                    (patient_id, slot_id),
                )
                if cursor.fetchone():
                    raise ApiError(409, "You already have an active booking for this slot")

                # RDS is the source of truth for consultation pricing.
                # DynamoDB slot fee is a cached value and may be stale.
                cursor.execute(
                    """SELECT consultation_fee
                       FROM consultation_types
                       WHERE consultation_type_id = %s
                         AND (doctor_id IS NULL OR doctor_id = %s)
                         AND is_active = TRUE
                       FOR UPDATE""",
                    (int(slot["consultationTypeId"]), doctor_id),
                )
                consultation_type = cursor.fetchone()
                if not consultation_type:
                    raise ApiError(409, "The selected consultation type is no longer available")

                fee = Decimal(str(consultation_type["consultation_fee"] or "0.00")).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                cursor.execute(
                    """INSERT INTO appointments
                       (patient_id, doctor_id, hospital_id, consultation_type_id,
                        slot_id, start_at_ist, end_at_ist, timezone, status,
                        consultation_fee, idempotency_key)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, 'Asia/Kolkata',
                               'CONFIRMED', %s, %s)""",
                    (
                        patient_id, doctor_id, int(slot["hospitalId"]),
                        int(slot["consultationTypeId"]), slot_id,
                        mysql_start, mysql_end, str(fee), idem_key,
                    ),
                )
                appointment_id = int(cursor.lastrowid)
            connection.commit()
            rds_committed = True
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        appointment = {
            "appointment_id": appointment_id,
            "patient_id": patient_id,
            "doctor_id": doctor_id,
            "hospital_id": int(slot["hospitalId"]),
            "consultation_type_id": int(slot["consultationTypeId"]),
            "slot_id": slot_id,
            "start_at_ist": mysql_start.isoformat(),
            "end_at_ist": mysql_end.isoformat(),
            "consultation_fee": str(fee),
            "status": "CONFIRMED",
        }
        try:
            complete_idempotency(idem_key, appointment)
        except Exception:
            # RDS is the system of record. A replay can recover this appointment
            # from appointments.idempotency_key if this status write fails.
            logger.exception("Could not mark idempotency record COMPLETE key=%s", idem_key)
        # Publish business metrics only after the RDS booking has committed.
        emit_metric("AppointmentsBooked", 1)
        capacity = max(1, int(slot.get("capacity", 1)))
        booked_after_reservation = booked_count_value(slot.get("bookedCount", 0)) + 1
        emit_metric(
            "SlotUtilisationPercent",
            min(100.0, (booked_after_reservation / capacity) * 100.0),
            unit="Percent",
        )
        publish_event("AppointmentBooked", appointment)
        logger.info(
            "APPOINTMENT BOOKED appointment_id=%s patient_id=%s doctor_id=%s slot_id=%s conflict_retries=%s",
            appointment_id, patient_id, doctor_id, slot_id, retry_count,
        )
        return response(201, {
            "message": "Appointment booked successfully",
            "appointment": appointment,
            "idempotent_replay": False,
        })
    except Exception:
        if reserved and not rds_committed:
            try:
                release_reserved_seat(doctor_id, slot_time, slot_id)
            except Exception:
                logger.exception("CRITICAL: failed to compensate slot reservation slot_id=%s", slot_id)
        if not rds_committed:
            remove_idempotency(idem_key, request_id)
        raise


def get_refund_tiers():
    parameter_name = os.environ.get(
        "REFUND_TIERS_PARAMETER",
        f"/medislot/{ENVIRONMENT}/refund/tiers",
    )
    result = ssm_client.get_parameter(Name=parameter_name)
    config = json.loads(result["Parameter"]["Value"])
    tiers = config.get("tiers") if isinstance(config, dict) else None
    if not isinstance(tiers, list) or not tiers:
        raise RuntimeError("Refund tier configuration must contain a non-empty tiers array")

    normalised = []
    for tier in tiers:
        name = str(tier.get("name", "")).strip().upper()
        try:
            threshold = Decimal(str(tier["minimum_hours_before"]))
            percentage = Decimal(str(tier["refund_percentage"]))
        except (KeyError, InvalidOperation, TypeError):
            raise RuntimeError("Each refund tier needs minimum_hours_before and refund_percentage")
        if not name or threshold < 0 or percentage < 0 or percentage > 100:
            raise RuntimeError("Refund tier configuration contains an invalid tier")
        normalised.append({
            "name": name,
            "minimum_hours_before": threshold,
            "refund_percentage": percentage,
            "exclusive_minimum": bool(tier.get("exclusive_minimum", False)),
        })
    normalised.sort(key=lambda item: item["minimum_hours_before"], reverse=True)
    if normalised[-1]["minimum_hours_before"] != 0:
        raise RuntimeError("Refund tier configuration must include a 0-hour tier")
    return normalised


def calculate_refund_tier(appointment_start, now, tiers):
    """Select a refund band; exclusive_minimum supports the strict >48-hour tier."""
    if appointment_start.tzinfo is None:
        appointment_start = appointment_start.replace(tzinfo=IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    seconds_before = Decimal(str((appointment_start - now).total_seconds()))
    hours_before = seconds_before / Decimal("3600")
    for tier in tiers:
        threshold = tier["minimum_hours_before"]
        if (hours_before > threshold) if tier.get("exclusive_minimum", False) else (hours_before >= threshold):
            return tier
    return tiers[-1]


def _doctor_cancel_closes_slot(appointment_id, doctor_id, reason):
    """Decide whether a doctor's cancel of one appointment closes its whole slot.

    It does when the doctor is clearing time for a blackout, or when the slot has
    a single seat (cancelling its booking is cancelling the slot). Either way the
    waitlist is cancelled and notified instead of being offered the seat. A
    multi-seat slot (health camp) cancelled for another reason keeps the existing
    behaviour: the one seat is freed and offered to the waitlist.

    Returns (appointment_row, slot_time) to delegate, or None to use the normal path.
    """
    connection = connect_db()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT appointment_id, doctor_id, slot_id, start_at_ist, status, consultation_fee
                   FROM appointments WHERE appointment_id = %s""",
                (appointment_id,),
            )
            row = cursor.fetchone()
    finally:
        connection.close()
    if not row or int(row["doctor_id"]) != int(doctor_id):
        return None  # the normal path returns the 404
    slot_time = appointment_slot_time(row)
    try:
        slot = get_slot(doctor_id, slot_time)
    except ApiError:
        return None
    status = str(row["status"]).upper()
    if status in {"BOOKED", "CONFIRMED"}:
        if row["start_at_ist"] <= datetime.now(IST).replace(tzinfo=None):
            return None  # the normal path returns the 409
        capacity = max(1, int(slot.get("capacity") or 1))
        if reason == "BLACKOUT" or capacity == 1:
            return row, slot_time
        return None
    # A retry after a slot cancellation stopped part-way: finish the clean-up.
    if status == "CANCELLED_BY_DOCTOR" and str(slot.get("status", "")).upper() in {
        "SLOT_CANCELLED_BY_DOCTOR", "CANCELLING",
    }:
        return row, slot_time
    return None


def _cancel_by_closing_slot(appointment_id, doctor_id, reason, row, slot_time):
    already_cancelled = str(row["status"]).upper() == "CANCELLED_BY_DOCTOR"
    outcome = cancel_doctor_slot_at(doctor_id, slot_time, reason=reason)
    fee = Decimal(str(row.get("consultation_fee") or "0.00"))
    mine = next((item for item in outcome["appointments"]
                 if int(item["appointment_id"]) == int(appointment_id)), None)
    if mine is None:
        # Cancelled by someone else in the meantime (e.g. the patient): report
        # this appointment's own ledger entry through the normal path.
        return None
    logger.info(
        "DOCTOR CANCEL CLOSED SLOT appointment_id=%s slot_id=%s reason=%s cancelled=%s waitlist=%s",
        appointment_id, outcome.get("slot_id"), reason or "SLOT_CANCELLED",
        outcome.get("cancelled_appointments"), outcome.get("waitlist_cleanup"),
    )
    # Same response shape as a normal cancellation, plus what else changed.
    return {
        "appointment_id": appointment_id,
        "status": "CANCELLED_BY_DOCTOR",
        "cancellation_type": "DOCTOR",
        "refund_tier": "DOCTOR_FULL",
        "original_fee": str(fee),
        "refund_percentage": "100",
        "deduction_percentage": "0",
        "refund_amount": str(mine["refund_amount"]),
        "already_cancelled": already_cancelled,
        "slot_cancelled": True,
        "cancelled_appointments": outcome.get("cancelled_appointments", 0),
        "waitlist_cleanup": outcome.get("waitlist_cleanup"),
    }


def cancel_appointment(appointment_id, caller_id, role, reason=None):
    if role == "doctor":
        closing = _doctor_cancel_closes_slot(appointment_id, caller_id, reason)
        if closing:
            result = _cancel_by_closing_slot(appointment_id, caller_id, reason, *closing)
            if result is not None:
                return result
    return _cancel_single_appointment(appointment_id, caller_id, role)


def _cancel_single_appointment(appointment_id, caller_id, role):
    """Cancel one appointment and free its seat for the waitlist (unchanged behaviour)."""
    connection = connect_db()
    already_cancelled = False
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM appointments WHERE appointment_id = %s FOR UPDATE",
                (appointment_id,),
            )
            appointment = cursor.fetchone()
            if not appointment:
                raise ApiError(404, "Appointment was not found")
            if role == "patient" and int(appointment["patient_id"]) != caller_id:
                raise ApiError(404, "Appointment was not found")
            if role == "doctor" and int(appointment["doctor_id"]) != caller_id:
                raise ApiError(404, "Appointment was not found")
            if role not in {"patient", "doctor"}:
                raise ApiError(403, "Only the patient or treating doctor can cancel this appointment")

            if str(appointment["status"]).upper() in {"CANCELLED", "CANCELLED_BY_PATIENT", "CANCELLED_BY_DOCTOR"}:
                cursor.execute(
                    """SELECT cancellation_type, original_fee, refund_percentage,
                              refund_amount, refund_tier
                       FROM refund_ledger WHERE appointment_id = %s
                       ORDER BY refund_id DESC LIMIT 1""",
                    (appointment_id,),
                )
                existing_refund = cursor.fetchone()
                if not existing_refund:
                    raise ApiError(409, "Appointment is cancelled but its refund record is missing")
                cancellation_type = existing_refund["cancellation_type"]
                tier = {
                    "name": existing_refund.get("refund_tier") or (
                        "DOCTOR_FULL" if cancellation_type == "DOCTOR" else "PREVIOUSLY_APPLIED"
                    ),
                    "refund_percentage": Decimal(str(existing_refund["refund_percentage"])),
                }
                original_fee = Decimal(str(existing_refund["original_fee"]))
                refund_amount = Decimal(str(existing_refund["refund_amount"]))
                already_cancelled = True
            elif str(appointment["status"]).upper() not in {"BOOKED", "CONFIRMED"}:
                raise ApiError(409, "Only booked appointments can be cancelled")
            else:
                now = datetime.now(IST)
                appointment_start = appointment["start_at_ist"].replace(tzinfo=IST)
                if appointment_start <= now:
                    raise ApiError(409, "An appointment that has already started or passed cannot be cancelled")
                if role == "doctor":
                    tier = {"name": "DOCTOR_FULL", "refund_percentage": Decimal("100")}
                    cancellation_type = "DOCTOR"
                else:
                    tiers = get_refund_tiers()
                    tier = calculate_refund_tier(appointment_start, now, tiers)
                    cancellation_type = "PATIENT"

                original_fee = Decimal(str(appointment.get("consultation_fee", "0.00")))
                refund_percentage = tier["refund_percentage"]
                refund_amount = (original_fee * refund_percentage / Decimal("100")).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )

                cursor.execute(
                    """INSERT INTO refund_ledger
                       (appointment_id, cancellation_type, original_fee,
                        refund_percentage, refund_amount, refund_tier)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    (
                        appointment_id, cancellation_type, str(original_fee),
                        str(refund_percentage), str(refund_amount), tier["name"],
                    ),
                )
                cursor.execute(
                    """UPDATE appointments
                       SET status = %s, cancelled_at_ist = %s,
                           updated_at = CURRENT_TIMESTAMP
                       WHERE appointment_id = %s AND status IN ('CONFIRMED', 'BOOKED')""",
                    ("CANCELLED_BY_DOCTOR" if cancellation_type == "DOCTOR" else "CANCELLED_BY_PATIENT", now.replace(tzinfo=None), appointment_id),
                )
                connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    slot_time = appointment_slot_time(appointment)
    try:
        released_now = release_cancelled_seat_once(
            appointment_id,
            int(appointment["doctor_id"]),
            slot_time,
            str(appointment["slot_id"]),
            cancellation_type=cancellation_type,
        )
    except ApiError:
        # Re-raise domain errors (4xx) directly so the caller receives the
        # correct status code and message. The original bare `except Exception`
        # was catching ApiError (a subclass of Exception) and replacing it with
        # a 503, which the frontend displayed as "MediSlot is temporarily
        # unavailable" even for recoverable slot-contention errors.
        raise
    except Exception:
        logger.exception(
            "Appointment cancellation is in RDS but DynamoDB seat release failed appointment_id=%s",
            appointment_id,
        )
        raise ApiError(503, "Cancellation was recorded, but slot capacity could not be updated. Retry the cancellation request.")

    result = {
        "appointment_id": appointment_id,
        "status": "CANCELLED_BY_DOCTOR" if cancellation_type == "DOCTOR" else "CANCELLED_BY_PATIENT",
        "cancellation_type": cancellation_type,
        "refund_tier": tier["name"],
        "original_fee": str(original_fee),
        "refund_percentage": str(tier["refund_percentage"]),
        "deduction_percentage": str(Decimal("100") - tier["refund_percentage"]),
        "refund_amount": str(refund_amount),
        "already_cancelled": already_cancelled,
    }
    if not already_cancelled:
        emit_metric(
            "CancellationsByTier", 1,
            {"Tier": tier["name"], "CancellationType": cancellation_type},
        )
        emit_metric("RefundAmountTotal", float(refund_amount), {"Currency": "INR"}, unit="None")
    # Re-publishing on a retry is intentional: consumers should be idempotent.
    # It allows recovery when the first invocation committed cancellation but
    # failed before publishing the events.
    # The event also carries who and when (the API response does not change),
    # so notifications can be logged by recipient and appointment time.
    publish_event("AppointmentCancelled", {
        **result,
        "patient_id": int(appointment["patient_id"]),
        "doctor_id": int(appointment["doctor_id"]),
        "slot_id": str(appointment["slot_id"]),
        "slot_time": slot_time,
    })
    publish_event("SlotSeatFreed", {
        "slot_id": str(appointment["slot_id"]),
        "doctor_id": int(appointment["doctor_id"]),
        "slot_time": slot_time,
        "appointment_id": appointment_id,
        "freed_seats": 1 if released_now else 0,
    })
    return result


DOCTOR_CANCEL_REASONS = {"BLACKOUT"}


def cancel_doctor_slot(event, doctor_id):
    body = parse_body(event)
    reason = str(body.get("reason") or "").upper()
    return cancel_doctor_slot_at(doctor_id, body.get("slot_time"),
                                 reason=reason if reason in DOCTOR_CANCEL_REASONS else None)


def cancel_doctor_slot_at(doctor_id, slot_time_value, reason=None):
    """Cancel every booking in one slot, close the slot and clear its waitlist."""
    slot_time, mysql_slot_time = normalise_slot_time(slot_time_value)
    if mysql_slot_time <= datetime.now(IST).replace(tzinfo=None):
        raise ApiError(409, "A slot in the past cannot be cancelled")

    slot = get_slot(doctor_id, slot_time)
    slot_id = str(slot.get("slotId") or "")
    original_status = str(slot.get("status", "AVAILABLE"))
    already_finalized = original_status == "SLOT_CANCELLED_BY_DOCTOR"

    if not already_finalized and original_status != "CANCELLING":
        try:
            slots_table.update_item(
                Key={"doctorId": str(doctor_id), "slotTime": slot_time},
                UpdateExpression="SET #status = :cancelling",
                ConditionExpression="#status = :available",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":cancelling": "CANCELLING",
                    ":available": original_status,
                },
            )
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise ApiError(409, "This slot is already being changed")
            raise

    connection = None
    newly_cancelled = []
    all_cancelled = []
    try:
        connection = connect_db()
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT * FROM appointments
                   WHERE doctor_id = %s AND start_at_ist = %s AND status IN ('CONFIRMED', 'BOOKED')
                   FOR UPDATE""",
                (doctor_id, mysql_slot_time),
            )
            appointments = cursor.fetchall()
            now = datetime.now(IST).replace(tzinfo=None)

            for appointment in appointments:
                fee = Decimal(str(appointment.get("consultation_fee", "0.00")))
                cursor.execute(
                    """INSERT INTO refund_ledger
                       (appointment_id, cancellation_type, original_fee,
                        refund_percentage, refund_amount, refund_tier)
                       VALUES (%s, 'DOCTOR', %s, 100, %s, 'DOCTOR_FULL')""",
                    (appointment["appointment_id"], str(fee), str(fee)),
                )
                cursor.execute(
                    """UPDATE appointments
                       SET status = %s, cancelled_at_ist = %s,
                           updated_at = CURRENT_TIMESTAMP
                       WHERE appointment_id = %s AND status IN ('CONFIRMED', 'BOOKED')""",
                    ("CANCELLED_BY_DOCTOR", now, appointment["appointment_id"]),
                )
                newly_cancelled.append(int(appointment["appointment_id"]))

            # Also load previously committed doctor cancellations. This makes
            # a retry safe if the first invocation stopped before publishing events.
            cursor.execute(
                """SELECT a.appointment_id, a.patient_id, r.refund_amount
                   FROM appointments a
                   JOIN refund_ledger r ON r.appointment_id = a.appointment_id
                   WHERE a.doctor_id = %s
                     AND a.start_at_ist = %s
                     AND a.status IN ('CANCELLED', 'CANCELLED_BY_DOCTOR')
                     AND r.cancellation_type = 'DOCTOR'""",
                (doctor_id, mysql_slot_time),
            )
            all_cancelled = [
                {
                    "appointment_id": int(row["appointment_id"]),
                    "patient_id": int(row["patient_id"]),
                    "refund_amount": str(row["refund_amount"]),
                }
                for row in cursor.fetchall()
            ]
            connection.commit()
    except Exception:
        if connection:
            connection.rollback()
        if not already_finalized:
            try:
                slots_table.update_item(
                    Key={"doctorId": str(doctor_id), "slotTime": slot_time},
                    UpdateExpression="SET #status = :status",
                    ConditionExpression="#status = :cancelling",
                    ExpressionAttributeNames={"#status": "status"},
                    ExpressionAttributeValues={
                        ":status": original_status, ":cancelling": "CANCELLING",
                    },
                )
            except Exception:
                logger.exception("Could not restore slot after failed doctor cancellation")
        raise
    finally:
        if connection:
            connection.close()

    try:
        if already_finalized:
            slots_table.update_item(
                Key={"doctorId": str(doctor_id), "slotTime": slot_time},
                UpdateExpression="SET #booked = :zero, heldCount = :zero",
                ConditionExpression="#status = :cancelled",
                ExpressionAttributeNames={
                    "#status": "status", "#booked": "bookedCount",
                },
                ExpressionAttributeValues={":cancelled": "SLOT_CANCELLED_BY_DOCTOR", ":zero": 0},
            )
        else:
            slots_table.update_item(
                Key={"doctorId": str(doctor_id), "slotTime": slot_time},
                UpdateExpression="SET #status = :cancelled, #booked = :zero, heldCount = :zero",
                ConditionExpression="#status = :cancelling",
                ExpressionAttributeNames={
                    "#status": "status", "#booked": "bookedCount",
                },
                ExpressionAttributeValues={
                    ":cancelled": "SLOT_CANCELLED_BY_DOCTOR", ":cancelling": "CANCELLING",
                    ":zero": 0,
                },
            )
    except Exception:
        logger.exception(
            "Doctor cancellations committed but slot could not be finalized doctor_id=%s slot_time=%s",
            doctor_id, slot_time,
        )
        raise ApiError(503, "Appointments were cancelled, but the slot is not finalized. Retry this request.")

    # A doctor-cancelled slot can never be offered again. Remove all active
    # waitlist entries and invalidate any outstanding hold offers for this slot.
    try:
        from lambdas.waitlist import waitlist as waitlist_service
        waitlist_cleanup = waitlist_service.cancel_for_doctor_slot(
            slot_id, reason="BLACKOUT" if reason == "BLACKOUT" else "SLOT_CANCELLED")
    except Exception:
        logger.exception("Could not clean waitlist for doctor-cancelled slot slot_id=%s", slot_id)
        raise ApiError(503, "Appointments were cancelled, but the waitlist could not be cleared. Retry this request.")

    newly_cancelled_ids = set(newly_cancelled)
    for item in all_cancelled:
        detail = {
            **item,
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "slot_time": slot_time,
            "status": "CANCELLED_BY_DOCTOR",
            "cancellation_type": "DOCTOR",
            "refund_percentage": "100",
            "deduction_percentage": "0",
            "refund_tier": "DOCTOR_FULL",
        }
        if reason:
            detail["reason"] = reason
        if item["appointment_id"] in newly_cancelled_ids:
            emit_metric("CancellationsByTier", 1, {
                "Tier": "DOCTOR_FULL", "CancellationType": "DOCTOR",
            })
            emit_metric(
                "RefundAmountTotal", float(Decimal(str(item.get("refund_amount", "0.00")))),
                {"Currency": "INR"}, unit="None",
            )
        publish_event("AppointmentCancelled", detail)

    # Deliberately do not publish SlotSeatFreed: this slot is permanently
    # unavailable, so normal waitlist promotion must not run.
    return {
        "message": "Doctor slot cancelled successfully",
        "slot_id": slot_id,
        "cancelled_appointments": len(all_cancelled),
        "appointments": all_cancelled,
        "already_cancelled": already_finalized,
        "waitlist_cleanup": waitlist_cleanup,
    }



def mark_appointment_outcome(appointment_id, doctor_id, outcome):
    """Allow the treating doctor to record COMPLETED or NO_SHOW without seat release."""
    outcome = str(outcome or "").strip().upper()
    if outcome not in {"COMPLETED", "NO_SHOW"}:
        raise ApiError(400, "outcome must be COMPLETED or NO_SHOW")

    connection = connect_db()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT appointment_id, patient_id, doctor_id, start_at_ist, end_at_ist, status
                   FROM appointments
                   WHERE appointment_id = %s AND doctor_id = %s
                   FOR UPDATE""",
                (appointment_id, doctor_id),
            )
            row = cursor.fetchone()
            if not row:
                raise ApiError(404, "Appointment was not found")

            current_status = str(row.get("status") or "").upper()
            if current_status != "CONFIRMED":
                raise ApiError(
                    409,
                    f"Cannot mark this appointment as {outcome.lower().replace('_', ' ')} because its status is {current_status}",
                )

            now_ist = datetime.now(IST).replace(tzinfo=None)
            start_at = row.get("start_at_ist")
            if isinstance(start_at, str):
                start_at = datetime.fromisoformat(start_at.replace("Z", "+00:00"))
                if start_at.tzinfo is not None:
                    start_at = start_at.astimezone(IST).replace(tzinfo=None)
            if not start_at or start_at > now_ist:
                raise ApiError(409, "Appointment outcome can only be recorded once the appointment start time has arrived")

            cursor.execute(
                """UPDATE appointments
                   SET status = %s, outcome_at_ist = %s
                   WHERE appointment_id = %s AND doctor_id = %s AND status = 'CONFIRMED'""",
                (outcome, now_ist, appointment_id, doctor_id),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                raise ApiError(409, "Appointment status changed. Refresh and try again.")

        connection.commit()
        # Publish only after the RDS status transition is committed. Notification
        # delivery is asynchronous and cannot roll back the clinical outcome.
        publish_event(
            "AppointmentCompleted" if outcome == "COMPLETED" else "AppointmentNoShow",
            {
                "appointment_id": int(appointment_id),
                "patient_id": int(row["patient_id"]) if row.get("patient_id") is not None else None,
                "doctor_id": int(doctor_id),
                "start_at_ist": row["start_at_ist"].isoformat() if hasattr(row["start_at_ist"], "isoformat") else str(row["start_at_ist"]),
                "end_at_ist": row["end_at_ist"].isoformat() if hasattr(row["end_at_ist"], "isoformat") else str(row["end_at_ist"]),
                "status": outcome,
                "outcome_at_ist": now_ist.isoformat(timespec="seconds"),
            },
        )
        return {
            "appointment_id": appointment_id,
            "status": outcome,
            "outcome_at_ist": now_ist.isoformat(timespec="seconds"),
        }
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def list_appointments(caller_id, role):
    if role == "patient":
        where, value = "a.patient_id = %s", caller_id
    elif role == "doctor":
        where, value = "a.doctor_id = %s", caller_id
    else:
        raise ApiError(403, "Only patients and doctors can view appointments")

    connection = connect_db()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""SELECT a.appointment_id, a.patient_id, a.doctor_id,
                           a.hospital_id, a.consultation_type_id, a.slot_id,
                           a.start_at_ist, a.end_at_ist, a.status, a.outcome_at_ist,
                           COALESCE(NULLIF(a.consultation_fee, 0), ct.consultation_fee) AS consultation_fee,
                           a.reschedule_count, a.created_at,
                           (SELECT r.cancellation_type FROM refund_ledger r
                            WHERE r.appointment_id = a.appointment_id
                            ORDER BY r.refund_id DESC LIMIT 1) AS cancellation_type,
                           d.first_name AS doctor_first_name,
                           d.last_name AS doctor_last_name,
                           p.first_name AS patient_first_name,
                           p.last_name AS patient_last_name,
                           p.phone AS patient_phone,
                           p.email AS patient_email,
                           h.hospital_name, h.branch_name, h.city,
                           ct.type_name AS consultation_type
                    FROM appointments a
                    JOIN doctors d ON d.doctor_id = a.doctor_id
                    JOIN patients p ON p.patient_id = a.patient_id
                    JOIN hospitals h ON h.hospital_id = a.hospital_id
                    JOIN consultation_types ct
                      ON ct.consultation_type_id = a.consultation_type_id
                    WHERE {where}
                    ORDER BY a.start_at_ist DESC, a.appointment_id DESC
                    LIMIT 100""",
                (value,),
            )
            return cursor.fetchall()
    finally:
        connection.close()


def retry_seat_release(appointment_id, caller_id, role):
    """Re-run the DynamoDB seat release for one patient-cancelled appointment.

    The RDS cancellation commits before the DynamoDB seat release, so a failed
    release leaves the appointment CANCELLED_BY_PATIENT while the slot still
    counts it as booked. The patient UI no longer offers Cancel for that
    appointment, so this endpoint is the repair path.

    Safe to repeat: release_cancelled_seat_once() records each released
    appointment on the slot in the same conditional write that frees the seat,
    so a seat is freed at most once.
    """
    if role not in {"patient", "doctor"}:
        raise ApiError(403, "Only the patient or treating doctor can retry a seat release")

    connection = connect_db()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT appointment_id, patient_id, doctor_id, slot_id,
                          start_at_ist, status
                   FROM appointments WHERE appointment_id = %s""",
                (appointment_id,),
            )
            appointment = cursor.fetchone()
    finally:
        connection.close()

    if not appointment:
        raise ApiError(404, "Appointment was not found")
    owner_id = appointment["patient_id"] if role == "patient" else appointment["doctor_id"]
    if int(owner_id) != caller_id:
        raise ApiError(404, "Appointment was not found")
    if str(appointment["status"]).upper() != "CANCELLED_BY_PATIENT":
        raise ApiError(409, "Only patient-cancelled appointments need a seat release retry")

    doctor_id = int(appointment["doctor_id"])
    slot_id = str(appointment["slot_id"])
    slot_time = appointment_slot_time(appointment)
    try:
        released = release_cancelled_seat_once(
            appointment_id,
            doctor_id,
            slot_time,
            slot_id,
            cancellation_type="PATIENT",
        )
    except ApiError:
        raise
    except Exception:
        logger.exception("Seat release retry failed appointment_id=%s", appointment_id)
        raise ApiError(503, "Slot capacity could not be updated. Retry shortly.")

    if released:
        # Wake the waitlist exactly as the original cancellation would have.
        publish_event("SlotSeatFreed", {
            "slot_id": slot_id,
            "doctor_id": doctor_id,
            "slot_time": slot_time,
            "appointment_id": appointment_id,
            "freed_seats": 1,
        })
    return {
        "appointment_id": appointment_id,
        "seat_released_now": released,
        "already_released": not released,
    }


def appointment_detail(appointment_id, caller_id, role):
    if role == "patient":
        where, value = "a.patient_id = %s", caller_id
    elif role == "doctor":
        where, value = "a.doctor_id = %s", caller_id
    else:
        raise ApiError(403, "Only patients and doctors can view appointment details")

    connection = connect_db()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""SELECT a.appointment_id, a.patient_id, a.doctor_id,
                           a.hospital_id, a.consultation_type_id, a.slot_id,
                           a.start_at_ist, a.end_at_ist, a.timezone, a.status,
                           a.consultation_fee, a.reschedule_count,
                           a.cancelled_at_ist, a.created_at, a.updated_at,
                           d.first_name AS doctor_first_name,
                           d.last_name AS doctor_last_name,
                           h.hospital_name, h.branch_name, h.city,
                           ct.type_name AS consultation_type
                    FROM appointments a
                    JOIN doctors d ON d.doctor_id = a.doctor_id
                    JOIN hospitals h ON h.hospital_id = a.hospital_id
                    JOIN consultation_types ct
                      ON ct.consultation_type_id = a.consultation_type_id
                    WHERE a.appointment_id = %s AND {where}
                    LIMIT 1""",
                (appointment_id, value),
            )
            item = cursor.fetchone()
            if not item:
                raise ApiError(404, "Appointment was not found")
            return item
    finally:
        connection.close()


def list_refunds(caller_id, role):
    if role == "patient":
        where, value = "a.patient_id = %s", caller_id
    elif role == "doctor":
        where, value = "a.doctor_id = %s", caller_id
    else:
        raise ApiError(403, "Only patients and doctors can view refund records")

    connection = connect_db()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""SELECT r.refund_id, r.appointment_id, r.cancellation_type,
                           COALESCE(
                               NULLIF(r.original_fee, 0),
                               NULLIF(a.consultation_fee, 0),
                               ct.consultation_fee
                           ) AS original_fee,
                           r.refund_percentage,
                           CASE
                               WHEN r.refund_amount > 0 THEN r.refund_amount
                               ELSE ROUND(
                                   COALESCE(
                                       NULLIF(r.original_fee, 0),
                                       NULLIF(a.consultation_fee, 0),
                                       ct.consultation_fee
                                   ) * r.refund_percentage / 100,
                                   2
                               )
                           END AS refund_amount,
                           r.created_at, a.start_at_ist, a.end_at_ist, a.slot_id,
                           a.status,
                           p.first_name AS patient_first_name,
                           p.last_name AS patient_last_name,
                           p.email AS patient_email,
                           d.first_name AS doctor_first_name,
                           d.last_name AS doctor_last_name
                    FROM refund_ledger r
                    JOIN appointments a ON a.appointment_id = r.appointment_id
                    JOIN consultation_types ct
                      ON ct.consultation_type_id = a.consultation_type_id
                    JOIN patients p ON p.patient_id = a.patient_id
                    JOIN doctors d ON d.doctor_id = a.doctor_id
                    WHERE {where}
                    ORDER BY r.created_at DESC, r.refund_id DESC""",
                (value,),
            )
            return cursor.fetchall()
    finally:
        connection.close()


def lambda_handler(event, context):
    request_id = getattr(context, "aws_request_id", "unknown")
    method = str(event.get("httpMethod") or "").upper()
    path = get_path(event)
    caller_id, role = get_auth(event)

    logger.info(
        "APPOINTMENT REQUEST START request_id=%s method=%s path=%s role=%s",
        request_id, method, path, role,
    )

    try:
        if not caller_id:
            raise ApiError(401, "Authentication is required")

        if method == "POST" and path == "/appointments":
            if role != "patient":
                raise ApiError(403, "Only patients can book appointments")
            return book_appointment(event, caller_id, request_id)

        if method == "GET" and path == "/appointments":
            return response(200, {
                "message": "Appointments retrieved successfully",
                "appointments": list_appointments(caller_id, role),
            })

        if method == "GET" and path == "/appointments/refunds":
            return response(200, {
                "message": "Refund history retrieved successfully",
                "refunds": list_refunds(caller_id, role),
            })

        if method == "POST" and path == "/appointments/doctor-cancel-slot":
            if role != "doctor":
                raise ApiError(403, "Only doctors can cancel their own slots")
            return response(200, cancel_doctor_slot(event, caller_id))

        parts = [part for part in path.split("/") if part]
        if len(parts) == 2 and parts[0] == "appointments":
            try:
                appointment_id = int(parts[1])
            except ValueError:
                raise ApiError(400, "appointment_id must be an integer")
            if appointment_id <= 0:
                raise ApiError(400, "appointment_id must be positive")
            if method == "GET":
                return response(200, {
                    "message": "Appointment retrieved successfully",
                    "appointment": appointment_detail(appointment_id, caller_id, role),
                })

        if len(parts) == 3 and parts[0] == "appointments" and parts[2] == "retry-seat-release" and method == "POST":
            try:
                appointment_id = int(parts[1])
            except ValueError:
                raise ApiError(400, "appointment_id must be an integer")
            if appointment_id <= 0:
                raise ApiError(400, "appointment_id must be positive")
            return response(200, {
                "message": "Seat release checked",
                "result": retry_seat_release(appointment_id, caller_id, role),
            })

        if len(parts) == 3 and parts[0] == "appointments" and parts[2] == "cancel" and method == "POST":
            try:
                appointment_id = int(parts[1])
            except ValueError:
                raise ApiError(400, "appointment_id must be an integer")
            if appointment_id <= 0:
                raise ApiError(400, "appointment_id must be positive")
            reason = None
            if role == "doctor":
                # Optional; a missing or unreadable body keeps the normal cancel.
                try:
                    reason = str(parse_body(event).get("reason") or "").upper() or None
                except ApiError:
                    reason = None
                if reason not in DOCTOR_CANCEL_REASONS:
                    reason = None
            result = cancel_appointment(appointment_id, caller_id, role, reason=reason)
            return response(200, {
                "message": "Appointment cancelled successfully",
                "cancellation": result,
            })

        if len(parts) == 3 and parts[0] == "appointments" and parts[2] == "outcome" and method == "POST":
            if role != "doctor":
                raise ApiError(403, "Only the treating doctor can record an appointment outcome")
            try:
                appointment_id = int(parts[1])
            except ValueError:
                raise ApiError(400, "appointment_id must be an integer")
            if appointment_id <= 0:
                raise ApiError(400, "appointment_id must be positive")
            body = parse_body(event)
            result = mark_appointment_outcome(appointment_id, caller_id, body.get("outcome"))
            return response(200, {
                "message": "Appointment outcome recorded successfully",
                "appointment": result,
            })

        if method == "PATCH" and len(parts) == 2 and parts[0] == "appointments":
            # Reschedule is started here (existing API route) and runs as a Step Functions saga.
            if role != "patient":
                raise ApiError(403, "Only patients can reschedule their appointments")
            from lambdas.reschedule.reschedule import start_reschedule
            return start_reschedule(event, caller_id)

        raise ApiError(404, "Route not found")

    except ApiError as error:
        payload = {"message": error.message}
        if error.details:
            payload["details"] = error.details
        return response(error.status_code, payload)
    except pymysql.err.IntegrityError:
        logger.exception("Appointment database integrity error request_id=%s", request_id)
        return response(409, {"message": "This booking conflicts with an existing appointment"})
    except Exception:
        logger.exception("Appointment request failed request_id=%s", request_id)
        return response(500, {"message": "Internal server error"})
    finally:
        logger.info("APPOINTMENT REQUEST END request_id=%s", request_id)