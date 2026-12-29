from lambdas.email_delivery import email_delivery


class FakeSes:
    def __init__(self):
        self.calls = []

    def send_email(self, **kwargs):
        self.calls.append(kwargs)
        return {"MessageId": "ses-message-123"}


class FakeSsm:
    def get_parameter(self, **kwargs):
        assert kwargs["Name"] == "/medislot/dev/notifications/from-email"
        return {"Parameter": {"Value": "verified@medislot.example"}}


def test_email_delivery_sends_to_resolved_recipient(monkeypatch):
    ses = FakeSes()
    monkeypatch.setattr(email_delivery, "_ses", ses)
    monkeypatch.setattr(email_delivery, "_ssm", FakeSsm())

    result = email_delivery.lambda_handler({
        "recipient": {"email": "patient@example.com", "name": "Priya Test"},
        "event_type": "AppointmentBooked",
        "role": "patient",
        "detail": {"appointment_id": 15, "start_at_ist": "2026-12-01T10:00:00"},
    }, None)

    assert result == {"statusCode": 200, "message_id": "ses-message-123"}
    assert ses.calls[0]["Source"] == "verified@medislot.example"
    assert ses.calls[0]["Destination"]["ToAddresses"] == ["patient@example.com"]
    assert "Appointment confirmed" in ses.calls[0]["Message"]["Subject"]["Data"]
    assert "Appointment ID: 15" in ses.calls[0]["Message"]["Body"]["Text"]["Data"]


def test_email_content_includes_reminder_window():
    subject, text_body, _ = email_delivery._content(
        "ReminderDue", "doctor", {"appointment_id": 5, "interval": "2H"}
    )
    assert "reminder" in subject.lower()
    assert "Reminder window: 2H" in text_body
