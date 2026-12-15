from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
import pytest

# The Lambda package declares PyMySQL; skip locally if that runtime dependency
# is not installed rather than injecting a fake module into other tests.
pytest.importorskip("pymysql")

import lambdas.slot_materializer.slot_materializer as materializer

IST = ZoneInfo("Asia/Kolkata")


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params):
        self.executed = (sql, params)

    def fetchall(self):
        return self.rows


class FakeConnection:
    def __init__(self, rows=None):
        self.cursor_instance = FakeCursor(rows or [])

    def cursor(self):
        return self.cursor_instance


class FakeSlotsTable:
    name = "slots"

    def __init__(self, items=None):
        self.items = items or []
        self.updates = []

    def query(self, **kwargs):
        return {"Items": self.items}

    def update_item(self, **kwargs):
        self.updates.append(kwargs)


def test_duration_refresh_generates_new_grid_when_no_bookings_or_holds(monkeypatch):
    generated = []
    monkeypatch.setattr(
        materializer,
        "get_availability",
        lambda *args, **kwargs: [{
            "availability_id": 1,
            "doctor_id": 7,
            "hospital_id": 2,
            "consultation_type_id": 3,
            "start_time": time(9, 0),
            "end_time": time(10, 0),
            "duration_minutes": 20,
            "consultation_fee": "500.00",
            "capacity": 1,
        }],
    )
    monkeypatch.setattr(materializer, "get_protected_intervals", lambda *args: [])
    monkeypatch.setattr(materializer, "is_blackout", lambda *args: False)
    monkeypatch.setattr(
        materializer,
        "create_slot",
        lambda _table, _availability, start, end, _connection: generated.append((start, end)) or "created",
    )

    result = materializer.materialize_day(
        FakeConnection(), FakeSlotsTable(), date(2026, 12, 16), doctor_id=7
    )

    assert [start.strftime("%H:%M") for start, _ in generated] == ["09:00", "09:20", "09:40"]
    assert [end.strftime("%H:%M") for _, end in generated] == ["09:20", "09:40", "10:00"]
    assert result["created"] == 3


def test_duration_refresh_skips_new_slots_overlapping_existing_booking(monkeypatch):
    generated = []
    booked_start = datetime(2026, 12, 16, 9, 15, tzinfo=IST)
    booked_end = booked_start + timedelta(minutes=15)
    protected = [(booked_start, booked_end, "appointment")]

    monkeypatch.setattr(
        materializer,
        "get_availability",
        lambda *args, **kwargs: [{
            "availability_id": 1,
            "doctor_id": 7,
            "hospital_id": 2,
            "consultation_type_id": 3,
            "start_time": time(9, 0),
            "end_time": time(10, 0),
            "duration_minutes": 20,
            "consultation_fee": "500.00",
            "capacity": 1,
        }],
    )
    monkeypatch.setattr(materializer, "get_protected_intervals", lambda *args: protected)
    monkeypatch.setattr(materializer, "is_blackout", lambda *args: False)
    monkeypatch.setattr(
        materializer,
        "create_slot",
        lambda _table, _availability, start, end, _connection: generated.append((start, end)) or "created",
    )

    result = materializer.materialize_day(
        FakeConnection(), FakeSlotsTable(), date(2026, 12, 16), doctor_id=7
    )

    # 09:00–09:20 and 09:20–09:40 overlap the old confirmed appointment.
    # Only the free 09:40–10:00 interval is regenerated.
    assert [(start.strftime("%H:%M"), end.strftime("%H:%M")) for start, end in generated] == [
        ("09:40", "10:00")
    ]
    assert result["created"] == 1
    assert result["overlap_skipped"] == 2


def test_protected_intervals_include_confirmed_appointments_and_dynamodb_holds():
    appointment_start = datetime(2026, 12, 16, 9, 15)
    appointment_end = datetime(2026, 12, 16, 9, 30)
    connection = FakeConnection([{
        "start_at_ist": appointment_start,
        "end_at_ist": appointment_end,
    }])
    slots = FakeSlotsTable([{
        "doctorId": "7",
        "slotTime": "2026-12-16T10:00:00+05:30",
        "endTime": "2026-12-16T10:20:00+05:30",
        "bookedCount": 0,
        "heldCount": 1,
    }])

    intervals = materializer.get_protected_intervals(
        connection, slots, 7, date(2026, 12, 16)
    )

    assert len(intervals) == 2
    assert intervals[0][0] == appointment_start.replace(tzinfo=IST)
    assert intervals[1][0].strftime("%H:%M") == "10:00"
    assert "status = 'CONFIRMED'" in connection.cursor_instance.executed[0]
