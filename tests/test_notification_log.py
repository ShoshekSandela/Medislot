"""Notification log laid out like the waitlist table: recipient + dispatchSortKey,
readable claimedAt/expiresAt, ttl for DynamoDB TTL, and a read-only check of the
previous dispatch log so switching tables never re-sends an email."""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from lambdas.appointment import appointment as appt
from lambdas.common import repos
from lambdas.notification import notification as notify

ROOT = Path(__file__).resolve().parents[1]
CLAIMED = 1797249395                       # 2026-12-14T17:26:35+05:30 (from the console screenshot)
EXPIRES = CLAIMED + notify.DISPATCH_TTL_SECONDS


def conditional_failure():
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "Op")


class FakeTable:
    """Just enough DynamoDB to evaluate the dispatch log's conditional writes."""

    def __init__(self, hash_key="recipient", range_key="dispatchSortKey", missing=False):
        self.items, self.hash_key, self.range_key, self.missing = {}, hash_key, range_key, missing

    def _k(self, key):
        return tuple(key[name] for name in (self.hash_key, self.range_key) if name)

    def put_item(self, Item, ConditionExpression):
        key = self._k(Item)
        if key in self.items:
            raise conditional_failure()
        self.items[key] = dict(Item)

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues, ConditionExpression=None, **_):
        item = self.items.get(self._k(Key))
        values = ExpressionAttributeValues
        if ConditionExpression:
            if item is None or item["status"] != values[":pending"] or not item["claimedAt"] <= values[":stale"]:
                raise conditional_failure()
            item["claimedAt"] = values[":now"]
        else:
            item["status"] = values[":sent"]

    def delete_item(self, Key, ConditionExpression, ExpressionAttributeValues, **_):
        key = self._k(Key)
        if self.items.get(key, {}).get("status") != ExpressionAttributeValues[":pending"]:
            raise conditional_failure()
        del self.items[key]

    def get_item(self, Key, ConsistentRead=True):
        if self.missing:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetItem")
        item = self.items.get(self._k(Key))
        return {"Item": item} if item else {}


def booked_entry():
    detail = {"appointment_id": 33, "patient_id": 7, "doctor_id": 2,
              "slot_id": "2#4#3#2026-12-21T11:00:00+05:30", "start_at_ist": "2026-12-21T11:00:00"}
    return notify.dispatch_entry("AppointmentBooked", detail, "patient", notify._dispatch_facts(detail))


# ---------------------------------------------------------------------------
# The row itself
# ---------------------------------------------------------------------------

def test_row_looks_like_the_waitlist_table_with_readable_times():
    table = FakeTable()
    log = repos.DynamoDispatchLog(table)
    assert log.claim(booked_entry(), CLAIMED, EXPIRES) is True
    log.mark_sent(booked_entry())
    (row,) = table.items.values()
    assert row == {
        "recipient": "patient-7",
        "dispatchSortKey": "2026-12-21T11:00:00+05:30#APPOINTMENT_BOOKED#appt-33#EVENT",
        "eventType": "APPOINTMENT_BOOKED", "appointmentId": "33", "patientId": "7", "doctorId": "2",
        "slotId": "2#4#3#2026-12-21T11:00:00+05:30", "slotTime": "2026-12-21T11:00:00+05:30",
        "claimedAt": "2026-12-14T17:26:35+05:30", "expiresAt": "2026-12-21T17:26:35+05:30",
        "ttl": EXPIRES, "status": "SENT",
    }
    assert "legacyId" not in row, "the old-format id is only used for the cutover check"


def test_ttl_is_a_number_and_matches_the_readable_expiry():
    table = FakeTable()
    repos.DynamoDispatchLog(table).claim(booked_entry(), CLAIMED, EXPIRES)
    (row,) = table.items.values()
    assert isinstance(row["ttl"], int)
    assert repos.ist_iso(row["ttl"]) == row["expiresAt"]


def test_same_email_is_claimed_once_and_a_failed_send_can_be_retried():
    log = repos.DynamoDispatchLog(FakeTable())
    entry = booked_entry()
    assert log.claim(entry, CLAIMED, EXPIRES) is True
    assert log.claim(entry, CLAIMED + 1, EXPIRES) is False      # in progress elsewhere
    log.release_claim(entry)                                     # the send failed
    assert log.claim(entry, CLAIMED + 2, EXPIRES) is True        # the retry may send
    log.mark_sent(entry)
    assert log.claim(entry, CLAIMED + 10_000, EXPIRES) is False  # never twice once SENT


def test_stale_pending_claim_is_taken_over_using_readable_times():
    table = FakeTable()
    log = repos.DynamoDispatchLog(table)
    entry = booked_entry()
    log.claim(entry, CLAIMED, EXPIRES)
    assert log.claim(entry, CLAIMED + 299, EXPIRES) is False
    assert log.claim(entry, CLAIMED + 300, EXPIRES) is True
    (row,) = table.items.values()
    assert row["claimedAt"] == repos.ist_iso(CLAIMED + 300)


def test_ist_strings_sort_in_time_order():
    stamps = [repos.ist_iso(CLAIMED + delta) for delta in (-86400 * 40, -1, 0, 1, 3600, 86400 * 400)]
    assert stamps == sorted(stamps)


# ---------------------------------------------------------------------------
# Cutover from the old dispatch log
# ---------------------------------------------------------------------------

def legacy_with(status, claimed_at):
    legacy = FakeTable(hash_key="dispatchId", range_key=None)
    legacy.items[("appt-33#APPOINTMENTBOOKED#EVENT#patient",)] = {
        "dispatchId": "appt-33#APPOINTMENTBOOKED#EVENT#patient", "status": status, "claimedAt": claimed_at}
    return legacy


def test_email_already_sent_under_the_old_key_is_not_sent_again():
    log = repos.DynamoDispatchLog(FakeTable(), legacy_table=legacy_with("SENT", CLAIMED - 3600))
    assert log.claim(booked_entry(), CLAIMED, EXPIRES) is False


def test_old_claim_in_progress_blocks_but_a_stale_one_does_not():
    assert repos.DynamoDispatchLog(FakeTable(), legacy_table=legacy_with("PENDING", CLAIMED - 10)) \
        .claim(booked_entry(), CLAIMED, EXPIRES) is False
    assert repos.DynamoDispatchLog(FakeTable(), legacy_table=legacy_with("PENDING", CLAIMED - 301)) \
        .claim(booked_entry(), CLAIMED, EXPIRES) is True


def test_new_emails_and_a_removed_old_table_are_not_affected():
    assert repos.DynamoDispatchLog(FakeTable(), legacy_table=FakeTable("dispatchId", None)) \
        .claim(booked_entry(), CLAIMED, EXPIRES) is True
    assert repos.DynamoDispatchLog(FakeTable(), legacy_table=FakeTable("dispatchId", None, missing=True)) \
        .claim(booked_entry(), CLAIMED, EXPIRES) is True


def test_legacy_id_is_exactly_the_previous_format():
    detail = {"appointment_id": 36, "patient_id": 7, "doctor_id": 2, "reschedule_count": 1,
              "start_at_ist": "2026-12-22T09:00:00"}
    for role in ("patient", "doctor"):
        entry = notify.dispatch_entry("AppointmentRescheduled", detail, role, notify._dispatch_facts(detail))
        assert entry["legacyId"] == f"appt-36#APPOINTMENTRESCHEDULED#R1#{role}"


# ---------------------------------------------------------------------------
# Keys for every kind of email
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("event, detail, role, recipient, sort_key", [
    ("AppointmentBooked",
     {"appointment_id": 33, "patient_id": 7, "doctor_id": 2, "start_at_ist": "2026-12-21 11:00:00"},
     "doctor", "doctor-2", "2026-12-21T11:00:00+05:30#APPOINTMENT_BOOKED#appt-33#EVENT"),
    ("AppointmentRescheduled",
     {"appointment_id": 36, "patient_id": 7, "doctor_id": 2, "reschedule_count": 1,
      "start_at_ist": "2026-12-22T09:00:00"},
     "patient", "patient-7", "2026-12-22T09:00:00+05:30#APPOINTMENT_RESCHEDULED#appt-36#R1"),
    ("ReminderDue",
     {"appointment_id": 33, "patient_id": 7, "doctor_id": 2, "interval": "24h",
      "start_at_ist": "2026-12-21T11:00:00"},
     "patient", "patient-7", "2026-12-21T11:00:00+05:30#REMINDER_DUE#appt-33#24H"),
    ("AppointmentCancelled",
     {"appointment_id": 38, "patient_id": 7, "doctor_id": 2, "cancellation_type": "PATIENT",
      "slot_id": "2#4#3#2026-12-21T12:00:00+05:30", "slot_time": "2026-12-21T12:00:00+05:30"},
     "doctor", "doctor-2", "2026-12-21T12:00:00+05:30#APPOINTMENT_CANCELLED#appt-38#EVENT"),
    ("WaitlistOfferIssued",
     {"offer_id": "9f3a", "patient_id": "3", "slot_id": "2#4#3#2026-12-23T10:00:00+05:30", "expires_at": 1},
     "patient", "patient-3", "2026-12-23T10:00:00+05:30#WAITLIST_OFFER_ISSUED#offer-9f3a#EVENT"),
    ("WaitlistJoined",
     {"patient_id": 3, "doctor_id": 2, "slot_id": "2#4#3#2026-12-23T10:00:00+05:30",
      "slot_time": "2026-12-23T10:00:00+05:30", "joined_at": "2026-12-14T10:00:00"},
     "patient", "patient-3",
     "2026-12-23T10:00:00+05:30#WAITLIST_JOINED#joined-2026-12-14T10:00:00#EVENT"),
])
def test_keys_for_each_email_type(event, detail, role, recipient, sort_key):
    entry = notify.dispatch_entry(event, detail, role, notify._dispatch_facts(detail))
    assert (entry["recipient"], entry["dispatchSortKey"]) == (recipient, sort_key)


def test_waitlist_offer_takes_the_doctor_from_the_slot_id():
    detail = {"offer_id": "9f3a", "patient_id": "3", "slot_id": "2#4#3#2026-12-23T10:00:00+05:30"}
    entry = notify.dispatch_entry("WaitlistOfferIssued", detail, "patient", notify._dispatch_facts(detail))
    assert entry["doctorId"] == "2" and entry["slotTime"] == "2026-12-23T10:00:00+05:30"


def test_an_event_without_a_time_still_gets_one_fixed_key():
    """Events published before this change carry no time; retries must still match."""
    detail = {"appointment_id": 40, "patient_id": 7, "doctor_id": 2, "cancellation_type": "PATIENT"}
    keys = {notify.dispatch_entry("AppointmentCancelled", detail, "patient",
                                  notify._dispatch_facts(detail))["dispatchSortKey"] for _ in range(3)}
    assert keys == {"no-time#APPOINTMENT_CANCELLED#appt-40#EVENT"}


def test_dispatch_never_reads_the_database_to_build_a_key(monkeypatch):
    monkeypatch.setattr(appt, "connect_db", lambda: (_ for _ in ()).throw(AssertionError("no DB for keys")))
    log = repos.MemoryDispatchLog()
    sent = []
    notify.dispatch("AppointmentBooked", {"appointment_id": 33, "patient_id": 7, "doctor_id": 2,
                                          "start_at_ist": "2026-12-21T11:00:00"},
                    dispatch_log=log, publish=lambda *a: sent.append(a), now_epoch=CLAIMED)
    assert len(sent) == 2
    assert set(log.rows) == {
        ("patient-7", "2026-12-21T11:00:00+05:30#APPOINTMENT_BOOKED#appt-33#EVENT"),
        ("doctor-2", "2026-12-21T11:00:00+05:30#APPOINTMENT_BOOKED#appt-33#EVENT"),
    }


def test_alarm_emails_are_keyed_by_doctor_and_alarm_time_in_ist():
    log = repos.MemoryDispatchLog()
    alarm = {"AlarmName": "medislot-dev-dlq-notifications", "NewStateValue": "ALARM",
             "StateChangeTime": "2026-12-14T11:56:35.123+0000",
             "AlarmArn": "arn:aws:cloudwatch:ap-southeast-2:1:alarm:medislot-dev-dlq-notifications"}
    sent = []
    doctors = [{"doctor_id": 2, "email": "doc@example.com"}]
    assert notify.dispatch_alarm(alarm, doctors=doctors, dispatch_log=log,
                                 publish=lambda *a: sent.append(a), now_epoch=CLAIMED) == 1
    assert notify.dispatch_alarm(alarm, doctors=doctors, dispatch_log=log,
                                 publish=lambda *a: sent.append(a), now_epoch=CLAIMED + 5) == 0
    ((recipient, sort_key),) = log.rows
    assert recipient == "doctor-2"
    assert sort_key == "2026-12-14T17:26:35+05:30#CLOUDWATCH_ALARM#medislot-dev-dlq-notifications#ALARM"
    entry = log.rows[(recipient, sort_key)]["entry"]
    assert entry["legacyId"].startswith("CLOUDWATCH#arn:aws:cloudwatch") and entry["alarmState"] == "ALARM"


# ---------------------------------------------------------------------------
# The patient-cancel event now carries who and when; the API response is unchanged
# ---------------------------------------------------------------------------

def test_patient_cancel_event_carries_recipients_and_time(monkeypatch):
    start = datetime.now(appt.IST).replace(tzinfo=None, microsecond=0) + timedelta(days=5)
    row = {"appointment_id": 38, "patient_id": 7, "doctor_id": 2, "status": "CONFIRMED",
           "slot_id": "2#4#3#" + start.replace(tzinfo=appt.IST).isoformat(timespec="seconds"),
           "start_at_ist": start, "consultation_fee": "1000.00"}

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def execute(self, sql, params=()):
            self.result = dict(row) if "SELECT * FROM appointments" in sql else None
        def fetchone(self): return self.result

    class Connection:
        def cursor(self): return Cursor()
        def commit(self): pass
        def rollback(self): pass
        def close(self): pass

    events = []
    monkeypatch.setattr(appt, "connect_db", lambda: Connection())
    monkeypatch.setattr(appt, "get_refund_tiers", lambda: [])
    monkeypatch.setattr(appt, "calculate_refund_tier",
                        lambda *a: {"name": "MORE_THAN_48_HOURS", "refund_percentage": Decimal("100")})
    monkeypatch.setattr(appt, "release_cancelled_seat_once", lambda *a, **k: True)
    monkeypatch.setattr(appt, "emit_metric", lambda *a, **k: None)
    monkeypatch.setattr(appt, "publish_event", lambda name, detail: events.append((name, detail)) or True)

    result = appt.cancel_appointment(38, 7, "patient")

    assert set(result) == {"appointment_id", "status", "cancellation_type", "refund_tier", "original_fee",
                           "refund_percentage", "deduction_percentage", "refund_amount", "already_cancelled"}
    cancelled = next(d for n, d in events if n == "AppointmentCancelled")
    assert (cancelled["patient_id"], cancelled["doctor_id"]) == (7, 2)
    assert cancelled["slot_id"] == row["slot_id"]
    assert cancelled["slot_time"] == start.replace(tzinfo=appt.IST).isoformat(timespec="seconds")
    assert "start_at_ist" not in cancelled, "the email still takes its times from the appointment record"
    entry = notify.dispatch_entry("AppointmentCancelled", cancelled, "patient", notify._dispatch_facts(cancelled))
    assert entry["dispatchSortKey"].startswith(cancelled["slot_time"] + "#APPOINTMENT_CANCELLED#appt-38")


# ---------------------------------------------------------------------------
# Infrastructure wiring
# ---------------------------------------------------------------------------

def test_old_dispatch_log_is_removed_and_notification_log_is_live():
    import re
    data = (ROOT / "cloudformation/data-stack.yaml").read_text()
    assert "medislot-${Environment}-dispatch-log" not in data, "the original single-key table is removed"
    table = data[data.index("  NotificationLogTable:"):]
    table = table[:table.index("\n  # ====")]
    assert "TableName: !Sub medislot-${Environment}-notification-log" in table
    assert re.search(r"AttributeName: recipient\s+KeyType: HASH", table)
    assert re.search(r"AttributeName: dispatchSortKey\s+KeyType: RANGE", table)
    assert re.search(r"TimeToLiveSpecification:\s+AttributeName: ttl\s+Enabled: true", table)

    app = (ROOT / "cloudformation/application-stack.yaml").read_text()
    assert app.count("DISPATCH_LOG_TABLE_NAME: !Ref NotificationLogTableName") == 2      # notification + reminder
    assert "LEGACY_DISPATCH_LOG_TABLE_NAME" not in app and "DispatchLogTableName" not in app

    iam = (ROOT / "cloudformation/iam-stack.yaml").read_text()
    assert "table/medislot-${Environment}-dispatch-log" not in iam
    assert iam.count("table/medislot-${Environment}-notification-log") == 2

    workflow = (ROOT / ".github/workflows/deploy.yaml").read_text()
    assert "NotificationLogTableName=medislot-dev-notification-log" in workflow
    assert "DispatchLogTableName=" not in workflow, "a parameter the template lacks fails the deploy"


def test_legacy_check_also_works_for_a_table_in_the_new_layout():
    entry = booked_entry()
    legacy = FakeTable()
    legacy.items[("patient-7", entry["dispatchSortKey"])] = {"status": "SENT", "claimedAt": repos.ist_iso(CLAIMED)}
    log = repos.DynamoDispatchLog(FakeTable(), legacy_table=legacy, legacy_key="recipient")
    assert log.claim(entry, CLAIMED + 60, EXPIRES) is False
    fresh = {"status": "PENDING", "claimedAt": repos.ist_iso(CLAIMED + 50)}
    legacy.items[("patient-7", entry["dispatchSortKey"])] = fresh
    assert repos.DynamoDispatchLog(FakeTable(), legacy_table=legacy, legacy_key="recipient") \
        .claim(entry, CLAIMED + 60, EXPIRES) is False                    # in progress elsewhere
    assert repos.DynamoDispatchLog(FakeTable(), legacy_table=legacy, legacy_key="recipient") \
        .claim(entry, CLAIMED + 400, EXPIRES) is True                    # stale: may be taken over


@pytest.mark.parametrize("code", ["ResourceNotFoundException", "AccessDeniedException"])
def test_a_deleted_or_unreadable_legacy_table_never_blocks_email(code):
    class Gone(FakeTable):
        def get_item(self, Key, ConsistentRead=True):
            raise ClientError({"Error": {"Code": code}}, "GetItem")

    for key in ("dispatchId", "recipient"):
        log = repos.DynamoDispatchLog(FakeTable(), legacy_table=Gone(), legacy_key=key)
        assert log.claim(booked_entry(), CLAIMED, EXPIRES) is True


def test_other_legacy_errors_still_stop_the_send_for_a_retry():
    class Throttled(FakeTable):
        def get_item(self, Key, ConsistentRead=True):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "GetItem")

    with pytest.raises(ClientError):
        repos.DynamoDispatchLog(FakeTable(), legacy_table=Throttled()).claim(booked_entry(), CLAIMED, EXPIRES)
