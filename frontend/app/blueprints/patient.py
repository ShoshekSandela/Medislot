from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import uuid

from flask import (
    Blueprint, current_app, flash, redirect, render_template, request, session, url_for
)

from ..api_client import APIError, get, patch, post, put, delete
from .. import dashboard_metrics
from ..auth import clear_session, login_session, patient_required

bp = Blueprint("patient", __name__, url_prefix="/patient")

# Business rules mirrored from the backend (the API remains the authority).
MAX_RESCHEDULES_PER_APPOINTMENT = 2
MAX_ACTIVE_APPOINTMENTS = 3
# Mirrors the backend weekly rule: at most 3 appointments per doctor per Mon-Sun week.
MAX_APPOINTMENTS_PER_DOCTOR_PER_WEEK = 3


@bp.context_processor
def _booking_rules():
    return {
        "max_reschedules": MAX_RESCHEDULES_PER_APPOINTMENT,
        "max_active_appointments": MAX_ACTIVE_APPOINTMENTS,
    }


def _specialisation_names(value):
    """Return "Ophthalmology, Cardiology" from a string, list of names or list of dicts."""
    if not value:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        value = [value]
    names = []
    for item in value if isinstance(value, (list, tuple)) else [value]:
        if isinstance(item, dict):
            name = item.get("specialisation_name") or item.get("name")
        else:
            name = item
        if name and str(name) not in names:
            names.append(str(name))
    return ", ".join(names)


def _my_slot_states():
    """Slot ids the signed-in patient has booked or is waitlisted for."""
    booked, waitlisted = set(), set()
    try:
        result = get("/patients/appointments")
        rows = result.get("appointments", result) if isinstance(result, dict) else result
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and str(row.get("status") or "").upper() in {"CONFIRMED", "BOOKED"}:
                if row.get("slot_id"):
                    booked.add(str(row["slot_id"]))
    except APIError:
        pass
    try:
        result = get("/patients/me/waitlists")
        rows = result.get("waitlists", []) if isinstance(result, dict) else []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and str(row.get("status") or "").upper() in {"WAITING", "OFFERED"}:
                if row.get("slotId"):
                    waitlisted.add(str(row["slotId"]))
    except APIError:
        pass
    return booked, waitlisted


def _reschedule_count(booking):
    try:
        return int((booking or {}).get("reschedule_count") or 0)
    except (TypeError, ValueError):
        return 0


def _today_ist():
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def _reschedule_allowed(booking, cutoff_hours=6):
    """Return True only when the appointment starts strictly beyond the cutoff."""
    value = (booking or {}).get("start_at_ist") or (booking or {}).get("startAt")
    if not value:
        return False
    try:
        if isinstance(value, datetime):
            start = value
        else:
            start = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        ist = ZoneInfo("Asia/Kolkata")
        if start.tzinfo is None:
            start = start.replace(tzinfo=ist)
        else:
            start = start.astimezone(ist)
        return start > datetime.now(ist) + timedelta(hours=cutoff_hours)
    except (TypeError, ValueError):
        return False


def _safe_profile():
    try:
        data = get("/patients")
        return data.get("patient", data) if isinstance(data, dict) else {}
    except APIError as exc:
        flash(exc.message, "error")
        return {}


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not email or not password:
            flash("Enter your email and password.", "error")
        else:
            try:
                payload = post("/auth/login", {"email": email, "password": password}, auth=False)
                if payload.get("role") != "patient":
                    flash("This is not a patient account. Please use the correct login.", "error")
                else:
                    login_session(payload)
                    profile = _safe_profile()
                    session["patient_name"] = (profile.get("first_name", "") + " " + (profile.get("last_name") or "")).strip() or "Patient"
                    return redirect(url_for("patient.dashboard"))
            except APIError as exc:
                message = exc.message or "Unable to sign in."
                if exc.status == 401 and any(term in message.lower() for term in ("not found", "does not exist", "invalid email", "user not found")):
                    message = "Patient account not found. Create a patient account to continue."
                flash(message, "error")
    return render_template("patient_login.html")


@bp.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        form = request.form
        date_of_birth = form.get("date_of_birth") or None
        if date_of_birth:
            try:
                parsed_dob = date.fromisoformat(date_of_birth)
            except (TypeError, ValueError):
                flash("Enter a valid date of birth.", "error")
                return render_template(
                    "patient_register.html", today=_today_ist().isoformat()
                )
            if parsed_dob > _today_ist():
                flash("Date of birth cannot be in the future.", "error")
                return render_template(
                    "patient_register.html", today=_today_ist().isoformat()
                )

        body = {
            "role": "patient",
            "first_name": form.get("first_name", "").strip(),
            "last_name": form.get("last_name", "").strip(),
            "email": form.get("email", "").strip().lower(),
            "password": form.get("password", ""),
            "phone": form.get("phone", "").strip() or None,
            "date_of_birth": date_of_birth,
            "gender": form.get("gender") or None,
        }
        try:
            post("/auth/register", body, auth=False)
            flash("Patient account created. Please sign in.", "success")
            return redirect(url_for("patient.login"))
        except APIError as exc:
            flash(exc.message, "error")
    return render_template("patient_register.html", today=_today_ist().isoformat())


def _overview_cards():
    """Overview metric cards. Each source is optional: a failed call hides its card only."""
    def rows(path, key):
        try:
            result = get(path)
        except APIError:
            return None
        data = result.get(key, result) if isinstance(result, dict) else result
        return data if isinstance(data, list) else None

    try:
        return dashboard_metrics.patient_overview(
            rows("/patients/appointments", "appointments"),
            rows("/appointments/refunds", "refunds"),
            rows("/patients/me/waitlists", "waitlists"),
            datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None),
            max_active=MAX_ACTIVE_APPOINTMENTS,
            max_per_doctor_week=MAX_APPOINTMENTS_PER_DOCTOR_PER_WEEK,
            max_reschedules=MAX_RESCHEDULES_PER_APPOINTMENT,
        )
    except Exception:  # metrics must never break the overview page
        current_app.logger.exception("Patient overview metrics failed")
        return None


@bp.get("/dashboard")
@patient_required
def dashboard():
    """Show the patient profile and the first page of active doctors."""
    profile = _safe_profile()
    doctors = None
    try:
        # Load the first page for the overview and the full capped directory
        # for dynamic search-filter options (the API caps page_size at 100).
        doctors = get("/doctors", params={"page": 1, "page_size": 10})
        directory = get("/doctors", params={"page": 1, "page_size": 100})
    except APIError as exc:
        flash(exc.message, "error")
        directory = doctors or {"doctors": [], "pagination": {"total": 0, "total_pages": 1, "page": 1}}
    return render_template(
        "components/patient_dashboard.html",
        profile=profile, doctors=doctors, directory=directory, today=_today_ist().isoformat(),
        filters={}, selected_doctor=None, availability=None,
        bookings=None, active_page="overview", overview_cards=_overview_cards(),
    )


@bp.post("/profile")
@patient_required
def update_profile():
    fields = ("first_name", "last_name", "phone", "date_of_birth", "gender")
    body = {field: request.form.get(field) or None for field in fields if field in request.form}
    dob = body.get("date_of_birth")
    if dob:
        try:
            parsed_dob = date.fromisoformat(dob)
        except (TypeError, ValueError):
            flash("Enter a valid date of birth.", "error")
            return redirect(url_for("patient.dashboard") + "#profile")
        if parsed_dob > _today_ist():
            flash("Date of birth cannot be in the future.", "error")
            return redirect(url_for("patient.dashboard") + "#profile")
    try:
        put("/patients", body)
        flash("Your profile was updated successfully.", "success")
    except APIError as exc:
        flash(exc.message, "error")
    return redirect(url_for("patient.dashboard") + "#profile")


@bp.get("/doctors")
@patient_required
def search_doctors():
    filters = {key: request.args.get(key, "").strip() for key in ("name", "hospital", "specialisation", "city")}
    params = {key: value for key, value in filters.items() if value}
    params["page"] = request.args.get("page", "1")
    params["page_size"] = request.args.get("page_size", "10")
    try:
        result = get("/doctors", params=params)
        try:
            directory = get("/doctors", params={"page": 1, "page_size": 100})
        except APIError:
            directory = result
        profile = _safe_profile()
        return render_template(
            "components/patient_dashboard.html", profile=profile,
            doctors=result, directory=directory, filters=filters,
            selected_doctor=None, availability=None, bookings=None,
            active_page="find-doctors", today=_today_ist().isoformat(),
        )
    except APIError as exc:
        flash(exc.message, "error")
        return redirect(url_for("patient.dashboard"))


@bp.get("/doctors/<int:doctor_id>")
@patient_required
def doctor_detail(doctor_id):
    today_ist = _today_ist()
    selected_date = request.args.get("date") or request.args.get("start_date") or today_ist.isoformat()
    try:
        selected_date = date.fromisoformat(selected_date).isoformat()
    except (TypeError, ValueError):
        selected_date = today_ist.isoformat()
    try:
        selected = get(f"/doctors/{doctor_id}")
        availability = get(f"/doctors/{doctor_id}/slots", params={"start_date": selected_date, "end_date": selected_date})
        profile = _safe_profile()

        # Enrich API slots for the patient-facing display. Slot timing is
        # generated from consultation duration without an additional buffer.
        consultation_types = selected.get("consultation_types") or []
        type_by_id = {
            str(item.get("consultation_type_id")): item
            for item in consultation_types
        }
        display_slots = []
        my_booked_slots, my_waitlisted_slots = _my_slot_states()
        raw_slots = availability.get("slots", []) if isinstance(availability, dict) else []
        for slot in raw_slots:
            slot = dict(slot)
            raw_time = str(slot.get("slotTime") or "")
            try:
                parsed_time = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
                if parsed_time.tzinfo is None:
                    parsed_time = parsed_time.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
                parsed_time = parsed_time.astimezone(ZoneInfo("Asia/Kolkata"))
                slot["display_date"] = parsed_time.strftime("%d %b %Y")
                slot["display_time"] = parsed_time.strftime("%I:%M %p").lstrip("0")
            except (TypeError, ValueError):
                slot["display_date"] = raw_time[:10] or "Date unavailable"
                slot["display_time"] = raw_time[11:16] or "Time unavailable"

            consultation_type_id = (
                slot.get("consultationTypeId")
                or slot.get("consultation_type_id")
                or slot.get("consultationTypeID")
            )
            slot["consultationTypeId"] = (
                str(consultation_type_id) if consultation_type_id is not None else ""
            )
            consultation = type_by_id.get(str(consultation_type_id), {})
            slot["consultation_type_name"] = consultation.get("type_name", "Consultation")
            slot["duration_minutes"] = (
                slot.get("duration_minutes") or consultation.get("duration_minutes")
            )

            # Normalize the public slots API response before rendering. Older
            # responses (and test/stub responses) may omit capacity even when
            # freeSeats is present. Prefer the slot's capacity, then the
            # consultation type's configured capacity, and finally the known
            # free-seat count as a safe display fallback.
            try:
                free_seats = int(slot.get("freeSeats", slot.get("free_seats", 0)) or 0)
            except (TypeError, ValueError):
                free_seats = 0
            try:
                capacity = int(
                    slot.get("capacity")
                    or consultation.get("capacity")
                    or free_seats
                    or 1
                )
            except (TypeError, ValueError):
                capacity = max(free_seats, 1)

            slot["freeSeats"] = max(0, free_seats)
            slot["capacity"] = max(1, capacity)

            status = str(slot.get("status") or "UNAVAILABLE").upper()
            # Normalize all known full-capacity responses to one status. The
            # public slots API may use BOOKED while older responses use FULL.
            full_statuses = {
                "FULL", "FULL_BOOKED", "FULLY_BOOKED", "BOOKED",
                "SLOT_FULL", "SOLD_OUT", "FULL_CAPACITY",
            }
            if status in full_statuses or slot["freeSeats"] <= 0:
                status = "BOOKED"
            slot["status"] = status
            bookable_statuses = {"AVAILABLE", "OPEN", "PARTIALLY_BOOKED"}
            has_booking_identity = bool(slot.get("slotId") and slot.get("slotTime"))
            forced_waitlist_slot = (request.args.get("waitlist_slot") or "").strip()
            slot["force_waitlist"] = bool(
                forced_waitlist_slot
                and str(slot.get("slotId") or "") == forced_waitlist_slot
            )
            # Respect an explicit backend decision. Only infer canBook for
            # older API responses where the field is absent.
            if "canBook" not in slot:
                slot["canBook"] = (
                    status in bookable_statuses
                    and slot["freeSeats"] > 0
                    and has_booking_identity
                )
            else:
                slot["canBook"] = bool(slot["canBook"]) and has_booking_identity

            slot["idempotency_key"] = str(uuid.uuid4())
            slot["booked_by_me"] = str(slot.get("slotId") or "") in my_booked_slots
            slot["waitlisted_by_me"] = str(slot.get("slotId") or "") in my_waitlisted_slots
            if slot["booked_by_me"] or slot["waitlisted_by_me"]:
                slot["force_waitlist"] = False
            display_slots.append(slot)
        try:
            directory = get("/doctors", params={"page": 1, "page_size": 100})
        except APIError:
            directory = {"doctors": [], "pagination": {"total": 0, "total_pages": 1, "page": 1}}
        return render_template(
            "components/patient_dashboard.html", profile=profile,
            doctors=None, directory=directory, filters={},
            selected_doctor=selected, availability=availability,
            display_slots=display_slots,
            bookings=None, active_page="doctor-detail", today=today_ist.isoformat(),
            selected_date=selected_date,
        )
    except APIError as exc:
        flash(exc.message, "error")
        return redirect(url_for("patient.dashboard"))


@bp.post("/book")
@patient_required
def book_slot():
    try:
        doctor_id = int(request.form.get("doctor_id", ""))
    except (TypeError, ValueError):
        flash("The selected doctor is invalid.", "error")
        return redirect(url_for("patient.search_doctors"))

    slot_time = (request.form.get("slot_time") or "").strip()
    slot_id = (request.form.get("slot_id") or "").strip()
    idempotency_key = (request.form.get("idempotency_key") or "").strip()
    selected_date = (request.form.get("date") or slot_time[:10]).strip()

    if not slot_time or not slot_id or not idempotency_key:
        flash("The selected slot details are incomplete. Please refresh the slots and try again.", "error")
        return redirect(url_for("patient.doctor_detail", doctor_id=doctor_id, date=selected_date))

    try:
        result = post(
            "/appointments",
            {"doctor_id": doctor_id, "slot_time": slot_time, "slot_id": slot_id},
            headers={"Idempotency-Key": idempotency_key},
        )
        appointment = result.get("appointment", {}) if isinstance(result, dict) else {}
        flash(
            f"Appointment booked successfully. Booking ID: {appointment.get('appointment_id', 'confirmed')}.",
            "success",
        )
    except APIError as exc:
        message = (exc.message or "").lower()
        # HTTP 409/410 can represent several conflicts (overlap, idempotency,
        # invalid state, expired resource, etc.). Only classify this as a
        # waitlist-eligible full slot when the API message explicitly identifies
        # exhausted slot capacity.
        full_slot_indicators = (
            "slot is full",
            "slot full",
            "no seats available",
            "no available seats",
            "capacity reached",
            "capacity is full",
            "fully booked",
            "appointment slot is full",
            "all seats are booked",
        )
        slot_is_full = any(term in message for term in full_slot_indicators)
        if slot_is_full and slot_id:
            # Do not flash a global warning here. The doctor page fetches fresh
            # availability; its per-slot UI will show Join waitlist only if the
            # slot is still full. If another process has freed the seat already,
            # the refreshed page will correctly show Book this slot without a
            # stale "just taken" toast.
            return redirect(url_for(
                "patient.doctor_detail",
                doctor_id=doctor_id,
                date=selected_date,
                waitlist_slot=slot_id,
            ))
        flash(exc.message, "error")

    return redirect(url_for("patient.doctor_detail", doctor_id=doctor_id, date=selected_date))


@bp.post("/booking-history/<int:appointment_id>/cancel")
@patient_required
def cancel_booking(appointment_id):
    doctor_redirect = None
    try:
        result = post(f"/appointments/{appointment_id}/cancel", {})
        cancellation = result.get("cancellation", {}) if isinstance(result, dict) else {}
        flash(
            f"Appointment cancelled. Refund recorded: ₹{cancellation.get('refund_amount', '0.00')} "
            f"({cancellation.get('refund_percentage', '0')}% of the consultation fee).",
            "success",
        )
        # Return the patient to the same doctor's slot list so the released
        # seat is immediately visible after cancellation.
        try:
            detail_result = get(f"/appointments/{appointment_id}")
            appointment = detail_result.get("appointment", {}) if isinstance(detail_result, dict) else {}
            doctor_id = appointment.get("doctor_id")
            slot_date = str(appointment.get("start_at_ist") or "")[:10]
            if doctor_id and slot_date:
                doctor_redirect = url_for(
                    "patient.doctor_detail", doctor_id=int(doctor_id), date=slot_date
                )
        except APIError:
            # Cancellation already succeeded; booking history is a safe fallback.
            doctor_redirect = None
    except APIError as exc:
        flash(exc.message, "error")
    if doctor_redirect:
        return redirect(doctor_redirect)
    return redirect(url_for("patient.booking_history") + "#booking-history")


@bp.get("/booking-history")
@patient_required
def booking_history():
    profile = _safe_profile()
    try:
        result = get("/patients/appointments")
        bookings = result.get("appointments", result) if isinstance(result, dict) else result
        if not isinstance(bookings, list):
            bookings = []
    except APIError as exc:
        flash(exc.message, "error")
        bookings = None
    refund_by_appointment = {}
    try:
        refund_result = get("/appointments/refunds")
        refund_rows = refund_result.get("refunds", []) if isinstance(refund_result, dict) else []
        if isinstance(refund_rows, list):
            refund_by_appointment = {
                str(item.get("appointment_id")): item
                for item in refund_rows
                if isinstance(item, dict)
            }
    except APIError:
        # Booking history remains available even if refund history cannot be loaded.
        refund_by_appointment = {}
    try:
        directory = get("/doctors", params={"page": 1, "page_size": 100})
    except APIError:
        directory = {"doctors": [], "pagination": {"total": 0, "total_pages": 1, "page": 1}}

    # The sidebar uses in-page navigation. When a patient opens booking history
    # and then selects Find doctors, the same template must already contain
    # doctor cards instead of an empty search-results placeholder.
    try:
        doctors = get("/doctors", params={"page": 1, "page_size": 10})
    except APIError:
        doctors = directory

    # Use a fresh signed URL for each doctor represented in booking history.
    # Cache the profile lookup so multiple appointments with the same doctor
    # do not trigger repeated API calls.
    directory_doctors = directory.get("doctors", []) if isinstance(directory, dict) else []
    photo_by_doctor = {
        str(item.get("doctor_id")): item.get("profile_photo_display_url")
        for item in directory_doctors
        if isinstance(item, dict)
        and item.get("doctor_id") is not None
        and item.get("profile_photo_display_url")
    }
    doctor_profile_cache = {}
    if isinstance(bookings, list):
        for booking in bookings:
            if not isinstance(booking, dict):
                continue
            booking["reschedule_allowed"] = _reschedule_allowed(booking)
            doctor_id = booking.get("doctor_id") or booking.get("doctorId")
            doctor_key = str(doctor_id) if doctor_id is not None else ""
            # Always prefer the doctor-detail endpoint: it creates a fresh
            # S3 presigned URL. Appointment and directory payloads can contain
            # an older URL that has already expired.
            if doctor_key and doctor_key not in doctor_profile_cache:
                try:
                    doctor_profile = get(f"/doctors/{int(doctor_key)}")
                    if isinstance(doctor_profile, dict):
                        doctor_profile = (
                            doctor_profile.get("doctor")
                            or doctor_profile.get("profile")
                            or doctor_profile
                        )
                    doctor_profile_cache[doctor_key] = (
                        doctor_profile.get("profile_photo_display_url")
                        if isinstance(doctor_profile, dict) else None
                    )
                except (APIError, TypeError, ValueError):
                    doctor_profile_cache[doctor_key] = None

            photo_url = (
                doctor_profile_cache.get(doctor_key)
                or photo_by_doctor.get(doctor_key)
                or booking.get("profile_photo_display_url")
            )
            booking["profile_photo_display_url"] = photo_url

    return render_template(
        "components/patient_dashboard.html", profile=profile,
        doctors=doctors, directory=directory, filters={},
        selected_doctor=None, availability=None, bookings=bookings,
        refund_by_appointment=refund_by_appointment,
        active_page="booking-history", today=_today_ist().isoformat(),
    )


@bp.get("/waitlists")
@patient_required
def waitlists():
    """Show the signed-in patient's active waitlists and live hold offers."""
    profile = _safe_profile()
    rows = []
    try:
        result = get("/patients/me/waitlists")
        rows = result.get("waitlists", []) if isinstance(result, dict) else []
        if not isinstance(rows, list):
            rows = []
    except APIError as exc:
        flash(exc.message, "error")

    doctor_cache = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        doctor_id = str(row.get("doctorId") or "")
        if doctor_id and doctor_id not in doctor_cache:
            try:
                doctor_data = get(f"/doctors/{int(doctor_id)}")
                if isinstance(doctor_data, dict):
                    doctor_data = doctor_data.get("doctor") or doctor_data.get("profile") or doctor_data
                doctor_cache[doctor_id] = doctor_data if isinstance(doctor_data, dict) else {}
            except (APIError, TypeError, ValueError):
                doctor_cache[doctor_id] = {}
        doctor = doctor_cache.get(doctor_id, {})
        doctor_name = " ".join(
            part for part in (doctor.get("first_name"), doctor.get("last_name")) if part
        )
        row["doctor_name"] = doctor_name or (f"Doctor #{doctor_id}" if doctor_id else "Doctor details unavailable")
        row["specialisations_display"] = _specialisation_names(
            doctor.get("specialisations") or doctor.get("specialisation_name")
        )
        try:
            slot_dt = datetime.fromisoformat(str(row.get("slotTime", "")).replace("Z", "+00:00"))
            if slot_dt.tzinfo is None:
                slot_dt = slot_dt.replace(tzinfo=ZoneInfo("UTC"))
            slot_dt = slot_dt.astimezone(ZoneInfo("Asia/Kolkata"))
            row["slot_display"] = slot_dt.strftime("%d %b %Y, %I:%M %p")
        except (TypeError, ValueError):
            row["slot_display"] = str(row.get("slotTime") or "Time unavailable")
        try:
            expires = row.get("expires_at")
            row["expires_display"] = datetime.fromtimestamp(int(expires), ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y, %I:%M %p IST") if expires else None
        except (TypeError, ValueError, OSError):
            row["expires_display"] = None

    try:
        directory = get("/doctors", params={"page": 1, "page_size": 100})
    except APIError:
        directory = {"doctors": [], "pagination": {"total": 0, "total_pages": 1, "page": 1}}
    return render_template(
        "components/patient_dashboard.html", profile=profile, doctors=None,
        directory=directory, filters={}, selected_doctor=None, availability=None,
        bookings=None, waitlists=rows, active_page="waitlists",
        today=_today_ist().isoformat(),
    )


@bp.post("/waitlists/join")
@patient_required
def join_waitlist():
    slot_id = (request.form.get("slot_id") or "").strip()
    doctor_id = request.form.get("doctor_id", "").strip()
    selected_date = request.form.get("date") or _today_ist().isoformat()
    if not slot_id:
        flash("The selected slot is missing. Refresh the doctor's slots and try again.", "error")
    else:
        try:
            post("/waitlist", {"slot_id": slot_id})
            flash("You joined the waitlist. We will notify you if a seat becomes available.", "success")
        except APIError as exc:
            flash(exc.message, "error")
    if doctor_id.isdigit():
        return redirect(url_for("patient.doctor_detail", doctor_id=int(doctor_id), date=selected_date))
    return redirect(url_for("patient.waitlists"))


@bp.post("/waitlists/leave")
@patient_required
def leave_waitlist():
    slot_id = (request.form.get("slot_id") or "").strip()
    try:
        delete("/waitlist", {"slot_id": slot_id})
        flash("You left the waitlist.", "success")
    except APIError as exc:
        flash(exc.message, "error")
    return redirect(url_for("patient.waitlists"))


@bp.post("/waitlists/offers/<offer_id>/accept")
@patient_required
def accept_waitlist_offer(offer_id):
    try:
        result = post(f"/waitlist-offers/{offer_id}/accept", {})
        payload = result.get("result", {}) if isinstance(result, dict) else {}
        flash(
            f"Waitlist offer accepted. Appointment reference: {payload.get('appointment_id', 'confirmed')}.",
            "success",
        )
    except APIError as exc:
        flash(exc.message, "error")
    return redirect(url_for("patient.waitlists"))


@bp.get("/reschedule/<int:appointment_id>")
@patient_required
def reschedule_form(appointment_id):
    selected_date = request.args.get("date") or _today_ist().isoformat()
    try:
        selected_date = date.fromisoformat(selected_date).isoformat()
    except (TypeError, ValueError):
        selected_date = _today_ist().isoformat()
    try:
        detail_result = get(f"/appointments/{appointment_id}")
        booking = detail_result.get("appointment", {}) if isinstance(detail_result, dict) else {}
        if not _reschedule_allowed(booking):
            flash(
                "Rescheduling is allowed only more than 6 hours before your appointment.",
                "error",
            )
            return redirect(url_for("patient.booking_history") + "#booking-history")
        if _reschedule_count(booking) >= MAX_RESCHEDULES_PER_APPOINTMENT:
            flash(
                f"This appointment has already been rescheduled {MAX_RESCHEDULES_PER_APPOINTMENT} times, "
                "which is the maximum allowed. Please cancel it and book a new appointment instead.",
                "error",
            )
            return redirect(url_for("patient.booking_history") + "#booking-history")
        doctor_id = int(booking.get("doctor_id") or booking.get("doctorId"))
        availability = get(
            f"/doctors/{doctor_id}/slots",
            params={"start_date": selected_date, "end_date": selected_date},
        )
        raw_slots = availability.get("slots", []) if isinstance(availability, dict) else []
        consultation_id = str(booking.get("consultation_type_id") or booking.get("consultationTypeId") or "")
        target_slots = []
        for slot in raw_slots:
            slot = dict(slot)
            slot_type = str(slot.get("consultationTypeId") or slot.get("consultation_type_id") or "")
            status = str(slot.get("status") or "").upper()
            try:
                free = int(slot.get("freeSeats", slot.get("free_seats", 0)) or 0)
            except (TypeError, ValueError):
                free = 0
            slot_time = str(slot.get("slotTime") or "")
            if not slot_time or slot_type != consultation_id or free <= 0 or status not in {"AVAILABLE", "OPEN", "PARTIALLY_BOOKED"}:
                continue
            if str(slot.get("slotId") or "") == str(booking.get("slot_id") or ""):
                continue
            try:
                parsed = datetime.fromisoformat(slot_time.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=ZoneInfo("UTC"))
                parsed = parsed.astimezone(ZoneInfo("Asia/Kolkata"))
                slot["display_time"] = parsed.strftime("%I:%M %p").lstrip("0")
            except ValueError:
                slot["display_time"] = slot_time
            target_slots.append(slot)
        profile = _safe_profile()
        try:
            directory = get("/doctors", params={"page": 1, "page_size": 100})
        except APIError:
            directory = {"doctors": [], "pagination": {"total": 0, "total_pages": 1, "page": 1}}
        return render_template(
            "components/patient_dashboard.html", profile=profile, doctors=None,
            directory=directory, filters={}, selected_doctor=None, availability=None,
            bookings=None, reschedule_booking=booking, target_slots=target_slots,
            reschedule_date=selected_date, reschedule_error=None,
            active_page="reschedule", today=_today_ist().isoformat(),
        )
    except (APIError, TypeError, ValueError) as exc:
        message = exc.message if isinstance(exc, APIError) else "Appointment details are incomplete."
        flash(message, "error")
        return redirect(url_for("patient.booking_history") + "#booking-history")


@bp.post("/reschedule/<int:appointment_id>")
@patient_required
def submit_reschedule(appointment_id):
    target_slot_time = (request.form.get("target_slot_time") or "").strip()
    if not target_slot_time:
        flash("Choose an available target slot.", "error")
        return redirect(url_for("patient.reschedule_form", appointment_id=appointment_id))
    try:
        result = patch(f"/appointments/{appointment_id}", {"target_slot_time": target_slot_time})
        flash(
            "Reschedule is in progress. Your appointment will show the Rescheduled label after the update is completed.",
            "info",
        )
    except APIError as exc:
        flash(exc.message, "error")
    return redirect(url_for("patient.booking_history") + "#booking-history")


@bp.post("/logout")
def logout():
    try:
        if session.get("refreshToken"):
            post("/auth/logout", {"refreshToken": session.get("refreshToken")}, auth=False)
    except APIError:
        pass
    clear_session()
    flash("You have been signed out.", "success")
    return redirect(url_for("patient.login"))


@bp.post("/deactivate")
@patient_required
def deactivate_account():
    from ..api_client import delete
    try:
        delete("/patients")
        clear_session()
        flash("Your patient account has been deactivated.", "success")
        return redirect(url_for("patient.login"))
    except APIError as exc:
        flash(exc.message, "error")
        return redirect(url_for("patient.dashboard"))
