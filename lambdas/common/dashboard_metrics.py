"""Pure aggregation for the doctor dashboard metrics (no AWS, no database).

Revenue rules (all amounts are consultation fees recorded in MediSlot, not
payments received; there is no payment integration):

* COMPLETED  -> the full fee is earned.
* NO_SHOW    -> the full fee is earned (no refund is issued for a no-show).
* CANCELLED_BY_PATIENT -> the part of the fee kept after the refund tier.
* CANCELLED_BY_DOCTOR  -> nothing (always a 100% refund).
* CONFIRMED / BOOKED   -> not earned yet ("booked ahead" is reported separately).

Revenue is credited to the period in which the appointment takes place.
"""

from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

ZERO = Decimal("0.00")
BLOCKED_SLOT_STATUSES = {"INACTIVE", "BLACKOUT", "SLOT_CANCELLED_BY_DOCTOR", "CANCELLED", "CANCELLING"}


def money(value):
    try:
        amount = Decimal(str(value if value not in (None, "") else "0"))
    except Exception:
        amount = ZERO
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def as_naive(value):
    """Datetime or ISO string -> naive IST datetime (stored values are IST wall-clock)."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    text = str(value or "").replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    return parsed.replace(tzinfo=None)


def week_start(moment):
    return datetime.combine((moment - timedelta(days=moment.weekday())).date(), datetime.min.time())


def month_start(moment):
    return datetime(moment.year, moment.month, 1)


def next_month(moment):
    return datetime(moment.year + (moment.month == 12), moment.month % 12 + 1, 1)


def query_window(now):
    """Earliest and latest appointment start the revenue/no-show rows must cover."""
    this_month = month_start(now)
    previous_month = month_start(this_month - timedelta(days=1))
    weeks_from = week_start(now) - timedelta(weeks=3)
    lower = min(previous_month, weeks_from, now - timedelta(days=30))
    upper = max(next_month(now), week_start(now) + timedelta(weeks=1))
    return lower, upper


def row_revenue(row):
    """(earned, refunded) for one appointment row."""
    status = str(row.get("status") or "").upper()
    fee = money(row.get("fee"))
    if status in {"COMPLETED", "NO_SHOW"}:
        return fee, ZERO
    if status.startswith("CANCELLED") or row.get("cancellation_type"):
        original = money(row.get("original_fee")) or fee
        refunded = money(row.get("refund_amount"))
        kind = str(row.get("cancellation_type") or "").upper()
        if kind == "PATIENT" or status == "CANCELLED_BY_PATIENT":
            return max(ZERO, original - refunded), refunded
        return ZERO, refunded
    return ZERO, ZERO


def summarise_period(rows, start, end):
    summary = {"completed_count": 0, "completed_amount": ZERO, "no_show_count": 0, "no_show_amount": ZERO,
               "kept_from_cancellations": ZERO, "patient_cancellations": 0, "refunded": ZERO}
    for row in rows:
        started = as_naive(row["start_at_ist"])
        if not (start <= started < end):
            continue
        status = str(row.get("status") or "").upper()
        earned, refunded = row_revenue(row)
        summary["refunded"] += refunded
        if status == "COMPLETED":
            summary["completed_count"] += 1
            summary["completed_amount"] += earned
        elif status == "NO_SHOW":
            summary["no_show_count"] += 1
            summary["no_show_amount"] += earned
        elif earned > ZERO:
            summary["patient_cancellations"] += 1
            summary["kept_from_cancellations"] += earned
    summary["net"] = summary["completed_amount"] + summary["no_show_amount"] + summary["kept_from_cancellations"]
    return summary


def revenue(rows, now):
    this_month = month_start(now)
    previous_month = month_start(this_month - timedelta(days=1))
    current = summarise_period(rows, this_month, next_month(now))
    previous = summarise_period(rows, previous_month, this_month)
    weeks = []
    first_week = week_start(now) - timedelta(weeks=3)
    for index in range(4):
        start = first_week + timedelta(weeks=index)
        weeks.append({"week_start": start.date().isoformat(),
                      "net": summarise_period(rows, start, start + timedelta(weeks=1))["net"]})
    return {"month": this_month.strftime("%Y-%m"), "current": current,
            "previous_month_net": previous["net"], "weekly": weeks}


def no_show_rate(rows, now, days=30):
    completed = no_shows = 0
    for row in rows:
        started = as_naive(row["start_at_ist"])
        if not (now - timedelta(days=days) <= started < now):
            continue
        status = str(row.get("status") or "").upper()
        completed += status == "COMPLETED"
        no_shows += status == "NO_SHOW"
    total = completed + no_shows
    return {"no_shows": no_shows, "attended": completed,
            "rate_percent": round(no_shows * 100 / total) if total else None}


def bookable(slot):
    return not (slot.get("isBlackout") is True
                or str(slot.get("status", "")).upper() in BLOCKED_SLOT_STATUSES)


def utilisation(slots):
    booked = capacity = 0
    for slot in slots:
        if not bookable(slot):
            continue
        capacity += max(1, int(slot.get("capacity") or 1))
        booked += max(0, int(slot.get("bookedCount") or 0))
    return {"booked": booked, "capacity": capacity,
            "percent": round(booked * 100 / capacity) if capacity else None}


def full_upcoming_slots(slots, now):
    """Bookable future slots with no free seat: the only ones a waitlist can exist for."""
    full = []
    for slot in slots:
        if not bookable(slot) or not slot.get("slotId"):
            continue
        if as_naive(slot["slotTime"]) <= now:
            continue
        taken = int(slot.get("bookedCount") or 0) + int(slot.get("heldCount") or 0)
        if taken >= max(1, int(slot.get("capacity") or 1)):
            full.append(slot)
    return sorted(full, key=lambda s: s["slotTime"])


def to_json(value):
    """Decimals -> two-decimal strings, recursively, for the API response."""
    if isinstance(value, Decimal):
        return str(value.quantize(Decimal("0.01")))
    if isinstance(value, dict):
        return {key: to_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [to_json(item) for item in value]
    return value
