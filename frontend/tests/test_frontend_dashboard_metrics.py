"""Patient and doctor overview metric cards, and their fallbacks."""

from datetime import datetime, timedelta

import pytest

from app import dashboard_metrics as dm
from app.api_client import APIError

NOW = datetime(2026, 12, 14, 22, 30)


def booking(appointment_id, status, days, doctor_id=9, reschedules=0, hour=11):
    start = (NOW + timedelta(days=days)).replace(hour=hour, minute=0)
    return {"appointment_id": appointment_id, "doctor_id": doctor_id, "status": status,
            "start_at_ist": start.strftime("%Y-%m-%d %H:%M:%S"),
            "end_at_ist": (start + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
            "doctor_first_name": "shoshek", "doctor_last_name": "doc", "reschedule_count": reschedules,
            "hospital_name": "CARE Hospitals", "branch_name": "Banjara Hills Branch", "city": "Hyderabad"}


@pytest.mark.parametrize("value, text", [
    ("0", "₹0"), ("950.00", "₹950"), ("9500", "₹9,500"), ("150000.00", "₹1,50,000"),
    ("12345678.50", "₹1,23,45,678.50"), (None, "₹0"), ("junk", "₹0"),
])
def test_rupees_use_indian_grouping(value, text):
    assert dm.format_inr(value) == text


def test_patient_cards_from_real_shaped_data():
    bookings = [booking(1, "CONFIRMED", 7, reschedules=1), booking(2, "CONFIRMED", 8), booking(3, "CONFIRMED", 9),
                booking(4, "COMPLETED", -10), booking(5, "NO_SHOW", -9), booking(6, "NO_SHOW", -8),
                booking(7, "CANCELLED_BY_PATIENT", -2)]
    refunds = [{"refund_amount": "1000.00"}, {"refund_amount": "500.00"}]
    epoch = 1_800_000_000
    waitlists = [{"status": "OFFERED", "slotTime": "2026-12-23T10:00:00+05:30", "expires_at": epoch + 12 * 60 + 30},
                 {"status": "WAITING", "position": 2}, {"status": "WAITING", "position": 4}]
    cards = dm.patient_overview(bookings, refunds, waitlists, NOW, now_epoch=epoch)

    nxt = cards["next_appointment"]
    assert nxt["appointment_id"] == 1 and nxt["relative"] == "in 7 days"
    assert nxt["when"] == "Mon 21 Dec, 11:00–12:00 IST"
    assert nxt["hospital"] == "CARE Hospitals – Banjara Hills Branch, Hyderabad"
    assert (nxt["reschedules_used"], nxt["can_reschedule"], nxt["change_until"]) == (1, True, "21 Dec, 05:00")
    assert cards["limits"] == {"active": 3, "max_active": 3, "at_limit": True,
                               "weekly": {"doctor": "Dr. shoshek doc", "week_of": "21 Dec", "used": 3, "limit": 3}}
    assert cards["attendance"] == {"attended": 1, "missed": 2, "visits": 3, "attended_percent": 33}
    assert cards["refunds"] == {"total": "₹1,500", "count": 2}
    assert cards["waitlist"] == {"offers": [{"slot_time": "Wed 23 Dec, 10:00", "minutes_left": 12}],
                                 "waiting": 2, "best_position": 2}


def test_offer_countdown_uses_epoch_time_not_the_server_timezone():
    epoch = 1_800_000_000
    entry = [{"status": "OFFERED", "slotTime": "2026-12-23T10:00:00+05:30", "expires_at": epoch + 60 * 14}]
    # The naive IST "now" must not affect the countdown at all.
    for now in (NOW, NOW - timedelta(hours=5, minutes=30), NOW + timedelta(hours=9)):
        assert dm.patient_overview([], [], entry, now, now_epoch=epoch)["waitlist"]["offers"][0]["minutes_left"] == 14
    expired = [{**entry[0], "expires_at": epoch - 1}]
    assert dm.patient_overview([], [], expired, NOW, now_epoch=epoch)["waitlist"]["offers"] == []


def test_reschedule_is_not_offered_at_the_limit_or_inside_the_cutoff():
    at_limit = dm.patient_overview([booking(1, "CONFIRMED", 7, reschedules=2)], [], [], NOW)
    assert at_limit["next_appointment"]["can_reschedule"] is False
    soon = dm.patient_overview([{**booking(1, "CONFIRMED", 0), "start_at_ist": "2026-12-15 02:00:00"}], [], [], NOW)
    assert soon["next_appointment"]["can_reschedule"] is False
    assert soon["next_appointment"]["relative"] == "tomorrow"


def test_patient_cards_degrade_per_source():
    cards = dm.patient_overview(None, None, None, NOW)
    assert cards == {"next_appointment": None, "limits": None, "attendance": None, "refunds": None, "waitlist": None}
    junk = dm.patient_overview([{"status": "CONFIRMED", "start_at_ist": "not a date"}, "x"], [{"refund_amount": "x"}],
                               [{"status": "OFFERED", "expires_at": "soon"}], NOW)
    assert junk["next_appointment"] is None and junk["refunds"]["total"] == "₹0"
    assert junk["waitlist"]["offers"] == []


def test_today_strip_states():
    slots = [{"slotTime": "2026-12-14T10:00:00+05:30", "capacity": 1, "bookedCount": 1},
             {"slotTime": "2026-12-14T09:00:00+05:30", "capacity": 1, "bookedCount": 0},
             {"slotTime": "2026-12-14T11:00:00+05:30", "capacity": 10, "bookedCount": 4},
             {"slotTime": "2026-12-14T12:00:00+05:30", "capacity": 1, "isBlackout": True},
             {"slotTime": "2026-12-14T13:00:00+05:30", "capacity": 1, "status": "INACTIVE"}]
    assert [(b["time"], b["state"], b["note"]) for b in dm.today_strip(slots)] == [
        ("09:00", "free", "Free"), ("10:00", "full", "1/1 booked"),
        ("11:00", "partial", "4/10 booked"), ("12:00", "blocked", "Blocked")]


METRICS = {
    "basis": "Recorded consultation fees, not payments received",
    "revenue": {"month": "2026-12", "previous_month_net": "8000.00",
                "current": {"completed_count": 3, "completed_amount": "3000.00", "no_show_count": 4,
                            "no_show_amount": "4000.00", "kept_from_cancellations": "2500.00",
                            "patient_cancellations": 5, "refunded": "18500.00", "net": "9500.00"},
                "weekly": [{"week_start": "2026-11-23", "net": "1000.00"}, {"week_start": "2026-11-30", "net": "0.00"},
                           {"week_start": "2026-12-07", "net": "4000.00"}, {"week_start": "2026-12-14", "net": "2000.00"}],
                "booked_ahead": {"appointments": 3, "amount": "3000.00"}},
    "no_show": {"no_shows": 2, "attended": 9, "rate_percent": 18},
    "outcomes_to_record": 4,
    "cancellations_30d": {"by_patients": 12, "by_doctor": 3, "refunded": "15000.00"},
    "utilisation": {"this_week": {"booked": 14, "capacity": 45, "percent": 31},
                    "last_week": {"booked": 10, "capacity": 45, "percent": 22}},
    "waitlist_demand": {"patients_waiting": 5, "full_slots": 3, "days_ahead": 14,
                        "busiest": {"slot_time": "2026-12-21T11:00:00+05:30", "waiting": 3}},
}


def test_doctor_view_formats_the_api_response():
    view = dm.doctor_overview(METRICS)
    assert view["revenue"]["net"] == "₹9,500" and view["revenue"]["month_label"] == "December 2026"
    assert [w["height"] for w in view["revenue"]["weekly"]] == [25, 0, 100, 50]
    assert view["revenue"]["ahead"] == "₹3,000"
    assert view["waitlist_demand"]["busiest_label"] == "Mon 21 Dec, 11:00"
    assert dm.doctor_overview(None) is None
    partial = dm.doctor_overview({"revenue": None, "outcomes_to_record": 0})
    assert "revenue" not in partial and partial["outcomes_to_record"] == 0


# ---------------------------------------------------------------------------
# Rendered pages
# ---------------------------------------------------------------------------

def _patient_login(client):
    client.post("/patient/login", data={"email": "patient@example.com", "password": "StrongPassword123!"})


def _doctor_login(client):
    client.post("/doctor/login", data={"email": "doctor@example.com", "password": "StrongPassword123!"})


def test_patient_overview_shows_metric_cards(client, monkeypatch):
    import app.blueprints.patient as patient_bp
    original = patient_bp.get
    future = (datetime.now() + timedelta(days=7)).replace(hour=11, minute=0, second=0, microsecond=0)

    def fake_get(path, *args, **kwargs):
        if path == "/patients/appointments":
            return {"appointments": [{**booking(1, "CONFIRMED", 0, reschedules=1),
                                      "start_at_ist": future.strftime("%Y-%m-%d %H:%M:%S"),
                                      "end_at_ist": (future + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")},
                                     booking(4, "COMPLETED", -10), booking(5, "NO_SHOW", -9)]}
        if path == "/appointments/refunds":
            return {"refunds": [{"refund_amount": "1000.00"}]}
        if path == "/patients/me/waitlists":
            return {"waitlists": []}
        return original(path, *args, **kwargs)

    monkeypatch.setattr(patient_bp, "get", fake_get)
    _patient_login(client)
    html = client.get("/patient/dashboard").get_data(as_text=True)
    assert "Active bookings" in html and "1 of 3" in html
    assert "Dr. shoshek doc · in 7 days" in html and "Rescheduled 1 of 2" in html
    assert "/patient/reschedule/1" in html
    assert "Refunds received" in html and "₹1,000" in html
    assert "1 attended, 1 missed of your last 2 visits" in html
    assert "You aren't on any waitlist." in html
    assert "Your patient profile is ready" not in html
    assert "Welcome to your patient workspace" in html, "the existing welcome panel stays"


def test_patient_overview_is_unchanged_when_metrics_are_unavailable(client, monkeypatch):
    import app.blueprints.patient as patient_bp
    original = patient_bp.get

    def fake_get(path, *args, **kwargs):
        if path in {"/patients/appointments", "/appointments/refunds", "/patients/me/waitlists"}:
            raise APIError("MediSlot is temporarily unavailable", 503)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(patient_bp, "get", fake_get)
    _patient_login(client)
    response = client.get("/patient/dashboard")
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Your patient profile is ready" in html and "Check availability before booking" in html
    assert "Active bookings" not in html
    assert "temporarily unavailable" not in html, "metric failures never flash an error"


def test_doctor_overview_shows_revenue_and_practice_metrics(client, monkeypatch):
    import app.blueprints.doctor as doctor_bp
    original = doctor_bp.get

    def fake_get(path, *args, **kwargs):
        if path == "/doctors/metrics":
            return METRICS
        if path == "/doctors/schedule":
            return {"slots": [{"slotTime": "2026-12-14T09:00:00+05:30", "capacity": 1, "bookedCount": 1},
                              {"slotTime": "2026-12-14T10:00:00+05:30", "capacity": 1, "bookedCount": 0}],
                    "appointments": []}
        return original(path, *args, **kwargs)

    monkeypatch.setattr(doctor_bp, "get", fake_get)
    _doctor_login(client)
    html = client.get("/doctor/dashboard").get_data(as_text=True)
    for text in ("Revenue · December 2026", "₹9,500", "Last month: ₹8,000", "Completed visits (3)",
                 "No-shows, fee kept (4)", "Kept from patient cancellations (5)", "Refunded this month: ₹18,500",
                 "Booked ahead: ₹3,000 across 3 upcoming visits", "Recorded consultation fees, not payments received",
                 "14 of 45 seats · last week 22%", "Last 30 days · 2 of 11 visits", "Outcomes to record",
                 "By patients: <strong>12</strong>", "5</strong> patients waiting across 3 full slots",
                 "Busiest: Mon 21 Dec, 11:00 (3 waiting)", "Today at a glance"):
        assert text in html, text
    # The original overview is all still there, first.
    assert html.index("Slots today") < html.index("Next upcoming patient") < html.index("Revenue · December 2026")
    assert "Practice snapshot" in html


def test_doctor_overview_is_unchanged_when_metrics_endpoint_is_missing(client, monkeypatch):
    import app.blueprints.doctor as doctor_bp
    original = doctor_bp.get

    def fake_get(path, *args, **kwargs):
        if path == "/doctors/metrics":
            raise APIError("doctor_id must be a positive integer", 400)   # backend not deployed yet
        return original(path, *args, **kwargs)

    monkeypatch.setattr(doctor_bp, "get", fake_get)
    _doctor_login(client)
    response = client.get("/doctor/dashboard")
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Slots today" in html and "Practice snapshot" in html
    assert "Revenue ·" not in html and "Outcomes to record" not in html
    assert "Today at a glance" not in html, "no slots today, no timeline"
    assert "Some overview data could not be loaded" not in html
