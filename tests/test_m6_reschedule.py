"""Reschedule saga: happy path, every compensation path, rejection rules, and
replay safety. The saga driver below mirrors statemachines/reschedule-saga.asl.json
step by step."""

import json
from datetime import datetime, timedelta

import pytest

from lambdas.appointment import appointment as appt
from lambdas.common import seats
from lambdas.common.seats import MemorySlotStore
from lambdas.reschedule import reschedule as rs

IST = appt.IST
DOCTOR = "42"


def iso(dt):
    return dt.replace(tzinfo=IST).isoformat(timespec="seconds")


NOW = datetime.now(IST).replace(tzinfo=None)
ORIGINAL_START = NOW + timedelta(days=3)
TARGET_START = NOW + timedelta(days=4)
ORIGINAL_KEY = {"doctorId": DOCTOR, "slotTime": iso(ORIGINAL_START)}
TARGET_KEY = {"doctorId": DOCTOR, "slotTime": iso(TARGET_START)}
ORIGINAL_SLOT_ID = f"{DOCTOR}#7#3#{iso(ORIGINAL_START)}"
TARGET_SLOT_ID = f"{DOCTOR}#7#3#{iso(TARGET_START)}"


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self.result = None
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        sql_norm = " ".join(sql.split())
        if sql_norm.startswith("SELECT * FROM appointments"):
            row = self.db.rows.get(params[0])
            self.result = dict(row) if row else None
        elif sql_norm.startswith("SELECT patient_id, status, reschedule_count, start_at_ist FROM appointments"):
            # Return ONLY the selected columns, like MySQL. Returning the whole
            # row here once hid a production bug (start_at_ist not selected).
            row = self.db.rows.get(params[0])
            cols = ("patient_id", "status", "reschedule_count", "start_at_ist")
            self.result = {c: row[c] for c in cols} if row else None
        elif "AS doctor_week_count" in sql_norm:
            patient_id, doctor_id, *rest = params
            statuses = rest[:4]
            week_start, week_end = rest[4], rest[5]
            exclude_id = rest[6] if len(rest) > 6 else None
            self.db.week_queries.append(params)
            self.result = {"doctor_week_count": sum(
                1 for r in self.db.rows.values()
                if r["patient_id"] == patient_id and r["doctor_id"] == doctor_id
                and r["status"] in statuses and week_start <= r["start_at_ist"] < week_end
                and r["appointment_id"] != exclude_id)}
        elif sql_norm.startswith("SELECT slot_id, reschedule_count, status FROM appointments"):
            row = self.db.rows.get(params[0])
            self.result = dict(row) if row else None
        elif sql_norm.startswith("SELECT patient_id FROM patients"):
            self.result = {"patient_id": params[0]}
        elif "a.start_at_ist < %s AND a.end_at_ist > %s" in sql_norm:
            patient_id, end, start, exclude_id = params
            self.result = next((dict(r) for r in self.db.rows.values()
                                if r["patient_id"] == patient_id and r["status"] in ("CONFIRMED", "BOOKED")
                                and r["start_at_ist"] < end and r["end_at_ist"] > start
                                and r["appointment_id"] != exclude_id), None)
        elif sql_norm.startswith("UPDATE appointments"):
            if self.db.fail_commit:
                self.db.fail_commit = False
                raise RuntimeError("injected RDS failure during commit")
            slot_id, hospital_id, start, end, appointment_id, expected_count, max_count = params
            row = self.db.rows[appointment_id]
            if (row["status"] == "CONFIRMED" and row["reschedule_count"] == expected_count
                    and row["reschedule_count"] < max_count):
                row.update(slot_id=slot_id, hospital_id=hospital_id, start_at_ist=start,
                           end_at_ist=end, reschedule_count=expected_count + 1)
                self.rowcount = 1
            else:
                self.rowcount = 0

    def fetchone(self):
        return self.result


class FakeDB:
    def __init__(self, appointment_row):
        self.rows = {appointment_row["appointment_id"]: appointment_row}
        self.fail_commit = False
        self.commits = 0
        self.week_queries = []

    def connect(self):
        db = self

        class Connection:
            def cursor(self):
                return FakeCursor(db)

            def commit(self):
                db.commits += 1

            def rollback(self):
                pass

            def close(self):
                pass
        return Connection()


def appointment_row(start=ORIGINAL_START, count=0, patient_id=7):
    return {
        "appointment_id": 1, "patient_id": patient_id, "doctor_id": int(DOCTOR),
        "hospital_id": 7, "consultation_type_id": 3, "slot_id": ORIGINAL_SLOT_ID,
        "start_at_ist": start, "end_at_ist": start + timedelta(minutes=30),
        "status": "CONFIRMED", "reschedule_count": count, "consultation_fee": "500.00",
    }


def slot(key, slot_id, booked=0, capacity=1, status="AVAILABLE"):
    start = datetime.fromisoformat(key["slotTime"]).replace(tzinfo=None)
    return {
        "slotId": slot_id, "capacity": capacity, "bookedCount": booked, "heldCount": 0,
        "seatRevision": 0, "status": status, "isBlackout": False, "consultationTypeId": "3",
        "hospitalId": 7, "endTime": iso(start + timedelta(minutes=30)),
    }


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(appt, "emit_metric", lambda *a, **k: None)
    events = []
    monkeypatch.setattr(appt, "publish_event", lambda name, detail: events.append((name, detail)) or True)
    store = MemorySlotStore([
        (ORIGINAL_KEY, slot(ORIGINAL_KEY, ORIGINAL_SLOT_ID, booked=1)),
        (TARGET_KEY, slot(TARGET_KEY, TARGET_SLOT_ID)),
    ])
    rs.set_store(store)
    db = FakeDB(appointment_row())
    monkeypatch.setattr(appt, "connect_db", db.connect)
    return {"store": store, "db": db, "events": events}


def run_saga(world, *, fail_at=None, start_state=None):
    """Drive the saga in the same order as the state machine."""
    state = start_state or {"patient_id": 7, "appointment_id": 1,
                            "target_slot_time": iso(TARGET_START)}
    state = {**state, "validated": {"result": rs.validate(state)}}
    record = state["validated"]["result"]
    if fail_at == "commit_appointment":
        world["db"].fail_commit = True
    rs.claim_target(record)
    try:
        if fail_at == "release_original":
            raise RuntimeError("injected release failure")
        rs.release_original(record)
        rs.commit_appointment(record)
    except Exception:
        if fail_at == "release_original":
            rs.compensate_target(record)
            return "COMPENSATED"
        # Commit failed after the original was released: restore the original seat.
        try:
            rs.reclaim_original(record)
        except seats.SeatUnavailable:
            rs.compensate_target(record)
            return "RECONCILIATION_REQUIRED"
        rs.compensate_target(record)
        return "COMPENSATED"
    rs.publish_rescheduled(record)
    return "RESCHEDULED"


def counts(world):
    return (world["store"].get(ORIGINAL_KEY)["bookedCount"],
            world["store"].get(TARGET_KEY)["bookedCount"])


def test_successful_reschedule_moves_patient_and_frees_original(world):
    assert run_saga(world) == "RESCHEDULED"
    assert world["db"].rows[1]["slot_id"] == TARGET_SLOT_ID
    assert world["db"].rows[1]["reschedule_count"] == 1
    assert counts(world) == (0, 1)
    # The freed original seat is offered to that slot's waitlist.
    assert [name for name, _ in world["events"]] == ["AppointmentRescheduled", "SlotSeatFreed"]


def test_forced_release_failure_compensates_and_patient_keeps_one_appointment(world):
    assert run_saga(world, fail_at="release_original") == "COMPENSATED"
    assert world["db"].rows[1]["slot_id"] == ORIGINAL_SLOT_ID
    assert world["db"].rows[1]["status"] == "CONFIRMED"
    assert counts(world) == (1, 0), "target claim must be undone"


def test_rds_failure_after_release_reclaims_original_and_undoes_target(world):
    assert run_saga(world, fail_at="commit_appointment") == "COMPENSATED"
    assert world["db"].rows[1]["slot_id"] == ORIGINAL_SLOT_ID
    assert counts(world) == (1, 0)


def test_seat_lost_during_compensation_is_reported_for_reconciliation(world, monkeypatch):
    original = seats.book_seat

    def steal_original(store, key, token):
        # Another patient takes the released original before the re-claim runs.
        if key == ORIGINAL_KEY and token.startswith("reclaim:"):
            raise seats.SeatUnavailable("taken by another patient")
        return original(store, key, token)

    monkeypatch.setattr(seats, "book_seat", steal_original)
    assert run_saga(world, fail_at="commit_appointment") == "RECONCILIATION_REQUIRED"


def test_full_target_fails_cleanly_and_original_is_unchanged(world):
    world["store"].items[MemorySlotStore._k(TARGET_KEY)]["bookedCount"] = 1
    world["store"].items[MemorySlotStore._k(TARGET_KEY)]["status"] = "FULLY_BOOKED"
    with pytest.raises(seats.SeatUnavailable):
        run_saga(world)
    assert world["db"].rows[1]["slot_id"] == ORIGINAL_SLOT_ID
    assert counts(world) == (1, 1)


def test_reschedule_limit_is_enforced(world):
    world["db"].rows[1]["reschedule_count"] = 2
    with pytest.raises(rs.RescheduleRejected) as error:
        rs.validate({"patient_id": 7, "appointment_id": 1, "target_slot_time": iso(TARGET_START)})
    assert error.value.status_code == 409


def test_reschedule_limit_is_two_and_not_configurable(world, monkeypatch):
    assert rs.MAX_RESCHEDULES_PER_APPOINTMENT == 2
    # Even a higher SSM/env override must not allow a third reschedule.
    monkeypatch.setenv("MEDISLOT_RESCHEDULE_MAX_ATTEMPTS", "10")
    world["db"].rows[1]["reschedule_count"] = 2
    with pytest.raises(rs.RescheduleRejected) as error:
        rs.validate({"patient_id": 7, "appointment_id": 1, "target_slot_time": iso(TARGET_START)})
    assert "maximum" in str(error.value)
    # A second reschedule (count 1 -> 2) is still allowed.
    world["db"].rows[1]["reschedule_count"] = 1
    assert rs.validate({"patient_id": 7, "appointment_id": 1,
                        "target_slot_time": iso(TARGET_START)})["reschedule_count"] == 1


def test_reschedule_api_rejects_third_reschedule_synchronously(world):
    world["db"].rows[1]["reschedule_count"] = 2

    class NeverCalledSfn:
        def start_execution(self, **kwargs):
            raise AssertionError("saga must not start once the limit is reached")

    event = {"httpMethod": "PATCH", "path": "/appointments/1",
             "body": json.dumps({"target_slot_time": iso(TARGET_START)})}
    with pytest.raises(appt.ApiError) as error:
        rs.start_reschedule(event, 7, client=NeverCalledSfn(), state_machine_arn="arn:sfn")
    assert error.value.status_code == 409


def test_reschedule_within_six_hours_is_rejected(world):
    world["db"].rows[1]["start_at_ist"] = datetime.now(IST).replace(tzinfo=None) + timedelta(hours=3)
    with pytest.raises(rs.RescheduleRejected):
        rs.validate({"patient_id": 7, "appointment_id": 1, "target_slot_time": iso(TARGET_START)})


def test_another_patients_appointment_is_not_visible(world):
    with pytest.raises(rs.RescheduleRejected) as error:
        rs.validate({"patient_id": 99, "appointment_id": 1, "target_slot_time": iso(TARGET_START)})
    assert error.value.status_code == 404


def test_target_must_use_same_consultation_type(world):
    world["store"].items[MemorySlotStore._k(TARGET_KEY)]["consultationTypeId"] = "4"
    with pytest.raises(rs.RescheduleRejected):
        rs.validate({"patient_id": 7, "appointment_id": 1, "target_slot_time": iso(TARGET_START)})


def test_replayed_release_frees_one_seat_only(world):
    record = rs.validate({"patient_id": 7, "appointment_id": 1, "target_slot_time": iso(TARGET_START)})
    rs.release_original(record)
    rs.release_original(record)
    assert counts(world)[0] == 0


def test_state_machine_only_calls_implemented_operations():
    import json
    import os
    path = os.path.join(os.path.dirname(__file__), "..", "statemachines", "reschedule-saga.asl.json")
    definition = json.load(open(path))
    called = set()
    for state in definition["States"].values():
        payload = state.get("Parameters", {}).get("Payload", {})
        if "operation" in payload:
            called.add(payload["operation"])
    implemented = set(rs.OPERATIONS) | {"validate"}
    assert called <= implemented, called - implemented


class FakeSfn:
    def __init__(self):
        self.calls = []
        self.existing = set()

    def start_execution(self, stateMachineArn, name, input):
        from botocore.exceptions import ClientError
        self.calls.append((name, input))
        if name in self.existing:
            raise ClientError({"Error": {"Code": "ExecutionAlreadyExists", "Message": "dup"}}, "StartExecution")
        self.existing.add(name)
        return {"executionArn": f"arn:exec:{name}"}


def patch_event(appointment_id, target, patient_role="patient", patient_id="7"):
    import json
    return {
        "httpMethod": "PATCH", "path": f"/appointments/{appointment_id}",
        "body": json.dumps({"target_slot_time": target}),
        "requestContext": {"authorizer": {"profileId": patient_id, "role": patient_role}},
    }


def test_patch_starts_one_execution_and_retry_reuses_it(monkeypatch, world):
    monkeypatch.setenv("RESCHEDULE_STATE_MACHINE_ARN", "arn:sm")
    sfn = FakeSfn()
    monkeypatch.setattr(rs, "get_sfn", lambda: sfn)
    first = rs.lambda_handler(patch_event(1, iso(TARGET_START)), None)
    second = rs.lambda_handler(patch_event(1, iso(TARGET_START)), None)
    assert first["statusCode"] == 202 and second["statusCode"] == 202
    assert len(sfn.existing) == 1, "a retried PATCH must not start a second saga"
    first_name = sfn.calls[0][0]
    world["db"].rows[1]["reschedule_count"] = 1
    next_target = iso(TARGET_START + timedelta(days=1))
    third = rs.lambda_handler(patch_event(1, next_target), None)
    assert third["statusCode"] == 202
    assert len(sfn.existing) == 2
    assert sfn.calls[-1][0] != first_name, "a later reschedule must have a distinct execution name"


def test_patch_requires_patient_role(monkeypatch):
    monkeypatch.setenv("RESCHEDULE_STATE_MACHINE_ARN", "arn:sm")
    monkeypatch.setattr(rs, "get_sfn", lambda: FakeSfn())
    result = rs.lambda_handler(patch_event(1, iso(TARGET_START), patient_role="doctor"), None)
    assert result["statusCode"] == 403


def test_patch_without_authentication_is_401(monkeypatch):
    monkeypatch.setenv("RESCHEDULE_STATE_MACHINE_ARN", "arn:sm")
    event = patch_event(1, iso(TARGET_START))
    event["requestContext"] = {}
    assert rs.lambda_handler(event, None)["statusCode"] == 401


def test_appointment_lambda_delegates_patch_to_reschedule(monkeypatch):
    """The existing appointments proxy routes PATCH to the Appointment Lambda, which hands it to the saga starter."""
    from lambdas.appointment import appointment as module
    monkeypatch.setenv("RESCHEDULE_STATE_MACHINE_ARN", "arn:sm")
    sfn = FakeSfn()
    monkeypatch.setattr(rs, "get_sfn", lambda: sfn)
    # The saga starter now reads the appointment's persisted reschedule_count
    # before naming the Step Functions execution. Keep this proxy test isolated
    # from AWS Secrets Manager/RDS by supplying the same in-memory DB used by
    # the other reschedule tests.
    db = FakeDB(appointment_row())
    monkeypatch.setattr(appt, "connect_db", db.connect)
    event = patch_event(1, iso(TARGET_START))
    event["httpMethod"] = "PATCH"
    context = type("Ctx", (), {"aws_request_id": "req-1"})()
    result = module.lambda_handler(event, context)
    assert result["statusCode"] == 202
    assert len(sfn.existing) == 1

def test_booking_history_exposes_reschedule_count_and_patient_ui_displays_it():
    """History needs the persisted saga counter to label successfully moved bookings."""
    import pathlib

    project_root = pathlib.Path(__file__).resolve().parents[1]
    appointment_source = (project_root / "lambdas/appointment/appointment.py").read_text()
    patient_template = (
        project_root / "frontend/app/templates/components/patient_dashboard.html"
    ).read_text()
    doctor_source = (project_root / "lambdas/doctor/doctor.py").read_text()
    doctor_template = (project_root / "frontend/app/templates/doctor_page.html").read_text()

    assert "a.reschedule_count, a.created_at" in appointment_source
    assert "booking.reschedule_count|default(0)|int > 0" in patient_template
    assert "Rescheduled</span>" in patient_template
    assert "a.start_at_ist, a.end_at_ist, a.status, a.reschedule_count" in doctor_source
    assert "p.reschedule_count|default(0)|int > 0" in doctor_template
    assert "a.reschedule_count|default(0)|int > 0" in doctor_template



# TARGET_START truncated to whole seconds, exactly as the saga parses it.
TARGET_AT = datetime.fromisoformat(iso(TARGET_START)).replace(tzinfo=None)


def _other_doctor_appointment(start, minutes=60, appointment_id=2, patient_id=7):
    return {
        "appointment_id": appointment_id, "patient_id": patient_id, "doctor_id": 99,
        "hospital_id": 8, "consultation_type_id": 3, "slot_id": "99#8#3#x",
        "start_at_ist": start, "end_at_ist": start + timedelta(minutes=minutes),
        "status": "CONFIRMED", "reschedule_count": 0, "consultation_fee": "500.00",
    }


def test_reschedule_may_overlap_another_doctors_appointment(world):
    # Patient appointments with different doctors may overlap by design.
    world["db"].rows[2] = _other_doctor_appointment(TARGET_AT - timedelta(minutes=15))
    assert run_saga(world) == "RESCHEDULED"


def test_reschedule_back_to_back_with_another_appointment_is_allowed(world):
    # Other appointment ends exactly when the target slot starts: not an overlap.
    world["db"].rows[2] = _other_doctor_appointment(TARGET_AT - timedelta(minutes=60))
    assert run_saga(world) == "RESCHEDULED"


def test_overlap_created_after_validation_does_not_block_commit(world):
    record = rs.validate({"patient_id": 7, "appointment_id": 1, "target_slot_time": iso(TARGET_START)})
    rs.claim_target(record)
    rs.release_original(record)
    # A concurrent booking for another doctor may overlap; it is not a conflict.
    world["db"].rows[2] = _other_doctor_appointment(TARGET_AT + timedelta(minutes=10))
    assert rs.commit_appointment(record)["committed"] is True
    assert world["db"].rows[1]["slot_id"] == record["target_slot_id"]



def test_publish_rescheduled_retries_when_slot_seat_freed_event_cannot_be_published(world, monkeypatch):
    record = rs.validate({"patient_id": 7, "appointment_id": 1, "target_slot_time": iso(TARGET_START)})
    published = []

    def publish(name, detail):
        published.append(name)
        return name != "SlotSeatFreed"

    monkeypatch.setattr(appt, "publish_event", publish)
    with pytest.raises(RuntimeError, match="SlotSeatFreed"):
        rs.publish_rescheduled(record)
    assert published == ["AppointmentRescheduled", "SlotSeatFreed"]
