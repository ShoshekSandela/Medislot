from app.formatters import time_input, time_display, money, full_day_range
from app.blueprints.doctor import password_errors


def test_formatters():
    assert time_input("9:00:00") == "09:00"
    assert time_display("9:00:00") == "9:00 AM"
    assert money("1250") == "₹1,250.00"
    assert full_day_range("2026-11-05", "2026-11-06") == (
        "2026-11-05 00:00:00", "2026-11-06 23:59:59"
    )


def test_password():
    assert not password_errors("StrongPassword123!")


def test_landing_and_patient(client):
    assert client.get("/").status_code == 200
    response = client.get("/patient/login")
    assert response.status_code == 200
    assert b"Patient sign in" in response.data
    assert client.get("/patient/register").status_code == 200


def test_patient_login_dashboard_and_search(client):
    response = client.post("/patient/login", data={
        "email": "patient@example.com", "password": "StrongPassword123!"
    })
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/patient/dashboard")
    assert client.get("/patient/dashboard").status_code == 200
    assert client.get("/patient/doctors?name=Test&city=Hyderabad").status_code == 200


def test_patient_cannot_access_doctor_workspace(client):
    with client.session_transaction() as sess:
        sess["role"] = "patient"
        sess["accessToken"] = "patient-token"
    response = client.get("/doctor/dashboard")
    assert response.status_code == 302


def test_login_and_protected_pages(client):
    response = client.post(
        "/doctor/login",
        data={"email": "doctor@example.com", "password": "StrongPassword123!"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    for path in [
        "/doctor/dashboard", "/doctor/profile", "/doctor/consultation-types",
        "/doctor/availability", "/doctor/blackouts", "/doctor/schedule",
        "/doctor/appointments",
    ]:
        assert client.get(path).status_code == 200


def test_anonymous_guard_redirects_to_landing(client):
    response = client.get("/doctor/profile")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")


def test_patient_session_cannot_access_doctor(client):
    with client.session_transaction() as sess:
        sess["role"] = "patient"
        sess["accessToken"] = "patient-token"
    response = client.get("/doctor/profile")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")


def test_schedule_week_and_dashboard_render(client):
    client.post(
        "/doctor/login",
        data={"email": "doctor@example.com", "password": "StrongPassword123!"},
    )
    assert client.get("/doctor/dashboard").status_code == 200
    assert client.get("/doctor/schedule?view=week").status_code == 200




def test_patient_doctor_detail_uses_one_date_and_shows_booking_button(client):
    client.post("/patient/login", data={
        "email": "patient@example.com", "password": "StrongPassword123!"
    })
    response = client.get("/patient/doctors/9?date=2026-11-25")
    assert response.status_code == 200
    assert b'name="date"' in response.data
    assert b'name="start_date"' not in response.data
    assert b'name="end_date"' not in response.data
    assert b"Book this slot" in response.data
    assert b"1 available of 1" in response.data
    assert b"2026-11-25" in response.data


def test_patient_can_submit_slot_booking(client):
    client.post("/patient/login", data={
        "email": "patient@example.com", "password": "StrongPassword123!"
    })
    response = client.post("/patient/book", data={
        "doctor_id": "9",
        "slot_id": "9#1#1#2026-11-25T10:00:00+05:30",
        "slot_time": "2026-11-25T10:00:00+05:30",
        "date": "2026-11-25",
        "idempotency_key": "test-idempotency-key",
    })
    assert response.status_code == 302
    assert "/patient/doctors/9?date=2026-11-25" in response.headers["Location"]


def test_patient_sidebar_shows_waitlist_without_milestone_heading(client):
    client.post("/patient/login", data={
        "email": "patient@example.com", "password": "StrongPassword123!"
    })
    response = client.get("/patient/dashboard")
    assert response.status_code == 200
    assert b"MILESTONE" not in response.data
    assert b"<span>Waitlist</span>" in response.data
    assert b"Waitlists &amp; Offers" not in response.data


def test_patient_waitlists_page_renders(client):
    client.post("/patient/login", data={
        "email": "patient@example.com", "password": "StrongPassword123!"
    })
    response = client.get("/patient/waitlists")
    assert response.status_code == 200
    assert b"Waitlists &amp; Hold Offers" in response.data
    assert b"No waitlists yet" in response.data


def test_patient_reschedule_page_shows_matching_slots(client):
    client.post("/patient/login", data={
        "email": "patient@example.com", "password": "StrongPassword123!"
    })
    response = client.get("/patient/reschedule/123?date=2099-12-01")
    assert response.status_code == 200
    assert b"Reschedule appointment" in response.data
    assert b"target_slot_time" in response.data
    assert b"10:00 AM IST" in response.data


def test_patient_reschedule_page_shows_limit_usage(client):
    client.post("/patient/login", data={
        "email": "patient@example.com", "password": "StrongPassword123!"
    })
    response = client.get("/patient/reschedule/123?date=2099-12-01")
    assert b"Reschedules used:</strong> 0 of 2" in response.data
    assert b"maximum of 2 times" in response.data


def test_patient_cannot_open_reschedule_after_two_reschedules(client):
    client.post("/patient/login", data={
        "email": "patient@example.com", "password": "StrongPassword123!"
    })
    response = client.get("/patient/reschedule/124?date=2099-12-01")
    assert response.status_code == 302
    assert "/patient/booking-history" in response.headers["Location"]


def test_booking_history_hides_reschedule_button_at_limit(client, monkeypatch):
    import app.blueprints.patient as patient_bp
    original_get = patient_bp.get

    def fake_get(path, *args, **kwargs):
        if path == "/patients/appointments":
            base = {"doctor_id": 9, "doctor_first_name": "Test", "status": "CONFIRMED",
                    "start_at_ist": "2099-12-01 10:00:00", "end_at_ist": "2099-12-01 11:00:00",
                    "hospital_name": "Care", "city": "Hyderabad"}
            return {"appointments": [
                {**base, "appointment_id": 501, "reschedule_count": 2},
                {**base, "appointment_id": 502, "reschedule_count": 1},
            ]}
        if path == "/appointments/refunds":
            return {"refunds": []}
        return original_get(path, *args, **kwargs)

    monkeypatch.setattr(patient_bp, "get", fake_get)
    client.post("/patient/login", data={
        "email": "patient@example.com", "password": "StrongPassword123!"
    })
    response = client.get("/patient/booking-history")
    assert response.status_code == 200
    assert b"/patient/reschedule/501" not in response.data
    assert b"Reschedule limit reached (2 of 2 used)" in response.data
    assert b"/patient/reschedule/502" in response.data


def test_waitlist_shows_specialisation_names_not_raw_data(client, monkeypatch):
    import app.blueprints.patient as patient_bp
    original_get = patient_bp.get

    def fake_get(path, *args, **kwargs):
        if path == "/patients/me/waitlists":
            return {"waitlists": [{"doctorId": "2", "slotId": "2#4#3#2026-11-30T15:00:00+05:30",
                                   "slotTime": "2026-11-30T15:00:00+05:30", "status": "WAITING", "position": 1}]}
        if path == "/doctors/2":
            return {"doctor_id": 2, "first_name": "shoshek", "last_name": "doc",
                    "specialisations": [{"specialisation_id": 9, "specialisation_name": "Ophthalmology"}]}
        return original_get(path, *args, **kwargs)

    monkeypatch.setattr(patient_bp, "get", fake_get)
    client.post("/patient/login", data={"email": "patient@example.com", "password": "StrongPassword123!"})
    response = client.get("/patient/waitlists")
    assert b"Ophthalmology" in response.data
    assert b"specialisation_id" not in response.data


def test_slot_booked_by_me_shows_booking_not_join_waitlist(client, monkeypatch):
    import app.blueprints.patient as patient_bp
    original_get = patient_bp.get
    mine = "9#1#1#2026-12-01T10:00:00+05:30"

    def fake_get(path, *args, **kwargs):
        if path == "/doctors/9/slots":
            return {"slots": [
                {"slotId": mine, "slotTime": "2026-12-01T10:00:00+05:30", "consultationTypeId": 1,
                 "consultationFee": "500.00", "freeSeats": 0, "capacity": 1, "status": "FULLY_BOOKED"},
                {"slotId": "9#1#1#2026-12-01T11:00:00+05:30", "slotTime": "2026-12-01T11:00:00+05:30",
                 "consultationTypeId": 1, "consultationFee": "500.00", "freeSeats": 0, "capacity": 1,
                 "status": "FULLY_BOOKED"},
            ]}
        if path == "/patients/appointments":
            return {"appointments": [{"appointment_id": 1, "slot_id": mine, "status": "CONFIRMED"}]}
        if path == "/patients/me/waitlists":
            return {"waitlists": []}
        return original_get(path, *args, **kwargs)

    monkeypatch.setattr(patient_bp, "get", fake_get)
    client.post("/patient/login", data={"email": "patient@example.com", "password": "StrongPassword123!"})
    html = client.get("/patient/doctors/9?date=2026-12-01").get_data(as_text=True)
    assert "Your booking" in html and "You have booked this slot" in html
    assert html.count("Join waitlist</button>") == 1, "only the slot booked by someone else offers the waitlist"
    assert f'value="{mine}"' not in html.split("Join waitlist</button>")[0].rsplit("<form", 1)[-1]


def _doctor_login(client):
    client.post("/doctor/login", data={"email": "doctor@example.com", "password": "StrongPassword123!"})


def _type_form(**overrides):
    form = {"type_name": "15 Minutes", "duration_minutes": "15", "consultation_fee": "500",
            "capacity": "1", "description": "", "is_active": "on"}
    form.update(overrides)
    return form


def test_consultation_type_capacity_field_is_always_rendered_and_editable(client):
    _doctor_login(client)
    html = client.get("/doctor/consultation-types").get_data(as_text=True)
    field = html[html.index('id="type-capacity"') - 120:html.index('id="type-capacity"') + 120]
    assert 'name="capacity"' in field
    assert "disabled" not in field and "hidden" not in field
    assert 'id="capacity-hint"' in html


def test_health_camp_name_is_matched_case_insensitively(client, monkeypatch):
    import app.blueprints.doctor as doctor_bp
    posted = []
    _doctor_login(client)
    monkeypatch.setattr(doctor_bp, "post", lambda path, body, **k: posted.append(body) or {})
    client.post("/doctor/consultation-types",
                data=_type_form(type_name="  health camp   session ", duration_minutes="60", capacity="6"))
    assert posted and posted[0]["capacity"] == 6


def test_capacity_above_one_for_regular_type_is_reported_not_silently_reset(client, monkeypatch):
    import app.blueprints.doctor as doctor_bp
    posted = []
    _doctor_login(client)
    monkeypatch.setattr(doctor_bp, "post", lambda path, body, **k: posted.append(body) or {})
    response = client.post("/doctor/consultation-types",
                           data=_type_form(type_name="health camp", capacity="5"), follow_redirects=True)
    assert posted == [], "the type must not be saved with a silently changed capacity"
    assert "only allowed for the type named" in response.get_data(as_text=True)


def test_static_assets_are_cache_busted_by_content_hash(client):
    """nginx caches /static/ for 7 days; a changed app.js must get a new URL."""
    import re
    html = client.get("/").get_data(as_text=True)
    js = re.search(r'src="(/static/js/app\.js\?v=([0-9a-f]{12}))"', html)
    css = re.search(r'href="(/static/css/app\.css\?v=([0-9a-f]{12}))"', html)
    assert js and css, "asset URLs must carry a ?v=<hash> version"
    assert client.get(js.group(1)).status_code == 200


def test_booking_history_shows_reschedules_used_out_of_allowed(client, monkeypatch):
    import app.blueprints.patient as patient_bp
    original_get = patient_bp.get

    def fake_get(path, *args, **kwargs):
        if path == "/patients/appointments":
            base = {"doctor_id": 9, "doctor_first_name": "Test", "status": "CONFIRMED",
                    "start_at_ist": "2099-12-01 10:00:00", "end_at_ist": "2099-12-01 11:00:00",
                    "hospital_name": "Care", "city": "Hyderabad"}
            return {"appointments": [
                {**base, "appointment_id": 601, "reschedule_count": 1},
                {**base, "appointment_id": 602, "reschedule_count": 0},
            ]}
        if path == "/appointments/refunds":
            return {"refunds": []}
        return original_get(path, *args, **kwargs)

    monkeypatch.setattr(patient_bp, "get", fake_get)
    client.post("/patient/login", data={
        "email": "patient@example.com", "password": "StrongPassword123!"
    })
    html = client.get("/patient/booking-history").data.decode()
    assert "<span>Rescheduled</span>&nbsp;1 of 2</span>" in html
    assert 'title="Rescheduled 1 of 2 allowed times"' in html
    assert html.count("reschedule-count-pill") == 1, "never-rescheduled bookings show no badge"
    assert ">1 time<" not in html


def test_blackout_conflict_cancel_sends_blackout_reason_and_reports_waitlist(client, monkeypatch):
    import app.blueprints.doctor as doctor_bp
    posted = []
    _doctor_login(client)
    monkeypatch.setattr(doctor_bp, "post", lambda path, body, **k: posted.append((path, body)) or {
        "cancellation": {"refund_amount": "1000.00", "refund_percentage": "100", "slot_cancelled": True,
                         "cancelled_appointments": 1,
                         "waitlist_cleanup": {"removed_waitlists": 2, "notified_patients": 2}}})
    response = client.post("/doctor/blackouts/conflicts/100/cancel", headers={"Accept": "application/json"})
    assert posted == [("/appointments/100/cancel", {"reason": "BLACKOUT"})]
    message = response.get_json()["message"]
    assert message.startswith("Appointment cancelled successfully. Refund recorded: ₹1000.00 (100%).")
    assert "2 waitlisted patient(s) were removed and notified." in message


def test_doctor_cancel_messages_are_unchanged_when_no_slot_was_closed(client, monkeypatch):
    import app.blueprints.doctor as doctor_bp
    _doctor_login(client)
    monkeypatch.setattr(doctor_bp, "post", lambda path, body, **k: {
        "cancellation": {"refund_amount": "500.00", "refund_percentage": "100"}})
    json_message = client.post("/doctor/blackouts/conflicts/7/cancel",
                               headers={"Accept": "application/json"}).get_json()["message"]
    assert json_message == "Appointment cancelled successfully. Refund recorded: ₹500.00 (100%)."
    page = client.post("/doctor/appointments/7/cancel", follow_redirects=True).get_data(as_text=True)
    assert "Appointment cancelled. Refund recorded: ₹500.00 (100% of the consultation fee)." in page
    assert "waitlisted patient" not in page



def test_booking_conflict_that_is_not_capacity_does_not_offer_waitlist(client, monkeypatch):
    from app.api_client import APIError

    client.post("/patient/login", data={
        "email": "patient@example.com", "password": "StrongPassword123!"
    })

    def conflict(*args, **kwargs):
        raise APIError("Patient already has an overlapping appointment", status=409)

    monkeypatch.setattr("app.blueprints.patient.post", conflict)
    response = client.post("/patient/book", data={
        "doctor_id": "9",
        "slot_id": "9#1#1#2026-11-25T10:00:00+05:30",
        "slot_time": "2026-11-25T10:00:00+05:30",
        "date": "2026-11-25",
        "idempotency_key": "test-conflict-key",
    })

    assert response.status_code == 302
    assert "waitlist_slot" not in response.headers["Location"]


def test_full_slot_conflict_redirects_without_stale_global_warning(client, monkeypatch):
    from app.api_client import APIError

    client.post("/patient/login", data={
        "email": "patient@example.com", "password": "StrongPassword123!"
    })

    def full_slot(*args, **kwargs):
        raise APIError("This appointment slot is full", status=409)

    monkeypatch.setattr("app.blueprints.patient.post", full_slot)
    response = client.post("/patient/book", data={
        "doctor_id": "9",
        "slot_id": "9#1#1#2026-11-25T10:00:00+05:30",
        "slot_time": "2026-11-25T10:00:00+05:30",
        "date": "2026-11-25",
        "idempotency_key": "test-full-slot-key",
    })

    assert response.status_code == 302
    assert "waitlist_slot=" in response.headers["Location"]
