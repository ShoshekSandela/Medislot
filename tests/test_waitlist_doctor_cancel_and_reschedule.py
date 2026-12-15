"""Case 1: a doctor cancels a booked slot (for a blackout, or a single-seat slot)
-> every booking in it is cancelled, its waitlist is cancelled, and every
patient is notified; the seat is never offered.

Case 2: a patient reschedules -> the freed original seat is held for the first
waitlisted patient for 15 minutes, then passed to the next, and so on.
"""

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from lambdas.appointment import appointment as appt
from lambdas.common import repos
from lambdas.common.seats import MemorySlotStore
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-southeast-2")  # doctor.py builds a client at import
from lambdas.doctor import doctor as doctor_module  # noqa: E402
from lambdas.hold_offers import hold_offers as ho
from lambdas.notification import email_templates, notification
from lambdas.reschedule import reschedule as rs
from lambdas.waitlist import waitlist as wl
from tests.test_m6_reschedule import (  # noqa: F401  (world is a fixture)
    ORIGINAL_KEY, ORIGINAL_SLOT_ID, TARGET_START, counts, iso, run_saga, world,
)

ROOT = Path(__file__).resolve().parents[1]
IST = appt.IST
DOCTOR = 42
NOW_EPOCH = 1_800_000_000
START = (datetime.now(IST).replace(tzinfo=None) + timedelta(days=5)).replace(
    hour=9, minute=0, second=0, microsecond=0)
SLOT_TIME = START.replace(tzinfo=IST).isoformat(timespec="seconds")
SLOT_ID = f"{DOCTOR}#7#3#{SLOT_TIME}"
KEY = {"doctorId": str(DOCTOR), "slotTime": SLOT_TIME}


def slot_item(capacity=1, booked=1, held=0, status="FULLY_BOOKED"):
    return {"doctorId": str(DOCTOR), "slotTime": SLOT_TIME, "slotId": SLOT_ID,
            "capacity": capacity, "bookedCount": booked, "heldCount": held, "seatRevision": 0,
            "status": status, "isBlackout": False, "consultationTypeId": "3", "hospitalId": 7,
            "endTime": (START + timedelta(minutes=30)).replace(tzinfo=IST).isoformat(timespec="seconds")}


def waitlist_entry(patient_id, second, status="WAITING", slot_id=SLOT_ID, slot_time=SLOT_TIME):
    joined = datetime(2026, 11, 26, 10, 0, second).isoformat(timespec="microseconds")
    return {"patientId": str(patient_id), "waitlistSortKey": f"{joined}#{slot_id}", "slotId": slot_id,
            "doctorId": str(DOCTOR), "slotTime": slot_time, "joinedAt": joined, "status": status}


# ---------------------------------------------------------------------------
# In-memory MySQL + DynamoDB for the doctor-cancel chain
# ---------------------------------------------------------------------------

class FakeDB:
    def __init__(self, appointments):
        self.appointments = {a["appointment_id"]: a for a in appointments}
        self.ledger = []

    def connect(self):
        db = self

        class Cursor:
            def __enter__(self): return self
            def __exit__(self, *exc): return False

            def execute(self, sql, params=()):
                sql = " ".join(sql.split())
                self.rows = []
                if sql.startswith("SELECT appointment_id, doctor_id, slot_id, start_at_ist, status, "
                                  "consultation_fee FROM appointments"):
                    row = db.appointments.get(params[0])
                    self.rows = [dict(row)] if row else []
                elif sql.startswith("SELECT * FROM appointments WHERE doctor_id = %s AND start_at_ist = %s"):
                    self.rows = [dict(a) for a in db.appointments.values()
                                 if a["doctor_id"] == params[0] and a["start_at_ist"] == params[1]
                                 and a["status"] in ("CONFIRMED", "BOOKED")]
                elif sql.startswith("INSERT INTO refund_ledger"):
                    db.ledger.append({"appointment_id": params[0], "refund_amount": params[2]})
                elif sql.startswith("UPDATE appointments SET status = %s"):
                    row = db.appointments[params[2]]
                    if row["status"] in ("CONFIRMED", "BOOKED"):
                        row["status"] = params[0]
                elif sql.startswith("SELECT a.appointment_id, a.patient_id, r.refund_amount"):
                    self.rows = [{"appointment_id": l["appointment_id"],
                                  "patient_id": db.appointments[l["appointment_id"]]["patient_id"],
                                  "refund_amount": l["refund_amount"]} for l in db.ledger]
                else:
                    raise AssertionError("unexpected SQL: " + sql)

            def fetchone(self): return self.rows[0] if self.rows else None
            def fetchall(self): return list(self.rows)

        class Connection:
            def cursor(self): return Cursor()
            def commit(self): pass
            def rollback(self): pass
            def close(self): pass

        return Connection()


class FakeSlotsTable:
    """Applies the doctor-cancel status transitions to the shared memory store."""

    def __init__(self, store):
        self.store = store

    def update_item(self, Key, ExpressionAttributeValues, **kwargs):
        item = self.store.items[MemorySlotStore._k(Key)]
        values = ExpressionAttributeValues
        if ":cancelling" in values and ":available" in values:
            assert item["status"] == values[":available"]
            item["status"] = "CANCELLING"
        elif ":cancelled" in values:
            item.update(status="SLOT_CANCELLED_BY_DOCTOR", bookedCount=0, heldCount=0)
        elif ":status" in values:
            item["status"] = values[":status"]


def appointment_row(appointment_id, patient_id, status="CONFIRMED"):
    return {"appointment_id": appointment_id, "patient_id": patient_id, "doctor_id": DOCTOR,
            "slot_id": SLOT_ID, "start_at_ist": START, "end_at_ist": START + timedelta(minutes=30),
            "status": status, "consultation_fee": "1000.00"}


@pytest.fixture
def clinic(monkeypatch):
    events = []
    monkeypatch.setattr(appt, "publish_event", lambda name, detail: events.append((name, detail)) or True)
    monkeypatch.setattr(appt, "emit_metric", lambda *a, **k: None)
    store = MemorySlotStore([(KEY, slot_item())])
    repo = repos.MemoryWaitlistRepo()
    wl.set_backends(store, repo)
    db = FakeDB([appointment_row(100, patient_id=1)])
    monkeypatch.setattr(appt, "connect_db", db.connect)
    monkeypatch.setattr(appt, "slots_table", FakeSlotsTable(store))
    monkeypatch.setattr(appt, "get_slot", lambda doctor_id, slot_time: dict(store.get(
        {"doctorId": str(doctor_id), "slotTime": slot_time}) or {}) or (_ for _ in ()).throw(
        appt.ApiError(404, "Appointment slot was not found")))
    # Patient B is waiting; patient C holds a live offer for a seat freed earlier.
    repo.put_waitlist(waitlist_entry(2, 1))
    repo.put_waitlist(waitlist_entry(3, 2, status="OFFERED"))
    store.items[MemorySlotStore._k(KEY)]["heldCount"] = 0
    repo.put_offer({"offerId": "offer-c", "patientId": "3", "slotId": SLOT_ID, "doctorId": str(DOCTOR),
                    "slotTime": SLOT_TIME, "offerStatus": "PENDING", "expiresAt": NOW_EPOCH + 900,
                    "waitlistSortKey": waitlist_entry(3, 2)["waitlistSortKey"], "holdToken": "freed:99"})
    return {"events": events, "store": store, "repo": repo, "db": db}


def names(events):
    return [name for name, _ in events]


# ---------------------------------------------------------------------------
# Case 1
# ---------------------------------------------------------------------------

def test_doctor_blackout_cancel_cancels_booking_and_whole_waitlist_and_notifies_everyone(clinic):
    result = appt.cancel_appointment(100, DOCTOR, "doctor", reason="BLACKOUT")

    # Patient A: cancelled with a full refund, same response shape as before.
    assert clinic["db"].appointments[100]["status"] == "CANCELLED_BY_DOCTOR"
    assert result["status"] == "CANCELLED_BY_DOCTOR" and result["cancellation_type"] == "DOCTOR"
    assert result["refund_amount"] == "1000.00" and result["refund_percentage"] == "100"
    assert result["slot_cancelled"] is True

    # The slot is closed for good: no seat is free and nothing can book it.
    slot = clinic["store"].get(KEY)
    assert slot["status"] == "SLOT_CANCELLED_BY_DOCTOR"
    assert slot["bookedCount"] == 0 and slot["heldCount"] == 0

    # Patients B and C: removed from the waitlist, C's offer withdrawn.
    assert all(e["status"] == "CANCELLED_BY_DOCTOR" for e in clinic["repo"].entries_for_slot(SLOT_ID))
    assert clinic["repo"].get_offer("offer-c")["offerStatus"] == "CANCELLED"
    assert wl.list_for_patient(2) == [] and wl.list_for_patient(3) == []

    # Every patient is notified; the seat is never offered to the waitlist.
    assert "SlotSeatFreed" not in names(clinic["events"])
    cancelled = [d for n, d in clinic["events"] if n == "AppointmentCancelled"]
    assert [d["patient_id"] for d in cancelled] == [1] and cancelled[0]["reason"] == "BLACKOUT"
    waitlisted = {d["patient_id"]: d for n, d in clinic["events"] if n == "WaitlistCancelledByDoctor"}
    assert set(waitlisted) == {2, 3}
    assert all(d["reason"] == "BLACKOUT" for d in waitlisted.values())
    assert waitlisted[3]["previous_status"] == "OFFERED"
    assert result["waitlist_cleanup"] == {"removed_waitlists": 2, "cancelled_offers": 1, "notified_patients": 2}


def test_single_seat_slot_cancelled_by_doctor_closes_slot_without_blackout_reason(clinic):
    appt.cancel_appointment(100, DOCTOR, "doctor")
    assert clinic["store"].get(KEY)["status"] == "SLOT_CANCELLED_BY_DOCTOR"
    waitlisted = [d for n, d in clinic["events"] if n == "WaitlistCancelledByDoctor"]
    assert len(waitlisted) == 2 and all(d["reason"] == "SLOT_CANCELLED" for d in waitlisted)
    assert "reason" not in next(d for n, d in clinic["events"] if n == "AppointmentCancelled")


def test_retrying_the_doctor_cancel_does_not_notify_anyone_twice(clinic):
    appt.cancel_appointment(100, DOCTOR, "doctor", reason="BLACKOUT")
    first = list(clinic["events"])
    again = appt.cancel_appointment(100, DOCTOR, "doctor", reason="BLACKOUT")
    new = clinic["events"][len(first):]
    assert again["already_cancelled"] is True
    assert "WaitlistCancelledByDoctor" not in names(new)
    assert "SlotSeatFreed" not in names(new)
    assert again["waitlist_cleanup"]["notified_patients"] == 0


def test_multi_seat_slot_cancel_by_doctor_keeps_existing_behaviour(clinic, monkeypatch):
    clinic["store"].items[MemorySlotStore._k(KEY)]["capacity"] = 10
    calls = []
    monkeypatch.setattr(appt, "_cancel_single_appointment", lambda *a: calls.append(a) or {"ok": 1})
    assert appt.cancel_appointment(100, DOCTOR, "doctor") == {"ok": 1}
    assert calls == [(100, DOCTOR, "doctor")]
    assert clinic["store"].get(KEY)["status"] == "FULLY_BOOKED"
    assert clinic["events"] == []


def test_multi_seat_slot_cleared_for_blackout_closes_the_slot(clinic):
    clinic["store"].items[MemorySlotStore._k(KEY)]["capacity"] = 10
    appt.cancel_appointment(100, DOCTOR, "doctor", reason="BLACKOUT")
    assert clinic["store"].get(KEY)["status"] == "SLOT_CANCELLED_BY_DOCTOR"


def test_patient_cancel_never_takes_the_slot_closing_path(clinic, monkeypatch):
    monkeypatch.setattr(appt, "_doctor_cancel_closes_slot",
                        lambda *a: (_ for _ in ()).throw(AssertionError("patients must not close slots")))
    monkeypatch.setattr(appt, "_cancel_single_appointment", lambda *a: {"path": "single", "args": a})
    assert appt.cancel_appointment(100, 1, "patient", reason="BLACKOUT")["path"] == "single"


def test_appointment_cancelled_elsewhere_meanwhile_falls_back_to_its_own_record(clinic, monkeypatch):
    monkeypatch.setattr(appt, "cancel_doctor_slot_at", lambda *a, **k: {
        "appointments": [], "cancelled_appointments": 0, "slot_id": SLOT_ID, "waitlist_cleanup": {}})
    monkeypatch.setattr(appt, "_cancel_single_appointment", lambda *a: {"path": "single"})
    assert appt.cancel_appointment(100, DOCTOR, "doctor")["path"] == "single"


def test_doctor_cancel_route_reads_blackout_reason_and_tolerates_bad_bodies(monkeypatch):
    seen = []
    monkeypatch.setattr(appt, "cancel_appointment", lambda *a, **k: seen.append(k.get("reason")) or {})

    def call(body, role="doctor"):
        event = {"httpMethod": "POST", "path": "/appointments/100/cancel", "body": body,
                 "requestContext": {"authorizer": {"profileId": "42", "role": role}}}
        return appt.lambda_handler(event, type("Ctx", (), {"aws_request_id": "r"})())["statusCode"]

    assert call(json.dumps({"reason": "blackout"})) == 200
    assert call("{not json") == 200          # unchanged: a bad body never becomes a 400
    assert call(json.dumps({"reason": "ANYTHING"})) == 200
    assert call(json.dumps({"reason": "BLACKOUT"}), role="patient") == 200
    assert seen == ["BLACKOUT", None, None, None]


def test_blackout_window_cancels_only_overlapping_slots(clinic):
    other_time = (START + timedelta(hours=2)).replace(tzinfo=IST).isoformat(timespec="seconds")
    other_id = f"{DOCTOR}#7#3#{other_time}"
    clinic["repo"].put_waitlist(waitlist_entry(9, 9, slot_id=other_id, slot_time=other_time))
    slots = [slot_item(), {**slot_item(), "slotTime": other_time, "slotId": other_id,
                           "endTime": (START + timedelta(hours=2, minutes=30)).replace(tzinfo=IST).isoformat()}]
    # Blackout 09:00-10:00 covers the 09:00 slot only; the 11:00 slot keeps its waitlist.
    totals = wl.cancel_for_doctor_window(DOCTOR, START.isoformat(), (START + timedelta(hours=1)).isoformat(),
                                         slots_in_range=lambda *a: slots)
    assert totals["slots_checked"] == 1 and totals["notified_patients"] == 2
    assert [e["status"] for e in clinic["repo"].entries_for_slot(other_id)] == ["WAITING"]
    # Touching edges do not overlap (same half-open rule as booking).
    touching = wl.cancel_for_doctor_window(DOCTOR, (START + timedelta(minutes=30)).isoformat(),
                                           (START + timedelta(hours=1)).isoformat(),
                                           slots_in_range=lambda *a: slots)
    assert touching["slots_checked"] == 0


def test_held_seat_is_released_when_a_blackout_cancels_an_offer(clinic):
    clinic["store"].items[MemorySlotStore._k(KEY)].update(bookedCount=0, heldCount=1, status="FULLY_BOOKED")
    wl.cancel_for_doctor_slot(SLOT_ID, reason="BLACKOUT")
    assert clinic["store"].get(KEY)["heldCount"] == 0


def test_blackout_save_cleanup_is_off_without_waitlist_wiring_and_never_raises(monkeypatch):
    monkeypatch.delenv("WAITLIST_TABLE_NAME", raising=False)
    assert doctor_module.cancel_blackout_waitlists(42, "2099-01-01 09:00", "2099-01-01 10:00") is None
    monkeypatch.setenv("WAITLIST_TABLE_NAME", "medislot-dev-waitlist")

    def boom(*a, **k):
        raise RuntimeError("dynamodb down")

    monkeypatch.setattr(wl, "cancel_for_doctor_window", boom)
    result = doctor_module.cancel_blackout_waitlists(42, "2099-01-01 09:00", "2099-01-01 10:00")
    assert "error" in result


# ---------------------------------------------------------------------------
# Case 2
# ---------------------------------------------------------------------------

@pytest.fixture
def waitlisted_reschedule(world, monkeypatch):
    repo = repos.MemoryWaitlistRepo()
    wl.set_backends(world["store"], repo)
    for patient, second in ((2, 1), (3, 2), (4, 3)):   # B, C, D in join order
        repo.put_waitlist(waitlist_entry(patient, second, slot_id=ORIGINAL_SLOT_ID,
                                         slot_time=ORIGINAL_KEY["slotTime"]))
    monkeypatch.delenv("MEDISLOT_WAITLIST_HOLD_SECONDS", raising=False)
    return {**world, "repo": repo}


def deliver_seat_freed(env, now_epoch=NOW_EPOCH):
    detail = next(d for n, d in env["events"] if n == "SlotSeatFreed")
    return ho.issue_for_freed_seat(detail, now_epoch=now_epoch,
                                   publish=lambda n, d: env["events"].append((n, d)))


def offered(env):
    return [(e["patientId"], e["status"]) for e in sorted(
        env["repo"].entries_for_slot(ORIGINAL_SLOT_ID), key=lambda e: e["joinedAt"])]


def test_reschedule_offers_the_freed_seat_to_the_first_waitlisted_patient(waitlisted_reschedule):
    env = waitlisted_reschedule
    assert run_saga(env) == "RESCHEDULED"
    freed = next(d for n, d in env["events"] if n == "SlotSeatFreed")
    assert freed["slot_id"] == ORIGINAL_SLOT_ID and freed["freed_seats"] == 1
    assert freed["slot_time"] == ORIGINAL_KEY["slotTime"]

    offer = deliver_seat_freed(env)
    assert offer["patientId"] == "2"
    assert offer["expiresAt"] == NOW_EPOCH + 900, "15-minute grace period"
    assert env["store"].get(ORIGINAL_KEY)["heldCount"] == 1, "normal booking cannot take the held seat"
    assert offered(env) == [("2", "OFFERED"), ("3", "WAITING"), ("4", "WAITING")]


def test_missed_grace_period_passes_the_seat_down_the_waitlist(waitlisted_reschedule):
    env = waitlisted_reschedule
    run_saga(env)
    deliver_seat_freed(env)
    publish = lambda n, d: env["events"].append((n, d))
    # 14 minutes later nothing changes; at 15 minutes B loses it and C gets it.
    assert ho.sweep_expired(now_epoch=NOW_EPOCH + 14 * 60, publish=publish) == []
    ho.sweep_expired(now_epoch=NOW_EPOCH + 900, publish=publish)
    assert offered(env) == [("2", "EXPIRED"), ("3", "OFFERED"), ("4", "WAITING")]
    ho.sweep_expired(now_epoch=NOW_EPOCH + 1800, publish=publish)
    assert offered(env) == [("2", "EXPIRED"), ("3", "EXPIRED"), ("4", "OFFERED")]
    ho.sweep_expired(now_epoch=NOW_EPOCH + 2700, publish=publish)
    # Nobody left: the hold is released and the seat is bookable again.
    assert offered(env) == [("2", "EXPIRED"), ("3", "EXPIRED"), ("4", "EXPIRED")]
    assert env["store"].get(ORIGINAL_KEY)["heldCount"] == 0
    assert env["store"].get(ORIGINAL_KEY)["status"] == "AVAILABLE"


def test_redelivered_seat_freed_event_never_holds_a_second_seat(waitlisted_reschedule):
    env = waitlisted_reschedule
    run_saga(env)
    assert deliver_seat_freed(env) is not None
    assert deliver_seat_freed(env) is None
    assert env["store"].get(ORIGINAL_KEY)["heldCount"] == 1


def test_each_reschedule_hop_has_its_own_hold_token(waitlisted_reschedule):
    env = waitlisted_reschedule
    run_saga(env)
    token = next(d for n, d in env["events"] if n == "SlotSeatFreed")["hold_token"]
    assert token == "rescheduled:1:0"
    # A cancellation (no hold_token in its event) still uses the original token.
    detail = {"slot_id": SLOT_ID, "doctor_id": DOCTOR, "slot_time": SLOT_TIME,
              "appointment_id": 1, "freed_seats": 1}
    captured = {}
    original = ho.issue_offer
    ho.issue_offer = lambda *a, **k: captured.update(k) or None
    try:
        ho.issue_for_freed_seat(detail, repo=object(), store=object())
    finally:
        ho.issue_offer = original
    assert captured["hold_token"] == "freed:1"


def test_reschedule_without_a_waitlist_leaves_the_seat_free(world):
    wl.set_backends(world["store"], repos.MemoryWaitlistRepo())
    run_saga(world)
    detail = next(d for n, d in world["events"] if n == "SlotSeatFreed")
    assert ho.issue_for_freed_seat(detail, now_epoch=NOW_EPOCH) is None
    assert counts(world) == (0, 1)
    assert world["store"].get(ORIGINAL_KEY)["heldCount"] == 0


# ---------------------------------------------------------------------------
# Notifications and wiring
# ---------------------------------------------------------------------------

def test_waitlist_cancellation_is_emailed_to_the_patient_only():
    detail = {"patient_id": 2, "slot_id": SLOT_ID, "waitlist_sort_key": "k#1", "reason": "BLACKOUT",
              "slot_time": SLOT_TIME, "start_at_ist": SLOT_TIME}
    assert notification.roles_for("WaitlistCancelledByDoctor", detail) == ["patient"]
    assert notification.reference_for("WaitlistCancelledByDoctor", detail) == "waitlist-cancel-2-k#1"
    subject, body = email_templates.build_email("patient", "WaitlistCancelledByDoctor", detail,
                                                {"first_name": "B"})
    assert "Waitlisted Slot Cancelled by the Doctor" in subject
    assert "blocked this time (blackout)" in body and "removed from its waitlist" in body
    offered_body = email_templates.build_email("patient", "WaitlistCancelledByDoctor",
                                               {**detail, "previous_status": "OFFERED"}, {})[1]
    assert "seat that was being held for you has been withdrawn" in offered_body


def test_booked_patient_email_mentions_blackout_only_when_there_is_one():
    detail = {"appointment_id": 100, "cancellation_type": "DOCTOR", "status": "CANCELLED_BY_DOCTOR"}
    plain = email_templates.build_email("patient", "AppointmentCancelled", detail, {})[1]
    blackout = email_templates.build_email("patient", "AppointmentCancelled",
                                           {**detail, "reason": "BLACKOUT"}, {})[1]
    assert "blackout" not in plain.lower()
    assert "blocked this time (blackout)" in blackout
    assert plain.replace("\n", "") in blackout.replace(
        "The doctor has also blocked this time (blackout), so this slot will not be available to book again.\n\n",
        "").replace("\n", "")


def test_notification_rule_and_permissions_are_wired():
    messaging = (ROOT / "cloudformation/messaging-stack.yaml").read_text()
    rule = messaging.split("NotificationRule:")[1].split("WaitlistRule:")[0]
    assert "- WaitlistCancelledByDoctor" in rule
    import re
    iam = (ROOT / "cloudformation/iam-stack.yaml").read_text()
    for role, policy in (("AppointmentLambdaRole", "AppointmentWaitlistCleanup"),
                         ("DoctorLambdaRole", "DoctorBlackoutWaitlistCleanup")):
        block = re.search(rf"(?ms)^  {role}:\n(.*?)(?=^  \w+:\n)", iam).group(1)
        assert f"PolicyName: {policy}" in block
        assert "medislot-${Environment}-waitlist/index/slot-queue-index" in block
        assert "medislot-${Environment}-hold-offers/index/slot-status-index" in block
    app = (ROOT / "cloudformation/application-stack.yaml").read_text()
    for function in ("AppointmentLambda", "DoctorLambda"):
        block = app[app.index(f"  {function}:\n"):]
        block = block[:block.index("Tags:")]
        assert "WAITLIST_TABLE_NAME: !Ref WaitlistTableName" in block
        assert "HOLD_OFFERS_TABLE_NAME: !Ref HoldOffersTableName" in block


