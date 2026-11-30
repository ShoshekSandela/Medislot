"""Notification dispatch, exactly-once behaviour, reminders, email formatting and the no-show sweeper."""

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


def test_missing_email_configuration_is_skipped_not_retried(sent, monkeypatch):
    """A missing SSM parameter must not loop the SQS record until it hits the DLQ."""
    log = repos.MemoryDispatchLog()
    monkeypatch.setattr(notify, "EMAIL_NOTIFICATIONS_ENABLED", True)
    attempts = []

    def not_configured(role, event_type, detail):
        attempts.append(role)
        raise notify.EmailConfigurationError("SES sender parameter is missing")

    detail = {"appointment_id": 11, "patient_id": 7, "doctor_id": 42}
    # Does not raise -> lambda_handler reports no batchItemFailures for the record.
    notify.dispatch("AppointmentBooked", detail, dispatch_log=log,
                    publish=lambda t, m, e: sent.append((t, e, m)),
                    send_email=not_configured, now_epoch=100)
    assert attempts == ["patient", "doctor"], "both recipients are processed"
    assert len(sent) == 2, "SNS is still delivered to both recipients"
    assert not any(key.endswith("#EMAIL") for key in log.rows)


def test_lambda_handler_acknowledges_record_when_email_not_configured(sent, monkeypatch):
    monkeypatch.setattr(notify, "EMAIL_NOTIFICATIONS_ENABLED", True)
    monkeypatch.setattr(notify, "_log", repos.MemoryDispatchLog())

    def not_configured(*args):
        raise notify.EmailConfigurationError("missing")

    monkeypatch.setattr(notify, "_send_email", not_configured)
    body = json.dumps({"detail-type": "AppointmentBooked",
                       "detail": {"appointment_id": 12, "patient_id": 7, "doctor_id": 42}})
    result = notify.lambda_handler({"Records": [{"messageId": "m1", "body": body}]}, None)
    assert result == {"batchItemFailures": []}


def test_missing_parameter_is_cached_briefly(monkeypatch):
    from botocore.exceptions import ClientError
    calls = []

    class MissingParameterSSM:
        def get_parameter(self, **kwargs):
            calls.append(kwargs["Name"])
            raise ClientError({"Error": {"Code": "ParameterNotFound", "Message": "x"}}, "GetParameter")

    monkeypatch.setattr(notify, "_ssm", MissingParameterSSM())
    monkeypatch.setattr(notify, "_email_from", None)
    monkeypatch.setattr(notify, "_config_error", None)
    for _ in range(3):
        with pytest.raises(notify.EmailConfigurationError):
            notify._sender_address()
    assert len(calls) == 1
    monkeypatch.setattr(notify, "_config_error", None)


def test_transient_email_errors_are_still_retried(sent, monkeypatch):
    log = repos.MemoryDispatchLog()
    monkeypatch.setattr(notify, "EMAIL_NOTIFICATIONS_ENABLED", True)

    def smtp_timeout(*args):
        raise TimeoutError("SMTP endpoint timed out")

    with pytest.raises(TimeoutError):
        notify.dispatch("AppointmentBooked", {"appointment_id": 13, "patient_id": 7, "doctor_id": 42},
                        dispatch_log=log, publish=lambda t, m, e: sent.append((t, e, m)),
                        send_email=smtp_timeout, now_epoch=100)


SUMMARY = {
    "appointment_id": 10, "start_at_ist": datetime(2026, 12, 21, 11, 0),
    "end_at_ist": datetime(2026, 12, 21, 12, 0), "consultation_fee": "1000.00",
    "patient_first_name": "Shoshek", "patient_last_name": "Pat",
    "doctor_first_name": "Shoshek", "doctor_last_name": "Doc",
    "hospital_name": "CARE Hospitals", "branch_name": "Banjara Hills Branch", "city": "Hyderabad",
    "consultation_type": "60 Minutes", "duration_minutes": 60, "specialisations": "Ophthalmology",
}


def test_patient_booking_email_is_formal_and_complete():
    from lambdas.notification import email_templates
    subject, text, html = email_templates.build_email(
        "patient", "AppointmentBooked", {"appointment_id": 10},
        {"first_name": "Shoshek", "last_name": "Pat"}, SUMMARY)
    assert subject == "MediSlot: Appointment Confirmed – 21 Dec 2026"
    assert text.startswith("Dear Shoshek Pat,")
    for expected in ["Dr. Shoshek Doc (Ophthalmology)", "CARE Hospitals – Banjara Hills Branch, Hyderabad",
                     "Monday, 21 December 2026", "11:00 AM to 12:00 PM (IST)", "INR 1,000.00",
                     "Booking reference", "Regards,", "Please do not reply"]:
        assert expected in text
        assert expected.replace("&", "&amp;") in html or expected in html
    assert "<table" in html and "Status / reminder" not in text


def test_doctor_and_event_specific_wording():
    from lambdas.notification import email_templates
    _, text, _ = email_templates.build_email(
        "doctor", "AppointmentCancelled", {"appointment_id": 10, "cancellation_type": "PATIENT"},
        {"first_name": "Shoshek", "last_name": "Doc"}, SUMMARY)
    assert text.startswith("Dear Dr. Shoshek Doc,")
    assert "cancelled by the patient" in text
    assert "Patient" in text and "Consultation fee" not in text

    _, text, _ = email_templates.build_email(
        "patient", "AppointmentCancelled",
        {"appointment_id": 10, "cancellation_type": "PATIENT", "refund_amount": "500.00", "refund_percentage": "50"},
        {"first_name": "Shoshek"}, SUMMARY)
    assert "INR 500.00 (50% of the fee)" in text

    # Rescheduled emails show the NEW time carried in the event payload.
    _, text, _ = email_templates.build_email(
        "patient", "AppointmentRescheduled",
        {"appointment_id": 10, "start_at_ist": "2026-12-14T13:00:00", "end_at_ist": "2026-12-14T14:00:00"},
        {"first_name": "Shoshek"}, SUMMARY)
    assert "Monday, 14 December 2026" in text and "1:00 PM to 2:00 PM (IST)" in text

    _, text, _ = email_templates.build_email(
        "patient", "ReminderDue", {"appointment_id": 10, "interval": "2H"}, {"first_name": "A"}, SUMMARY)
    assert "in about 2 hours" in text


def test_html_email_escapes_user_supplied_values():
    from lambdas.notification import email_templates
    _, _, html = email_templates.build_email(
        "patient", "AppointmentBooked", {"appointment_id": 1},
        {"first_name": "<script>alert(1)</script>"}, SUMMARY)
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_every_notification_event_is_routed_to_the_notification_queue():
    """Completed / NoShow / WaitlistJoined were previously never delivered."""
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "cloudformation/messaging-stack.yaml").read_text()
    rule = text[text.index("  NotificationRule:"):text.index("  WaitlistRule:")]
    block = rule[rule.index("detail-type:"):rule.index("State:")]
    routed = {line.strip()[2:] for line in block.splitlines() if line.strip().startswith("- ")}
    required = {"AppointmentBooked", "AppointmentCancelled", "AppointmentRescheduled",
                "AppointmentCompleted", "AppointmentNoShow", "WaitlistJoined",
                "WaitlistOfferIssued", "WaitlistOfferExpired"}
    assert required <= routed
    for event in required | {"ReminderDue"}:
        assert notify.roles_for(event, {"appointment_id": 1}), f"{event} has no recipients"


def test_reminder_and_notification_lambdas_send_email_through_sns():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "cloudformation/application-stack.yaml").read_text()
    for name, nxt in [("  NotificationLambda:", "  ReminderLambda:"), ("  ReminderLambda:", "  NoShowLambda:")]:
        block = text[text.index(name):text.index(nxt)]
        assert "PATIENT_TOPIC_ARN" in block and "DOCTOR_TOPIC_ARN" in block
        assert "EMAIL_NOTIFICATIONS_ENABLED: 'false'" in block  # SES path off; SNS delivers email
    auth = text[text.index("Handler: lambdas.authentication.authentication.lambda_handler"):]
    auth = auth[:auth.index("Tags:")]
    assert "PATIENT_TOPIC_ARN" in auth, "registration must be able to subscribe new users"


def test_waitlist_joined_email_goes_to_patient_only():
    from lambdas.notification import email_templates
    assert notify.roles_for("WaitlistJoined", {}) == ["patient"]
    detail = {"patient_id": 7, "slot_id": "2#4#3#2026-12-21T11:00:00+05:30", "joined_at": "2026-11-30T10:00:00"}
    assert notify.reference_for("WaitlistJoined", detail).startswith("waitlist-7-")
    subject, text, _ = email_templates.build_email("patient", "WaitlistJoined", detail, {"first_name": "A"}, {})
    assert "Added to the Waitlist" in subject and "Monday, 21 December 2026" in text


def test_sender_and_smtp_from_cloudformation_configuration(monkeypatch):
    class FakeSecrets:
        def get_secret_value(self, SecretId):
            assert SecretId == "arn:secret"
            return {"SecretString": json.dumps({"username": "AKIAEXAMPLE", "password": "p/w+1"})}

    monkeypatch.setattr(notify, "EMAIL_FROM_ADDRESS", "no-reply@medislot.example")
    monkeypatch.setattr(notify, "SMTP_CREDENTIALS_SECRET_ARN", "arn:secret")
    monkeypatch.setattr(notify, "_secrets", FakeSecrets())
    monkeypatch.setattr(notify, "_email_from", None)
    monkeypatch.setattr(notify, "_smtp_credentials", None)
    monkeypatch.setattr(notify, "_config_error", None)

    class NoSSM:
        def get_parameter(self, **kwargs):
            raise AssertionError("SSM must not be used when CloudFormation config is present")
    monkeypatch.setattr(notify, "_ssm", NoSSM())
    assert notify._sender_address() == "no-reply@medislot.example"
    assert notify._smtp_authentication() == ("AKIAEXAMPLE", "p/w+1")


def test_reminder_window_uses_ist_not_database_clock(monkeypatch):
    executed = []

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=()): executed.append((sql, params))
        def fetchall(self): return []

    class Conn:
        def cursor(self): return Cursor()
        def close(self): pass

    monkeypatch.setattr(appt, "connect_db", lambda: Conn())
    assert reminder.lambda_handler({}, None) == {"reminders_sent": 0}
    sql, params = executed[0]
    assert "NOW()" not in sql and params[1] - params[0] == timedelta(hours=24)


# ---------------------------------------------------------------------------
# SNS per-person email delivery
# ---------------------------------------------------------------------------

class FakeSns:
    def __init__(self, existing=()):
        self.subscriptions = [{"Protocol": "email", "Endpoint": e, "SubscriptionArn": "arn:sub"} for e in existing]
        self.subscribe_calls = []
        self.published = []

    def get_paginator(self, name):
        assert name == "list_subscriptions_by_topic"
        sns = self

        class Pager:
            def paginate(self, TopicArn):
                return [{"Subscriptions": list(sns.subscriptions)}]
        return Pager()

    def subscribe(self, **kwargs):
        self.subscribe_calls.append(kwargs)
        self.subscriptions.append({"Protocol": "email", "Endpoint": kwargs["Endpoint"],
                                   "SubscriptionArn": "PendingConfirmation"})
        return {"SubscriptionArn": "pending confirmation"}

    def publish(self, **kwargs):
        self.published.append(kwargs)
        return {"MessageId": "m-1"}


@pytest.fixture
def fresh_sns_cache(monkeypatch):
    from lambdas.common import sns_email
    monkeypatch.setattr(sns_email, "_known", set())
    return sns_email


def test_subscription_is_filtered_to_one_recipient(fresh_sns_cache):
    sns = FakeSns()
    assert fresh_sns_cache.ensure_subscription(sns, "arn:topic:patients", " Priya@Example.com ",
                                               dispatch_log=repos.MemoryDispatchLog(), now_epoch=1)
    call = sns.subscribe_calls[0]
    assert call["Protocol"] == "email" and call["Endpoint"] == "priya@example.com"
    assert json.loads(call["Attributes"]["FilterPolicy"]) == {"recipient": ["priya@example.com"]}
    assert call["Attributes"]["FilterPolicyScope"] == "MessageAttributes"


def test_existing_subscription_is_not_duplicated(fresh_sns_cache):
    sns = FakeSns(existing=["priya@example.com"])
    assert not fresh_sns_cache.ensure_subscription(sns, "arn:topic", "priya@example.com",
                                                   dispatch_log=repos.MemoryDispatchLog(), now_epoch=1)
    assert sns.subscribe_calls == []


def test_sns_subject_is_ascii_and_short(fresh_sns_cache):
    subject = fresh_sns_cache.sns_subject("MediSlot: Appointment Confirmed – 21 Dec 2026\n" + "x" * 200)
    assert subject.isascii() and "\n" not in subject and len(subject) < 100
    assert subject.startswith("MediSlot: Appointment Confirmed - 21 Dec 2026")


def test_sns_publish_sends_readable_email_to_one_person(monkeypatch, fresh_sns_cache):
    sns = FakeSns()
    monkeypatch.setattr(notify, "_sns", sns)
    monkeypatch.setattr(notify, "_log", repos.MemoryDispatchLog())
    monkeypatch.setattr(notify, "_email_context", lambda role, detail: (
        {"email": "Priya@Example.com", "first_name": "Priya", "last_name": "Test"}, SUMMARY))
    notify._sns_publish("arn:topic:patients",
                        {"event": "AppointmentBooked", "role": "patient", "detail": {"appointment_id": 10}},
                        "AppointmentBooked")
    sent = sns.published[0]
    assert sent["MessageAttributes"]["recipient"]["StringValue"] == "priya@example.com"
    assert sent["Subject"] == "MediSlot: Appointment Confirmed - 21 Dec 2026"
    assert sent["Message"].startswith("Dear Priya Test,") and "Booking reference" in sent["Message"]
    assert len(sns.subscribe_calls) == 1, "first notification subscribes an existing user"


def test_registration_requests_sns_subscription(monkeypatch):
    monkeypatch.setenv("DB_SECRET_ARN", "arn:test-db-secret")
    monkeypatch.setenv("DB_HOST", "localhost")
    from lambdas.authentication import authentication as auth
    sns = FakeSns()
    monkeypatch.setattr(auth, "_sns", sns)
    monkeypatch.setenv("PATIENT_TOPIC_ARN", "arn:topic:patients")
    auth._subscribe_to_notifications("patient", "new@example.com")
    assert sns.subscribe_calls[0]["TopicArn"] == "arn:topic:patients"

    class Broken:
        def subscribe(self, **kwargs):
            raise RuntimeError("SNS down")
    monkeypatch.setattr(auth, "_sns", Broken())
    auth._subscribe_to_notifications("patient", "other@example.com")  # must not raise


def test_second_reschedule_is_not_deduplicated(sent):
    log = repos.MemoryDispatchLog()
    first = {"appointment_id": 11, "patient_id": 7, "doctor_id": 42, "reschedule_count": 1}
    second = {**first, "reschedule_count": 2}
    publish = lambda t, m, e: sent.append((t, e, m))
    assert notify.dispatch("AppointmentRescheduled", first, dispatch_log=log, publish=publish, now_epoch=1) == 2
    assert notify.dispatch("AppointmentRescheduled", second, dispatch_log=log, publish=publish, now_epoch=2) == 2
    assert sorted(t for t, _, _ in sent) == ["arn:doctor", "arn:doctor", "arn:patient", "arn:patient"]


def test_login_ensures_subscription_for_existing_users(monkeypatch, fresh_sns_cache):
    monkeypatch.setenv("DB_SECRET_ARN", "arn:test-db-secret")
    monkeypatch.setenv("DB_HOST", "localhost")
    from lambdas.authentication import authentication as auth
    sns = FakeSns()
    monkeypatch.setattr(auth, "_sns", sns)
    monkeypatch.setenv("DOCTOR_TOPIC_ARN", "arn:topic:doctors")
    auth._subscribe_to_notifications("doctor", "doc@example.com", ensure=True)
    auth._subscribe_to_notifications("doctor", "doc@example.com", ensure=True)
    assert len(sns.subscribe_calls) == 1, "already-subscribed doctors are not re-subscribed"
    assert sns.subscribe_calls[0]["TopicArn"] == "arn:topic:doctors"
