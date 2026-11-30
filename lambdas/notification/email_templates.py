"""Formal, plain-language email content for MediSlot notifications.

Pure functions only (no AWS or database access) so every template can be unit
tested. ``build_email`` returns ``(subject, text_body, html_body)``.
"""

from datetime import datetime
from decimal import Decimal, InvalidOperation
from html import escape

BRAND = "MediSlot"
ACCENT = "#0f766e"


# ---------------------------------------------------------------------------
# Value formatting
# ---------------------------------------------------------------------------

def _parse_datetime(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    text = str(value).strip()
    # Slot ids look like "2#4#3#2026-12-21T11:00:00+05:30"; keep the time part.
    if "#" in text:
        text = text.rsplit("#", 1)[-1]
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return parsed.replace(tzinfo=None)  # values are already IST wall-clock time


def format_date(value):
    parsed = _parse_datetime(value)
    return parsed.strftime("%A, %d %B %Y") if parsed else None


def format_time(value):
    parsed = _parse_datetime(value)
    return parsed.strftime("%I:%M %p").lstrip("0") if parsed else None


def format_time_range(start, end):
    start_text = format_time(start)
    end_text = format_time(end)
    if start_text and end_text:
        return f"{start_text} to {end_text} (IST)"
    if start_text:
        return f"{start_text} (IST)"
    return None


def format_epoch_ist(epoch):
    """Format an epoch-seconds timestamp as IST date and time."""
    from datetime import timedelta, timezone
    try:
        moment = datetime.fromtimestamp(int(epoch), tz=timezone(timedelta(hours=5, minutes=30)))
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return moment.strftime("%d %B %Y, ") + moment.strftime("%I:%M %p").lstrip("0") + " (IST)"


def format_money(value):
    if value is None or value == "":
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return f"INR {amount:,.2f}"


def _full_name(first, last):
    return " ".join(part for part in [str(first or "").strip(), str(last or "").strip()] if part)


def _doctor_name(summary):
    name = _full_name(summary.get("doctor_first_name"), summary.get("doctor_last_name"))
    return f"Dr. {name}" if name else "your doctor"


def _patient_name(summary):
    return _full_name(summary.get("patient_first_name"), summary.get("patient_last_name")) or "the patient"


def _hospital(summary):
    name = summary.get("hospital_name")
    if not name:
        return None
    if summary.get("branch_name"):
        name = f"{name} – {summary['branch_name']}"
    if summary.get("city"):
        name = f"{name}, {summary['city']}"
    return name


def _consultation(summary):
    kind = summary.get("consultation_type")
    minutes = summary.get("duration_minutes")
    if kind and minutes and str(minutes) not in str(kind):
        return f"{kind} ({minutes} minutes)"
    return kind or (f"{minutes} minutes" if minutes else None)


# ---------------------------------------------------------------------------
# Event wording
# ---------------------------------------------------------------------------

def _cancelled_by(detail):
    kind = str(detail.get("cancellation_type") or "").upper()
    status = str(detail.get("status") or "").upper()
    if kind == "DOCTOR" or status == "CANCELLED_BY_DOCTOR":
        return "DOCTOR"
    if kind == "PATIENT" or status == "CANCELLED_BY_PATIENT":
        return "PATIENT"
    return None


def _message(role, event_type, detail, summary):
    """Return (subject, heading, paragraphs) for one recipient."""
    doctor = _doctor_name(summary)
    patient = _patient_name(summary)
    date_text = format_date(summary.get("start_at_ist")) or "the scheduled date"
    is_patient = role == "patient"

    if event_type == "AppointmentBooked":
        if is_patient:
            return ("Appointment Confirmed", "Your appointment is confirmed",
                    [f"Your appointment with {doctor} has been confirmed. The details are given below.",
                     "Please arrive at the hospital at least 10 minutes before your appointment time."])
        return ("New Appointment Booked", "New appointment booked",
                [f"A new appointment has been booked with you by {patient}. The details are given below."])

    if event_type == "AppointmentRescheduled":
        if is_patient:
            return ("Appointment Rescheduled", "Your appointment has been rescheduled",
                    [f"Your appointment with {doctor} has been moved to a new time. The updated details are given below.",
                     "Please note that an appointment can be rescheduled a maximum of two times."])
        return ("Appointment Rescheduled", "Appointment rescheduled",
                [f"The appointment with {patient} has been moved to a new time. The updated details are given below."])

    if event_type == "AppointmentCancelled":
        by = _cancelled_by(detail)
        if is_patient:
            reason = (" by the doctor" if by == "DOCTOR" else " at your request" if by == "PATIENT" else "")
            lines = [f"Your appointment with {doctor} on {date_text} has been cancelled{reason}."]
            if by == "DOCTOR":
                lines.append("We apologise for the inconvenience. You may book another available slot on MediSlot.")
            return ("Appointment Cancelled", "Your appointment has been cancelled", lines)
        reason = " by you" if by == "DOCTOR" else " by the patient" if by == "PATIENT" else ""
        return ("Appointment Cancelled", "Appointment cancelled",
                [f"The appointment with {patient} on {date_text} has been cancelled{reason}."])

    if event_type == "AppointmentCompleted":
        if is_patient:
            return ("Appointment Completed", "Thank you for your visit",
                    [f"Your appointment with {doctor} has been marked as completed. Thank you for choosing MediSlot."])
        return ("Appointment Completed", "Appointment completed",
                [f"The appointment with {patient} has been recorded as completed."])

    if event_type == "AppointmentNoShow":
        if is_patient:
            return ("Missed Appointment", "Your appointment was marked as missed",
                    [f"Our records show that you did not attend your appointment with {doctor} on {date_text}.",
                     "If you believe this is incorrect, please contact the hospital. You may book a new appointment on MediSlot at any time."])
        return ("Appointment Marked as No-Show", "Appointment marked as no-show",
                [f"The appointment with {patient} on {date_text} has been recorded as a no-show."])

    if event_type == "ReminderDue":
        interval = str(detail.get("interval") or "").upper()
        when = "in about 2 hours" if interval == "2H" else "within the next 24 hours"
        if is_patient:
            return ("Appointment Reminder", "Upcoming appointment reminder",
                    [f"This is a reminder that your appointment with {doctor} is scheduled {when}.",
                     "If you can no longer attend, please cancel or reschedule on MediSlot so the slot can be offered to another patient."])
        return ("Appointment Reminder", "Upcoming appointment reminder",
                [f"This is a reminder that your appointment with {patient} is scheduled {when}."])

    if event_type == "WaitlistJoined":
        return ("Added to the Waitlist", "You have joined the waitlist",
                ["You have been added to the waitlist for the slot shown below.",
                 "If a seat becomes available, we will email you and hold it for you for a limited time. "
                 "You will need to sign in to MediSlot and accept the offer before it expires."])

    if event_type == "WaitlistOfferIssued":
        expiry = format_epoch_ist(detail.get("expires_at"))
        lines = ["A seat has become available for the slot you were waitlisted for, and it is being held for you."]
        if expiry:
            lines.append(f"Please sign in to MediSlot and accept the offer before {expiry}. After this time the seat will be offered to the next patient.")
        else:
            lines.append("Please sign in to MediSlot and accept the offer soon. If it is not accepted in time, the seat will be offered to the next patient.")
        return ("A Waitlisted Slot Is Available", "A slot is available for you", lines)

    if event_type == "WaitlistOfferExpired":
        return ("Waitlist Offer Expired", "Your waitlist offer has expired",
                ["The seat that was held for you has been released because the offer was not accepted in time.",
                 "You can join the waitlist again or book another available slot on MediSlot."])

    title = event_type.replace("_", " ")
    return (title, title, ["There is an update to your MediSlot account. Please sign in to view the details."])


def _details(role, event_type, detail, summary):
    """Ordered (label, value) rows; rows without a value are omitted."""
    rows = []
    if summary.get("appointment_id") is not None or detail.get("appointment_id") is not None:
        rows.append(("Booking reference", str(summary.get("appointment_id") or detail.get("appointment_id"))))
    if role == "patient":
        doctor = _doctor_name(summary) if summary.get("doctor_first_name") else None
        if doctor and summary.get("specialisations"):
            doctor = f"{doctor} ({summary['specialisations']})"
        rows.append(("Doctor", doctor))
    else:
        rows.append(("Patient", _patient_name(summary) if summary.get("patient_first_name") else None))
    rows.append(("Hospital", _hospital(summary)))
    rows.append(("Consultation", _consultation(summary)))
    rows.append(("Date", format_date(summary.get("start_at_ist"))))
    rows.append(("Time", format_time_range(summary.get("start_at_ist"), summary.get("end_at_ist"))))
    if event_type == "AppointmentBooked" and role == "patient":
        rows.append(("Consultation fee", format_money(summary.get("consultation_fee"))))
    if event_type == "AppointmentCancelled" and role == "patient":
        refund = format_money(detail.get("refund_amount"))
        if refund and detail.get("refund_percentage") not in (None, ""):
            refund = f"{refund} ({detail['refund_percentage']}% of the fee)"
        rows.append(("Refund", refund))
    return [(label, value) for label, value in rows if value]


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _render_text(greeting, paragraphs, rows):
    lines = [greeting, ""]
    for paragraph in paragraphs:
        lines.extend([paragraph, ""])
    if rows:
        width = max(len(label) for label, _ in rows)
        lines.append("Appointment details")
        lines.append("-" * 19)
        lines.extend(f"{label.ljust(width)} : {value}" for label, value in rows)
        lines.append("")
    lines.extend([
        "Please sign in to MediSlot to view or manage your appointments.",
        "",
        "Regards,",
        "The MediSlot Team",
        "",
        "This is an automated message. Please do not reply to this email.",
    ])
    return "\n".join(lines)


def _render_html(heading, greeting, paragraphs, rows):
    paragraph_html = "".join(
        f'<p style="margin:0 0 14px;font-size:15px;line-height:22px;color:#1f2937;">{escape(p)}</p>'
        for p in paragraphs
    )
    rows_html = ""
    if rows:
        cells = "".join(
            '<tr>'
            f'<td style="padding:9px 12px;border-top:1px solid #e5e7eb;font-size:14px;color:#6b7280;width:38%;vertical-align:top;">{escape(label)}</td>'
            f'<td style="padding:9px 12px;border-top:1px solid #e5e7eb;font-size:14px;color:#111827;font-weight:600;vertical-align:top;">{escape(value)}</td>'
            '</tr>'
            for label, value in rows
        )
        rows_html = (
            '<p style="margin:22px 0 8px;font-size:13px;font-weight:700;letter-spacing:.04em;'
            'text-transform:uppercase;color:#374151;">Appointment details</p>'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;border:1px solid #e5e7eb;border-radius:6px;">'
            f'{cells}</table>'
        )
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(heading)}</title></head>
<body style="margin:0;padding:0;background:#f3f4f6;font-family:Arial,Helvetica,sans-serif;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f4f6;padding:24px 12px;">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;background:#ffffff;border:1px solid #e5e7eb;border-radius:8px;">
<tr><td style="background:{ACCENT};padding:18px 28px;border-radius:8px 8px 0 0;font-size:20px;font-weight:700;color:#ffffff;">{BRAND}</td></tr>
<tr><td style="padding:28px;">
<h1 style="margin:0 0 18px;font-size:20px;line-height:28px;color:#111827;">{escape(heading)}</h1>
<p style="margin:0 0 14px;font-size:15px;line-height:22px;color:#1f2937;">{escape(greeting)}</p>
{paragraph_html}{rows_html}
<p style="margin:22px 0 0;font-size:15px;line-height:22px;color:#1f2937;">Please sign in to MediSlot to view or manage your appointments.</p>
<p style="margin:22px 0 0;font-size:15px;line-height:22px;color:#1f2937;">Regards,<br>The MediSlot Team</p>
</td></tr>
<tr><td style="padding:16px 28px;border-top:1px solid #e5e7eb;font-size:12px;line-height:18px;color:#6b7280;">This is an automated message. Please do not reply to this email.</td></tr>
</table>
</td></tr>
</table>
</body>
</html>"""


def build_email(role, event_type, detail, recipient, summary=None):
    """Return (subject, text_body, html_body) for one recipient."""
    summary = dict(summary or {})
    # Event payload times describe this specific change (e.g. the new time of a
    # reschedule), so they take precedence over the current database row.
    for key in ("start_at_ist", "end_at_ist"):
        if detail.get(key):
            summary[key] = detail[key]
    if not summary.get("start_at_ist") and detail.get("slot_id"):
        summary["start_at_ist"] = detail["slot_id"]
    if not summary.get("start_at_ist") and detail.get("slot_time"):
        summary["start_at_ist"] = detail["slot_time"]

    subject_title, heading, paragraphs = _message(role, event_type, detail, summary)
    rows = _details(role, event_type, detail, summary)

    first = str(recipient.get("first_name") or "").strip()
    last = str(recipient.get("last_name") or "").strip()
    if role == "doctor":
        greeting = f"Dear Dr. {_full_name(first, last)}," if first else "Dear Doctor,"
    else:
        greeting = f"Dear {_full_name(first, last)}," if first else "Dear Patient,"

    date_text = format_date(summary.get("start_at_ist"))
    subject = f"{BRAND}: {subject_title}"
    if date_text and event_type not in {"WaitlistOfferExpired"}:
        subject = f"{subject} – {_parse_datetime(summary['start_at_ist']).strftime('%d %b %Y')}"

    return subject, _render_text(greeting, paragraphs, rows), _render_html(heading, greeting, paragraphs, rows)
