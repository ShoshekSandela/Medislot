"""Doctor dashboard metrics: revenue rules, periods, no-shows, utilisation,
waitlist demand, the GET /doctors/metrics endpoint and its routing."""

import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from lambdas.common import dashboard_metrics as dm

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-southeast-2")  # doctor.py builds a client at import
from lambdas.doctor import doctor  # noqa: E402

NOW = datetime(2026, 12, 14, 22, 30)          # Monday 14 Dec 2026, IST wall-clock


def row(day, status, fee="1000.00", kind=None, original=None, refund=None):
    return {"start_at_ist": datetime(2026, 12, day, 10, 0) if isinstance(day, int) else day,
            "status": status, "fee": Decimal(fee), "cancellation_type": kind,
            "original_fee": Decimal(original) if original else None,
            "refund_amount": Decimal(refund) if refund is not None else None}


# ---------------------------------------------------------------------------
# Revenue rules
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("appointment, earned, refunded", [
    (row(1, "COMPLETED"), "1000.00", "0.00"),
    (row(1, "NO_SHOW"), "1000.00", "0.00"),                                    # no refund for a no-show
    (row(1, "CANCELLED_BY_PATIENT", kind="PATIENT", original="1000.00", refund="500.00"), "500.00", "500.00"),
    (row(1, "CANCELLED_BY_PATIENT", kind="PATIENT", original="1000.00", refund="1000.00"), "0.00", "1000.00"),
    (row(1, "CANCELLED_BY_DOCTOR", kind="DOCTOR", original="1000.00", refund="1000.00"), "0.00", "1000.00"),
    (row(1, "CONFIRMED"), "0.00", "0.00"),                                     # not earned yet
    (row(1, "CANCELLED_BY_PATIENT", kind="PATIENT", refund="250.00"), "750.00", "250.00"),  # legacy: no original_fee
])
def test_each_status_contributes_the_right_amount(appointment, earned, refunded):
    assert dm.row_revenue(appointment) == (Decimal(earned), Decimal(refunded))


def test_month_revenue_breakdown_and_net():
    rows = [row(2, "COMPLETED"), row(3, "COMPLETED"), row(4, "NO_SHOW"),
            row(5, "CANCELLED_BY_PATIENT", kind="PATIENT", original="1000.00", refund="500.00"),
            row(6, "CANCELLED_BY_DOCTOR", kind="DOCTOR", original="1000.00", refund="1000.00"),
            row(20, "CONFIRMED"),
            row(datetime(2026, 11, 28, 10), "COMPLETED", fee="800.00")]       # last month
    result = dm.revenue(rows, NOW)
    current = result["current"]
    assert result["month"] == "2026-12"
    assert (current["completed_count"], current["completed_amount"]) == (2, Decimal("2000.00"))
    assert (current["no_show_count"], current["no_show_amount"]) == (1, Decimal("1000.00"))
    assert current["kept_from_cancellations"] == Decimal("500.00")
    assert current["refunded"] == Decimal("1500.00")
    assert current["net"] == Decimal("3500.00")
    assert result["previous_month_net"] == Decimal("800.00")


def test_revenue_is_credited_to_the_month_and_week_of_the_appointment():
    rows = [row(datetime(2026, 11, 30, 23, 59), "COMPLETED"), row(datetime(2026, 12, 1, 0, 0), "COMPLETED")]
    result = dm.revenue(rows, NOW)
    assert result["current"]["net"] == Decimal("1000.00")
    assert result["previous_month_net"] == Decimal("1000.00")
    weeks = {w["week_start"]: w["net"] for w in result["weekly"]}
    assert list(weeks) == ["2026-11-23", "2026-11-30", "2026-12-07", "2026-12-14"]
    assert weeks["2026-11-30"] == Decimal("2000.00")    # Mon 30 Nov - Sun 6 Dec holds both


def test_query_window_covers_previous_month_four_weeks_and_thirty_days():
    lower, upper = dm.query_window(datetime(2026, 12, 3, 9))
    assert lower == datetime(2026, 11, 1) and upper == datetime(2027, 1, 1)
    lower, upper = dm.query_window(datetime(2026, 3, 30, 9))   # week runs into April
    assert lower == datetime(2026, 2, 1) and upper == datetime(2026, 4, 6)


def test_no_show_rate_uses_the_last_thirty_days_only():
    rows = [row(10, "COMPLETED"), row(11, "COMPLETED"), row(12, "COMPLETED"), row(13, "NO_SHOW"),
            row(datetime(2026, 11, 1, 10), "NO_SHOW"), row(20, "COMPLETED")]   # too old / in the future
    assert dm.no_show_rate(rows, NOW) == {"no_shows": 1, "attended": 3, "rate_percent": 25}
    assert dm.no_show_rate([], NOW)["rate_percent"] is None


def test_utilisation_counts_only_bookable_capacity():
    slots = [{"capacity": 1, "bookedCount": 1, "status": "FULLY_BOOKED"},
             {"capacity": 10, "bookedCount": 4, "status": "PARTIALLY_BOOKED"},
             {"capacity": 1, "bookedCount": 0, "status": "AVAILABLE"},
             {"capacity": 1, "bookedCount": 0, "isBlackout": True},
             {"capacity": 1, "bookedCount": 0, "status": "SLOT_CANCELLED_BY_DOCTOR"},
             {"capacity": 1, "bookedCount": 0, "status": "INACTIVE"}]
    assert dm.utilisation(slots) == {"booked": 5, "capacity": 12, "percent": 42}
    assert dm.utilisation([])["percent"] is None


def test_only_future_full_bookable_slots_can_have_a_waitlist():
    def slot(hours, booked, held=0, **extra):
        when = (NOW + timedelta(hours=hours)).isoformat() + "+05:30"
        return {"slotId": f"s{hours}", "slotTime": when, "capacity": 1, "bookedCount": booked,
                "heldCount": held, **extra}
    slots = [slot(5, 1), slot(6, 0, held=1), slot(7, 0), slot(-2, 1), slot(8, 1, isBlackout=True)]
    assert [s["slotId"] for s in dm.full_upcoming_slots(slots, NOW)] == ["s5", "s6"]


def test_to_json_makes_decimals_safe_for_the_api():
    out = dm.to_json({"a": Decimal("1.5"), "b": [Decimal("2")], "c": 3, "d": None})
    assert out == {"a": "1.50", "b": ["2.00"], "c": 3, "d": None}
    json.dumps(out)


# ---------------------------------------------------------------------------
# GET /doctors/metrics
# ---------------------------------------------------------------------------

class FakeConnection:
    def __init__(self, history, fail=None):
        self.history, self.fail, self.statements = history, fail or set(), []

    def cursor(self):
        connection = self

        class Cursor:
            def __enter__(self): return self
            def __exit__(self, *exc): return False

            def execute(self, sql, params=()):
                sql = " ".join(sql.split())
                connection.statements.append((sql, params))
                for word in connection.fail:
                    if word in sql:
                        raise RuntimeError("injected failure")
                if "AS refund_amount FROM appointments a" in sql:
                    self.rows = connection.history
                elif "AS appointments, COALESCE(SUM(" in sql and "status IN ('CONFIRMED', 'BOOKED')" in sql:
                    self.rows = [{"appointments": 3, "amount": Decimal("3000.00")}]
                elif "AS pending FROM appointments" in sql:
                    self.rows = [{"pending": 4}]
                elif "GROUP BY r.cancellation_type" in sql:
                    self.rows = [{"cancellation_type": "PATIENT", "appointments": 12, "refunded": Decimal("9000.00")},
                                 {"cancellation_type": "DOCTOR", "appointments": 3, "refunded": Decimal("3000.00")}]
                else:
                    raise AssertionError("unexpected SQL: " + sql)

            def fetchall(self): return list(self.rows)
            def fetchone(self): return self.rows[0] if self.rows else None

        return Cursor()


def week_slots(doctor_id, lower, upper):
    if lower.startswith("2026-12-14"):          # this week
        return [{"slotId": "a", "slotTime": "2026-12-15T09:00:00+05:30", "capacity": 1, "bookedCount": 1},
                {"slotId": "b", "slotTime": "2026-12-15T10:00:00+05:30", "capacity": 3, "bookedCount": 0}]
    if lower.startswith("2026-12-07"):          # last week
        return [{"slotId": "c", "slotTime": "2026-12-08T09:00:00+05:30", "capacity": 2, "bookedCount": 1}]
    return []                                   # waitlist look-ahead uses this week's call above


def test_metrics_endpoint_returns_every_section_as_json(monkeypatch):
    monkeypatch.delenv("WAITLIST_TABLE_NAME", raising=False)
    history = [row(2, "COMPLETED"), row(4, "NO_SHOW"),
               row(5, "CANCELLED_BY_PATIENT", kind="PATIENT", original="1000.00", refund="500.00")]
    connection = FakeConnection(history)
    result = doctor.doctor_metrics(connection, 42, now=NOW, slots_loader=week_slots,
                                   waiting_loader=lambda slot_id: 0)
    json.dumps(result)                                       # API-safe
    assert result["basis"] == "Recorded consultation fees, not payments received"
    assert result["revenue"]["current"]["net"] == "2500.00"
    assert result["revenue"]["booked_ahead"] == {"appointments": 3, "amount": "3000.00"}
    assert result["no_show"]["rate_percent"] == 50
    assert result["outcomes_to_record"] == 4
    assert result["cancellations_30d"] == {"by_patients": 12, "by_doctor": 3, "refunded": "12000.00"}
    assert result["utilisation"]["this_week"] == {"booked": 1, "capacity": 4, "percent": 25}
    assert result["utilisation"]["last_week"]["percent"] == 50
    # Every query is scoped to this doctor.
    assert all(params[0] == 42 for _, params in connection.statements)
    # The history query runs once and feeds both revenue and the no-show rate.
    assert sum("AS refund_amount FROM appointments a" in s for s, _ in connection.statements) == 1


def test_one_failing_section_does_not_hide_the_others(monkeypatch):
    connection = FakeConnection([row(2, "COMPLETED")], fail={"GROUP BY r.cancellation_type"})

    def broken_slots(*args):
        raise RuntimeError("dynamodb unavailable")

    result = doctor.doctor_metrics(connection, 42, now=NOW, slots_loader=broken_slots,
                                   waiting_loader=lambda slot_id: 0)
    assert result["cancellations_30d"] is None and result["utilisation"] is None
    assert result["revenue"]["current"]["net"] == "1000.00"
    assert result["outcomes_to_record"] == 4


def test_waitlist_demand_counts_waiting_patients_on_full_upcoming_slots():
    def slots(doctor_id, lower, upper):
        return [{"slotId": "full1", "slotTime": "2026-12-16T09:00:00+05:30", "capacity": 1, "bookedCount": 1},
                {"slotId": "full2", "slotTime": "2026-12-17T09:00:00+05:30", "capacity": 1, "bookedCount": 1},
                {"slotId": "free", "slotTime": "2026-12-18T09:00:00+05:30", "capacity": 1, "bookedCount": 0}]
    asked = []

    def waiting(slot_id):
        asked.append(slot_id)
        return {"full1": 1, "full2": 3}.get(slot_id, 0)

    result = doctor.doctor_metrics(FakeConnection([]), 42, now=NOW, slots_loader=slots, waiting_loader=waiting)
    assert result["waitlist_demand"]["patients_waiting"] == 4
    assert result["waitlist_demand"]["full_slots"] == 2
    assert result["waitlist_demand"]["busiest"] == {"slot_time": "2026-12-17T09:00:00+05:30", "waiting": 3}
    assert "free" not in asked, "only full slots are queried"


def test_waitlist_demand_is_off_when_the_lambda_has_no_waitlist_table(monkeypatch):
    monkeypatch.delenv("WAITLIST_TABLE_NAME", raising=False)
    result = doctor.doctor_metrics(FakeConnection([]), 42, now=NOW, slots_loader=week_slots)
    assert result["waitlist_demand"] is None


def test_metrics_route_is_not_mistaken_for_a_public_doctor_id(monkeypatch):
    @contextmanager
    def fake_db():
        yield object()

    monkeypatch.setattr(doctor, "get_db_connection", fake_db)
    monkeypatch.setattr(doctor, "doctor_id_from_auth", lambda connection, identity: 42)
    monkeypatch.setattr(doctor, "doctor_metrics", lambda connection, doctor_id: {"ok": doctor_id})
    event = {"httpMethod": "GET", "path": "/doctors/metrics", "resource": "/doctors/{proxy+}",
             "pathParameters": {"proxy": "metrics"},
             "requestContext": {"authorizer": {"profileId": "42", "role": "doctor"}}}
    result = doctor.lambda_handler(event, type("Ctx", (), {"aws_request_id": "r"})())
    assert result["statusCode"] == 200, result
    assert json.loads(result["body"]) == {"ok": 42}
    event["requestContext"]["authorizer"]["role"] = "patient"
    assert doctor.lambda_handler(event, type("Ctx", (), {"aws_request_id": "r"})())["statusCode"] == 403
