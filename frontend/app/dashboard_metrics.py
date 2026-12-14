"""Shape API data into dashboard cards. Pure functions: no Flask, no HTTP.

Every function tolerates missing or malformed data and returns None for a card
it cannot build, so a template simply leaves that card out.
"""

import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

ACTIVE_STATUSES = {"CONFIRMED", "BOOKED"}
# Must match the backend weekly per-doctor rule (lambdas/appointment/appointment.py).
WEEKLY_LIMIT_STATUSES = {"CONFIRMED", "BOOKED", "COMPLETED", "NO_SHOW"}


def _when(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _status(row):
    return str((row or {}).get("status") or "").upper()


def _amount(value):
    try:
        return Decimal(str(value if value not in (None, "") else "0"))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def format_inr(value):
    """Indian digit grouping, no paise when the amount is whole: 150000 -> ₹1,50,000."""
    amount = _amount(value).quantize(Decimal("0.01"))
    negative = amount < 0
    rupees, paise = f"{abs(amount):.2f}".split(".")
    if len(rupees) > 3:
        head, tail = rupees[:-3], rupees[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        rupees = ",".join(([head] if head else []) + groups + [tail])
    text = f"₹{rupees}" + ("" if paise == "00" else f".{paise}")
    return f"-{text}" if negative else text


def _week_start(moment):
    return datetime.combine((moment - timedelta(days=moment.weekday())).date(), datetime.min.time())


def _doctor_name(row):
    name = " ".join(p for p in (row.get("doctor_first_name"), row.get("doctor_last_name")) if p)
    return f"Dr. {name}" if name else "Your doctor"


def _hospital(row):
    name = " – ".join(p for p in (row.get("hospital_name"), row.get("branch_name")) if p)
    return ", ".join(p for p in (name, row.get("city")) if p)


def _relative_days(start, now):
    days = (start.date() - now.date()).days
    if days <= 0:
        return "today"
    if days == 1:
        return "tomorrow"
    return f"in {days} days"


# ---------------------------------------------------------------------------
# Patient
# ---------------------------------------------------------------------------

def patient_overview(bookings, refunds, waitlists, now, *, now_epoch=None, max_active=3,
                     max_per_doctor_week=3, max_reschedules=2, cutoff_hours=6):
    """Cards for the patient overview. Each key is None when its data is unavailable.

    now is naive IST wall-clock time (how appointment times are stored); offer
    expiry is a Unix epoch, so it is compared with now_epoch, never now.
    """
    cards = {"next_appointment": None, "limits": None, "attendance": None, "refunds": None, "waitlist": None}
    rows = [b for b in bookings if isinstance(b, dict)] if isinstance(bookings, list) else None

    if rows is not None:
        upcoming = sorted(
            (b for b in rows if _status(b) in ACTIVE_STATUSES and _when(b.get("start_at_ist"))
             and _when(b.get("start_at_ist")) >= now),
            key=lambda b: _when(b.get("start_at_ist")),
        )
        if upcoming:
            nxt = upcoming[0]
            start, end = _when(nxt.get("start_at_ist")), _when(nxt.get("end_at_ist"))
            used = int(nxt.get("reschedule_count") or 0)
            change_until = start - timedelta(hours=cutoff_hours)
            cards["next_appointment"] = {
                "appointment_id": nxt.get("appointment_id"),
                "doctor": _doctor_name(nxt), "hospital": _hospital(nxt),
                "relative": _relative_days(start, now),
                "when": start.strftime("%a %d %b, %H:%M") + (f"–{end:%H:%M}" if end else "") + " IST",
                "reschedules_used": used, "max_reschedules": max_reschedules,
                "can_reschedule": used < max_reschedules and change_until > now,
                "change_until": change_until.strftime("%d %b, %H:%M"),
            }
            week = _week_start(start)
            same_doctor_week = sum(
                1 for b in rows
                if _status(b) in WEEKLY_LIMIT_STATUSES and str(b.get("doctor_id")) == str(nxt.get("doctor_id"))
                and _when(b.get("start_at_ist")) and week <= _when(b.get("start_at_ist")) < week + timedelta(days=7)
            )
            weekly = {"doctor": _doctor_name(nxt), "week_of": week.strftime("%d %b"),
                      "used": same_doctor_week, "limit": max_per_doctor_week}
        else:
            weekly = None
        cards["limits"] = {"active": len(upcoming), "max_active": max_active,
                           "at_limit": len(upcoming) >= max_active, "weekly": weekly}
        completed = sum(1 for b in rows if _status(b) == "COMPLETED")
        missed = sum(1 for b in rows if _status(b) == "NO_SHOW")
        if completed + missed:
            cards["attendance"] = {"attended": completed, "missed": missed, "visits": completed + missed,
                                   "attended_percent": round(completed * 100 / (completed + missed))}

    refund_rows = [r for r in refunds if isinstance(r, dict)] if isinstance(refunds, list) else None
    if refund_rows is not None:
        total = sum((_amount(r.get("refund_amount")) for r in refund_rows), Decimal("0"))
        cards["refunds"] = {"total": format_inr(total), "count": len(refund_rows)}

    entries = [w for w in waitlists if isinstance(w, dict)] if isinstance(waitlists, list) else None
    if entries is not None:
        offers, waiting = [], []
        now_epoch = time.time() if now_epoch is None else now_epoch
        for entry in entries:
            status = _status(entry)
            if status == "OFFERED" and entry.get("expires_at") not in (None, ""):
                try:
                    minutes = int((float(entry["expires_at"]) - now_epoch) // 60)
                except (TypeError, ValueError):
                    continue
                if minutes >= 0:
                    offers.append({"slot_time": _label(entry.get("slotTime")), "minutes_left": minutes})
            elif status == "WAITING":
                waiting.append(entry)
        positions = [int(w["position"]) for w in waiting if str(w.get("position") or "").isdigit()]
        cards["waitlist"] = {"offers": sorted(offers, key=lambda o: o["minutes_left"]),
                             "waiting": len(waiting), "best_position": min(positions) if positions else None}
    return cards


def _label(value):
    moment = _when(value)
    return moment.strftime("%a %d %b, %H:%M") if moment else ""


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------

def doctor_overview(metrics):
    """Display values for GET /doctors/metrics. None when the endpoint was unavailable."""
    if not isinstance(metrics, dict):
        return None
    view = {"basis": metrics.get("basis") or "Recorded consultation fees, not payments received"}

    revenue = metrics.get("revenue")
    if isinstance(revenue, dict) and isinstance(revenue.get("current"), dict):
        current = revenue["current"]
        weekly = [w for w in revenue.get("weekly") or [] if isinstance(w, dict)]
        peak = max((_amount(w.get("net")) for w in weekly), default=Decimal("0"))
        ahead = revenue.get("booked_ahead") or {}
        view["revenue"] = {
            "month_label": _month_label(revenue.get("month")),
            "net": format_inr(current.get("net")),
            "previous": format_inr(revenue.get("previous_month_net")),
            "completed_count": int(current.get("completed_count") or 0),
            "completed": format_inr(current.get("completed_amount")),
            "no_show_count": int(current.get("no_show_count") or 0),
            "no_show": format_inr(current.get("no_show_amount")),
            "kept": format_inr(current.get("kept_from_cancellations")),
            "kept_count": int(current.get("patient_cancellations") or 0),
            "refunded": format_inr(current.get("refunded")),
            "weekly": [{"label": _short_date(w.get("week_start")), "amount": format_inr(w.get("net")),
                        "height": int(_amount(w.get("net")) * 100 / peak) if peak > 0 else 0}
                       for w in weekly],
            "ahead_count": int(ahead.get("appointments") or 0),
            "ahead": format_inr(ahead.get("amount")),
        }
    no_show = metrics.get("no_show")
    if isinstance(no_show, dict):
        view["no_show"] = no_show
    if isinstance(metrics.get("outcomes_to_record"), int):
        view["outcomes_to_record"] = metrics["outcomes_to_record"]
    cancellations = metrics.get("cancellations_30d")
    if isinstance(cancellations, dict):
        view["cancellations"] = {**cancellations, "refunded": format_inr(cancellations.get("refunded"))}
    utilisation = metrics.get("utilisation")
    if isinstance(utilisation, dict) and isinstance(utilisation.get("this_week"), dict):
        view["utilisation"] = utilisation
    demand = metrics.get("waitlist_demand")
    if isinstance(demand, dict):
        busiest = demand.get("busiest") or None
        view["waitlist_demand"] = {**demand, "busiest_label": _label(busiest["slot_time"]) if busiest else None}
    return view


def today_strip(slots):
    """One block per slot for today's timeline: free, partly booked, full or blocked."""
    blocks = []
    for slot in slots if isinstance(slots, list) else []:
        if not isinstance(slot, dict) or str(slot.get("status", "")).upper() == "INACTIVE":
            continue
        moment = _when(slot.get("slotTime"))
        if not moment:
            continue
        capacity = max(1, int(slot.get("capacity") or 1))
        booked = int(slot.get("bookedCount") or 0)
        status = str(slot.get("status", "")).upper()
        if slot.get("isBlackout") is True or status in {"BLACKOUT", "SLOT_CANCELLED_BY_DOCTOR", "CANCELLED",
                                                         "CANCELLING"}:
            state, note = "blocked", "Blocked"
        elif booked >= capacity:
            state, note = "full", f"{booked}/{capacity} booked"
        elif booked:
            state, note = "partial", f"{booked}/{capacity} booked"
        else:
            state, note = "free", "Free"
        blocks.append({"time": moment.strftime("%H:%M"), "state": state, "note": note})
    return sorted(blocks, key=lambda b: b["time"])


def _month_label(value):
    try:
        return datetime.strptime(str(value), "%Y-%m").strftime("%B %Y")
    except (TypeError, ValueError):
        return "This month"


def _short_date(value):
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").strftime("%d %b")
    except (TypeError, ValueError):
        return ""
