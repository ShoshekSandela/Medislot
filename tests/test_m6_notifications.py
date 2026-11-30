"""Notification dispatch, exactly-once behaviour, reminders and the no-show sweeper."""

import json
from datetime import datetime, timedelta

import pytest

from lambdas.appointment import appointment as appt
from lambdas.common import repos
from lambdas.notification import notification as notify
from lambdas.no_show import no_show
from lambdas.reminders import reminder

IST = appt.IST


@pytest.fixture
def sent(monkeypatch):
    messages = []
    monkeypatch.setattr(appt, "emit_metric", lambda *a, **k: None)
    monkeypatch.setattr(notify, "_sns_publish",
                        lambda topic, message, event: messages.append((topic, event, message)))
    monkeypatch.setattr(notify, "PATIENT_TOPIC_ARN", "arn:patient")
    monkeypatch.setattr(notify, "DOCTOR_TOPIC_ARN", "arn:doctor")
    return messages


def test_booking_notifies_patient_and_doctor_once_each(sent):
    log = repos.MemoryDispatchLog()
    detail = {"appointment_id": 125, "patient_id": 7, "doctor_id": 42}
    notify.dispatch("AppointmentBooked", detail, dispatch_log=log, publish=lambda t, m, e:
                    sent.append((t, e, m)), now_epoch=1000)
    notify.dispatch("AppointmentBooked", detail, dispatch_log=log, publish=lambda t, m, e:
                    sent.append((t, e, m)), now_epoch=1001)
    assert sorted(topic for topic, _, _ in sent) == ["arn:doctor", "arn:patient"]


def test_doctor_cancellation_notifies_both_parties(sent):
    log = repos.MemoryDispatchLog()
    notify.dispatch("AppointmentCancelled",
                    {"appointment_id": 9, "status": "CANCELLED_BY_DOCTOR"},
                    dispatch_log=log, publish=lambda t, m, e: sent.append((t, e, m)), now_epoch=1)
    assert sorted(topic for topic, _, _ in sent) == ["arn:doctor", "arn:patient"]


def test_patient_cancellation_notifies_both(sent):
    log = repos.MemoryDispatchLog()
    notify.dispatch("AppointmentCancelled",
                    {"appointment_id": 9, "status": "CANCELLED_BY_PATIENT"},
                    dispatch_log=log, publish=lambda t, m, e: sent.append((t, e, m)), now_epoch=1)
    assert sorted(topic for topic, _, _ in sent) == ["arn:doctor", "arn:patient"]


def test_duplicate_sqs_delivery_dispatches_once(sent, monkeypatch):
    log = repos.MemoryDispatchLog()
    monkeypatch.setattr(notify, "get_log", lambda: log)
    envelope = json.dumps({"detail-type": "AppointmentRescheduled",
                           "detail": {"appointment_id": 3, "patient_id": 7, "doctor_id": 42}})
    records = {"Records": [{"messageId": "m1", "body": envelope},
                           {"messageId": "m2", "body": envelope}]}
    result = notify.lambda_handler(records, None)
    assert result["batchItemFailures"] == []
    assert len(sent) == 2, "one patient send and one doctor send in total"


def test_failed_record_is_returned_for_retry(sent, monkeypatch):
    log = repos.MemoryDispatchLog()
    monkeypatch.setattr(notify, "get_log", lambda: log)

    def fail(*_a, **_k):
        raise RuntimeError("SNS unavailable")

    monkeypatch.setattr(notify, "_sns_publish", fail)
    records = {"Records": [{"messageId": "bad", "body": json.dumps(
        {"detail-type": "WaitlistOfferIssued", "detail": {"offer_id": "o1", "patient_id": "7"}})}]}
    result = notify.lambda_handler(records, None)
    assert result["batchItemFailures"] == [{"itemIdentifier": "bad"}]
    assert log.rows == {}, "failed PENDING claims must be released for immediate SQS retry"


def test_reminder_windows():
    start = datetime(2026, 12, 1, 9, 0)
    assert reminder.due_interval(start, start - timedelta(hours=30)) is None
    assert reminder.due_interval(start, start - timedelta(hours=20)) == "24H"
    assert reminder.due_interval(start, start - timedelta(hours=1)) == "2H"
    assert reminder.due_interval(start, start + timedelta(minutes=1)) is None


def test_reminder_dispatcher_run_twice_sends_once(sent):
    log = repos.MemoryDispatchLog()
    start = datetime(2026, 12, 1, 9, 0)
    now = start - timedelta(hours=1)
    rows = [{"appointment_id": 5, "patient_id": 7, "start_at_ist": start}]
    first = reminder.run(rows, now, dispatch_log=log, publish=lambda t, m, e: sent.append((t, e, m)),
                         now_epoch=10)
    second = reminder.run(rows, now, dispatch_log=log, publish=lambda t, m, e: sent.append((t, e, m)),
                          now_epoch=11)
    assert first == 2 and second == 0  # one reminder each for patient and doctor
    assert sorted(topic for topic, _, _ in sent) == ["arn:doctor", "arn:patient"]


class NoShowDB:
    """Applies the sweeper SELECT/conditional UPDATE to in-memory rows."""

    def __init__(self, rows, now):
        self.rows = rows
        self.now = now
        self.commits = 0

    def connect(self):
        db = self

        class Cursor:
            rowcount = 0
            result = []

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=()):
                if sql.lstrip().startswith("SELECT"):
                    grace = timedelta(minutes=params[0])
                    self.result = [
                        row for row in db.rows
                        if row["status"] == "CONFIRMED"
                        and row["end_at_ist"] + grace <= db.now
                    ]
                    self.rowcount = len(self.result)
                else:
                    appointment_id = int(params[0])
                    self.rowcount = 0
                    for row in db.rows:
                        if row["appointment_id"] == appointment_id and row["status"] == "CONFIRMED":
                            row["status"] = "NO_SHOW"
                            self.rowcount = 1

            def fetchall(self):
                return list(self.result)

        class Connection:
            def cursor(self):
                return Cursor()

            def commit(self):
                db.commits += 1

            def rollback(self):
                pass

            def close(self):
                pass
        return Connection()


def test_no_show_sweeper_marks_stale_appointments_and_is_idempotent(monkeypatch):
    monkeypatch.setattr(appt, "emit_metric", lambda *a, **k: None)
    events = []
    monkeypatch.setattr(appt, "publish_event", lambda name, detail: events.append((name, detail)) or True)
    now = datetime(2026, 12, 1, 12, 0)
    rows = [
        {"appointment_id": 1, "patient_id": 7, "doctor_id": 42, "status": "CONFIRMED",
         "start_at_ist": now - timedelta(hours=1), "end_at_ist": now - timedelta(minutes=45)},
        {"appointment_id": 2, "patient_id": 8, "doctor_id": 42, "status": "CONFIRMED",
         "start_at_ist": now - timedelta(minutes=20), "end_at_ist": now - timedelta(minutes=10)},
        {"appointment_id": 3, "patient_id": 9, "doctor_id": 42, "status": "COMPLETED",
         "start_at_ist": now - timedelta(hours=4), "end_at_ist": now - timedelta(hours=3)},
    ]
    db = NoShowDB(rows, now)
    monkeypatch.setattr(appt, "connect_db", db.connect)
    assert no_show.lambda_handler({}, None) == {"marked_no_show": 1}
    assert no_show.lambda_handler({}, None) == {"marked_no_show": 0}
    assert rows[0]["status"] == "NO_SHOW"
    assert rows[1]["status"] == "CONFIRMED"
    assert rows[2]["status"] == "COMPLETED"
    assert [name for name, _ in events] == ["AppointmentNoShow"]
    assert events[0][1]["appointment_id"] == 1


def test_outcome_events_notify_both_patient_and_doctor():
    assert notify.roles_for("AppointmentCompleted", {"appointment_id": 1}) == ["patient", "doctor"]
    assert notify.roles_for("AppointmentNoShow", {"appointment_id": 1}) == ["patient", "doctor"]


def test_reminders_notify_patient_and_doctor():
    assert notify.roles_for("ReminderDue", {"appointment_id": 1}) == ["patient", "doctor"]




def test_missing_sender_parameter_reports_exact_setup_command(monkeypatch):
    from botocore.exceptions import ClientError

    class MissingParameterSSM:
        def get_parameter(self, **kwargs):
            raise ClientError(
                {"Error": {"Code": "ParameterNotFound", "Message": "not found"}},
                "GetParameter",
            )

    monkeypatch.setattr(notify, "_ssm", MissingParameterSSM())
    monkeypatch.setattr(notify, "_email_from", None)
    monkeypatch.setenv("ENVIRONMENT", "dev")
    with pytest.raises(RuntimeError, match=r"/medislot/dev/notifications/from-email") as error:
        notify._sender_address()
    assert "scripts/setup-email-notifications.sh" in str(error.value)


def test_email_failure_retries_email_without_republishing_sns(sent, monkeypatch):
    """SES failure must retry the email channel only, never duplicate SNS."""
    log = repos.MemoryDispatchLog()
    monkeypatch.setattr(notify, "EMAIL_NOTIFICATIONS_ENABLED", True)
    email_attempts = []

    def fail_first_email(role, event_type, detail):
        email_attempts.append((role, event_type, detail["appointment_id"]))
        if len(email_attempts) == 1:
            raise RuntimeError("SSM ParameterNotFound")

    detail = {"appointment_id": 901, "patient_id": 7, "doctor_id": 42}
    publish = lambda topic, message, event: sent.append((topic, event, message))

    with pytest.raises(RuntimeError, match="ParameterNotFound"):
        notify.dispatch(
            "AppointmentBooked", detail, dispatch_log=log,
            publish=publish, send_email=fail_first_email, now_epoch=100,
        )

    # Patient SNS was delivered before its email failed; its SNS claim remains SENT.
    assert len(sent) == 1
    assert all(row["status"] == "SENT" for key, row in log.rows.items() if not key.endswith("#EMAIL"))
    assert not any(key.endswith("#EMAIL") for key in log.rows)

    # On SQS retry, patient SNS is skipped; remaining delivery continues.
    notify.dispatch(
        "AppointmentBooked", detail, dispatch_log=log,
        publish=publish, send_email=lambda *args: email_attempts.append(args), now_epoch=101,
    )
    assert len(sent) == 2, "patient SNS must not be published a second time"
    assert len([key for key in log.rows if key.endswith("#EMAIL")]) == 2
