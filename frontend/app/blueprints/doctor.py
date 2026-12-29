from flask import (

    Blueprint, render_template, request, redirect, url_for,

    flash, session, current_app, abort, jsonify

)

from datetime import date, datetime, timedelta, time

from zoneinfo import ZoneInfo

from concurrent.futures import ThreadPoolExecutor

from contextvars import copy_context

from werkzeug.utils import secure_filename



from ..api_client import (

    get, post, put, delete, request as api_request,

    APIError, upload_to_presigned

)

from ..auth import doctor_required, login_session, clear_session
from .. import dashboard_metrics

from ..formatters import *



import re

import io



bp = Blueprint("doctor", __name__, url_prefix="/doctor")



ALLOWED = {

    "image/jpeg": "jpg",

    "image/png": "png",

    "image/webp": "webp"

}




def booked_count_value(value):
    """Safely read current numeric and legacy Map/List slot counters."""
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, dict):
        for key in ("count", "booked", "bookedCount", "booked_count", "total"):
            if key in value:
                return booked_count_value(value[key])
        for key in ("appointments", "bookings", "appointmentIds", "bookingIds"):
            if key in value:
                return booked_count_value(value[key])
        return len(value)
    if isinstance(value, (list, tuple, set)):
        return len(value)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0





def password_errors(p):

    e = []

    if not 12 <= len(p) <= 72:

        e.append("Use 12–72 characters")

    if not re.search(r"[a-z]", p):

        e.append("Add a lowercase letter")

    if not re.search(r"[A-Z]", p):

        e.append("Add an uppercase letter")

    if not re.search(r"\d", p):

        e.append("Add a number")

    if not re.search(r"[^A-Za-z0-9]", p):

        e.append("Add a special character")

    return e





def email_ok(v):

    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v or ""))





def page(title, active, **kw):

    return render_template(

        "doctor_page.html",

        title=title,

        active=active,

        **kw

    )





def safe_call(fn, *a, **k):

    try:

        return fn(*a, **k), None

    except APIError as e:

        if e.status == 401:

            flash("Session expired, please sign in again", "warning")

            abort(401)

        if e.status == 403:

            abort(403)

        flash(e.message, "error")

        return None, e





def clear_schedule_cache():

    """Remove cached schedule data after availability/blackout changes."""

    session.pop("schedule_cache", None)





def generation_message(result, success_message, failure_message):
    """Display the actual slot-generation status returned by Doctor API."""
    if not isinstance(result, dict):
        flash(
            "Availability saved, but slot-generation status was not returned.",
            "warning"
        )
        return

    generation = result.get("slot_generation")
    if not isinstance(generation, dict):
        flash(
            "Availability saved, but slot generation is not confirmed. "
            "Check the Doctor Lambda and Slot Materializer logs.",
            "warning"
        )
        return

    status = str(generation.get("status", "")).lower()
    if status in ("completed", "success", "succeeded"):
        flash(success_message, "success")
    elif status in ("failed", "error"):
        flash(str(generation.get("message") or failure_message), "error")
    else:
        flash(
            "Availability saved, but slot generation is not confirmed. "
            "Check the Slot Materializer logs.",
            "warning"
        )



@bp.route("/login", methods=["GET", "POST"])

def login():

    if request.method == "POST":

        email = request.form.get("email", "").strip().lower()

        password = request.form.get("password", "")



        if not email_ok(email) or not password:

            flash("Enter a valid email and password.", "error")

        else:

            try:

                data = post(

                    "/auth/login",

                    {"email": email, "password": password},

                    auth=False

                )



                if data.get("role") != "doctor":

                    flash(

                        "This is a patient account. Use Patient login.",

                        "error"

                    )

                else:

                    login_session(data)



                    try:

                        p = get("/doctors/profile")

                        session["profile"] = p or {}

                        session["doctor_name"] = (

                            p.get("first_name", "") + " " +

                            p.get("last_name", "")

                        ).strip() or "Doctor"

                        session["profile_status"] = p.get(

                            "profile_status", "—"

                        )

                    except APIError:

                        pass



                    return redirect(url_for("doctor.dashboard"))



            except APIError as e:

                flash(e.message, "error")



    return render_template("auth.html", mode="login")





@bp.route("/register", methods=["GET", "POST"])

def register():

    hospitals = []
    try:
        hospital_result = get("/auth/hospitals", auth=False)
        hospitals = hospital_result if isinstance(hospital_result, list) else []
    except APIError as e:
        flash("Hospital list is temporarily unavailable. You can still register without selecting a hospital.", "warning")

    if request.method == "POST":

        f = request.form

        email = f.get("email", "").strip().lower()

        pw = f.get("password", "")

        errs = password_errors(pw)



        if not email_ok(email):

            errs.append("Enter a valid email")



        if (

            not f.get("first_name", "").strip()

            or len(f.get("first_name", "")) > 100

        ):

            errs.append("First name is required (max 100)")



        if (

            not f.get("registration_number", "").strip()

            or len(f.get("registration_number", "")) > 100

        ):

            errs.append("Registration number is required (max 100)")



        try:

            exp = int(f.get("experience_years") or 0)

            assert 0 <= exp <= 100

        except (ValueError, AssertionError):

            errs.append("Experience must be between 0 and 100")

            exp = 0



        if errs:

            for x in errs:

                flash(x, "error")

        else:

            body = {

                "role": "doctor",

                "email": email,

                "password": pw,

                "first_name": f["first_name"].strip(),

                "last_name": f.get("last_name", "").strip(),

                "registration_number": f["registration_number"].strip(),

                "qualification": f.get("qualification", "").strip() or None,

                "experience_years": exp

            }



            if f.get("hospital_id"):

                body["hospital_id"] = int(f["hospital_id"])



            try:

                post("/auth/register", body, auth=False)

                flash(

                    "Registration submitted. You can sign in when your profile is active.",

                    "success"

                )

                return redirect(url_for("doctor.login"))



            except (APIError, ValueError) as e:

                flash(

                    getattr(e, "message", "Hospital ID must be numeric"),

                    "error"

                )



    return render_template("auth.html", mode="register", hospitals=hospitals)





@bp.post("/logout")

@doctor_required

def logout():

    try:

        post(

            "/auth/logout",

            {"refreshToken": session.get("refreshToken")}

        )

    except APIError:

        pass



    clear_session()

    flash("You have been signed out.", "success")

    return redirect(url_for("landing.index"))





@bp.get("/dashboard")

@doctor_required

def dashboard():

    today = datetime.now(

        ZoneInfo("Asia/Kolkata")

    ).date().isoformat()



    errors = []

    schedule_data = None

    availability_rows = None

    blackout_rows = None



    try:

        schedule_data = get("/doctors/schedule", {"date": today})

    except APIError as e:

        errors.append(e.message)



    try:

        availability_rows = get("/doctors/availability")

    except APIError as e:

        errors.append(e.message)



    try:

        blackout_rows = get("/doctors/blackouts")

    except APIError as e:

        errors.append(e.message)



    slots = (

        schedule_data.get("slots", [])

        if isinstance(schedule_data, dict)

        else []

    )



    appts = (

        schedule_data.get("appointments", [])

        if isinstance(schedule_data, dict)

        else []

    )



    booked = sum(

        booked_count_value(x.get("bookedCount", 0))

        for x in slots

    )



    capacity = sum(

        int(x.get("capacity", 0) or 0)

        for x in slots

    )



    upcoming = sorted(

        [

            a for a in appts

            if a.get("status") in {"BOOKED", "CONFIRMED"}

            and (

                a.get("start_at_ist") or ""

            ) >= datetime.now(

                ZoneInfo("Asia/Kolkata")

            ).strftime("%Y-%m-%d %H:%M:%S")

        ],

        key=lambda x: x.get("start_at_ist", "")

    )



    active_windows = (

        sum(

            1 for a in availability_rows

            if as_bool(a.get("is_active"))

        )

        if isinstance(availability_rows, list)

        else None

    )



    future_blackouts = sorted(

        [

            b for b in (

                blackout_rows

                if isinstance(blackout_rows, list)

                else []

            )

            if (

                b.get("start_at_ist") or ""

            ) >= datetime.now(

                ZoneInfo("Asia/Kolkata")

            ).strftime("%Y-%m-%d %H:%M:%S")

        ],

        key=lambda x: x.get("start_at_ist", "")

    )



    stats = [

        {

            "label": "Slots today",

            "value": len(slots) if schedule_data is not None else "—",

            "note": "Today's generated slots"

        },

        {

            "label": "Booked seats",

            "value": booked if schedule_data is not None else "—",

            "note": "Across today's slots"

        },

        {

            "label": "Free seats",

            "value": capacity - booked if schedule_data is not None else "—",

            "note": "Remaining capacity"

        },

        {

            "label": "Utilisation",

            "value": (

                f"{(booked / capacity * 100):.0f}%"

                if schedule_data is not None and capacity

                else ("0%" if schedule_data is not None else "—")

            ),

            "note": "Booked seats / capacity"

        }

    ]



    # Extra metrics are optional: if the endpoint is unavailable (for example
    # the backend is not deployed yet) the new cards are hidden and nothing
    # else on the overview changes.
    try:
        practice_metrics = dashboard_metrics.doctor_overview(get("/doctors/metrics"))
    except APIError:
        practice_metrics = None
    except Exception:
        current_app.logger.exception("Doctor overview metrics failed")
        practice_metrics = None
    return page(

        "Overview",

        "dashboard",

        stats=stats,
        practice_metrics=practice_metrics,
        today_blocks=dashboard_metrics.today_strip(slots) if schedule_data is not None else [],

        next_patient=upcoming[0] if upcoming else None,

        active_windows=active_windows,

        next_blackout=(

            future_blackouts[0].get("start_at_ist")

            if future_blackouts else None

        ),

        overview_errors=errors

    )





@bp.route("/profile", methods=["GET", "POST"])

@doctor_required

def profile():

    if request.method == "POST":

        f = request.form

        body = {}



        # Always submit the current form values. Session profile data may be stale
        # after another request or an earlier failed save.
        for key in ("first_name", "last_name", "qualification"):
            body[key] = f.get(key, "").strip()



        try:

            experience = int(f.get("experience_years", 0))



            if not 0 <= experience <= 100:

                raise ValueError("Experience must be between 0 and 100")



            body["experience_years"] = experience



            raw_ids = f.getlist("specialisation_ids")

            selected_ids = []



            for value in raw_ids:

                ident = int(value)



                if ident <= 0:

                    raise ValueError("Invalid specialisation selection.")



                selected_ids.append(ident)



            body["specialisation_ids"] = sorted(set(selected_ids))



            if body:

                put("/doctors/profile", body)

                # Reload the persisted profile from RDS instead of keeping the
                # update response/message object in the browser session.
                refreshed_profile = get("/doctors/profile")
                if isinstance(refreshed_profile, dict):
                    session["profile"] = refreshed_profile
                    session["doctor_name"] = (
                        f"{refreshed_profile.get('first_name', '')} "
                        f"{refreshed_profile.get('last_name', '')}"
                    ).strip() or "Doctor"
                    session["profile_status"] = refreshed_profile.get(
                        "profile_status", "—"
                    )

                flash("Profile updated successfully.", "success")



        except ValueError as e:

            flash(str(e) or "Please check the profile details.", "error")



        except APIError as e:

            flash(e.message, "error")



        return redirect(url_for("doctor.profile"))



    profile_data, profile_error = safe_call(

        get,

        "/doctors/profile"

    )



    profile_data = profile_data or {}

    session["profile"] = profile_data



    session["doctor_name"] = (

        (

            profile_data.get("first_name", "") + " " +

            profile_data.get("last_name", "")

        ).strip() or "Doctor"

    )



    session["profile_status"] = profile_data.get(

        "profile_status", "—"

    )



    specialisations, specialisation_error = safe_call(

        get,

        "/doctors/specialisations"

    )



    return page(

        "My profile",

        "profile",

        profile=profile_data,

        specialisations=(

            specialisations

            if isinstance(specialisations, list)

            else []

        ),

        error=profile_error or specialisation_error

    )





@bp.post("/profile/photo")

@doctor_required

def photo():

    f = request.files.get("photo")



    if not f or not f.filename:

        flash("Choose a photo first.", "error")

        return redirect(url_for("doctor.profile"))



    content = f.mimetype



    if content not in ALLOWED:

        flash("Use JPEG, PNG or WebP.", "error")

        return redirect(url_for("doctor.profile"))



    blob = f.read(5 * 1024 * 1024 + 1)



    if len(blob) > 5 * 1024 * 1024:

        flash("Photo must be 5 MB or smaller.", "error")

        return redirect(url_for("doctor.profile"))



    try:

        name = secure_filename(f.filename) or (

            "profile." + ALLOWED[content]

        )



        result = post(

            "/doctors/photo",

            {

                "fileName": name,

                "contentType": content

            }

        )



        upload_to_presigned(

            result["uploadUrl"],

            content,

            blob

        )



        refreshed = get("/doctors/profile")

        session["profile"] = refreshed or {}



        if (

            refreshed

            and refreshed.get("profile_photo_display_url")

        ):

            flash("Profile photo uploaded successfully.", "success")

        else:

            flash(

                "Photo was uploaded, but the display URL is unavailable. "

                "Check the Doctor Lambda S3 read permission and bucket configuration.",

                "warning"

            )



    except (APIError, KeyError) as e:

        flash(

            getattr(e, "message", "Photo upload failed"),

            "error"

        )



    return redirect(url_for("doctor.profile"))





@bp.route("/consultation-types", methods=["GET", "POST"])

@doctor_required

def consultation_types():

    if request.method == "POST":

        f = request.form

        name = f.get("type_name", "").strip()

        # Same rule as the doctor Lambda: case-insensitive, whitespace-normalised.
        camp = " ".join(name.split()).lower() == "health camp session"



        try:

            duration = int(f.get("duration_minutes"))

            fee = float(f.get("consultation_fee"))

            capacity = int(f.get("capacity") or 1)



            if not 1 <= duration <= 120 or not 0 <= fee <= 9000:
                raise ValueError(
                    "Duration must be between 1 and 120 minutes and fee must be between ₹0 and ₹9,000"
                )



            if camp and not (

                duration == 60 and 2 <= capacity <= 10

            ):

                raise ValueError(

                    "Health Camp Session must be 60 minutes with capacity 2–10"

                )



            if not camp and capacity != 1:

                raise ValueError(
                    "Capacity above 1 is only allowed for the type named "
                    "\"Health Camp Session\". Rename the type or set capacity to 1."
                )



            body = {

                "type_name": name,

                "duration_minutes": duration,

                "consultation_fee": fee,

                "capacity": capacity,

                "description": f.get("description", "").strip(),

                "is_active": f.get("is_active") == "on"

            }



            ident = f.get("consultation_type_id")



            if ident:

                put(

                    f"/doctors/consultation-types/{int(ident)}",

                    body

                )

            else:

                post("/doctors/consultation-types", body)



            flash("Consultation type saved.", "success")

            return redirect(url_for("doctor.consultation_types"))



        except (ValueError, APIError) as e:

            flash(

                getattr(e, "message", str(e)),

                "error"

            )



    data, err = safe_call(

        get,

        "/doctors/consultation-types"

    )



    return page(

        "Consultation types",

        "types",

        types=data if isinstance(data, list) else [],

        error=err

    )





@bp.post("/consultation-types/<int:ident>/deactivate")

@doctor_required

def deactivate_type(ident):

    try:

        delete(f"/doctors/consultation-types/{ident}")

        flash("Consultation type deactivated.", "success")



    except APIError as e:

        flash(e.message, "error")



    return redirect(url_for("doctor.consultation_types"))





@bp.route("/availability", methods=["GET", "POST"])

@doctor_required

def availability():

    if request.method == "POST":

        f = request.form

        ident = f.get("availability_id")



        try:

            body = {

                "consultation_type_id": int(

                    f.get("consultation_type_id")

                ),

                "day_of_week": int(f.get("day_of_week")),

                "start_time": normalise_time_seconds(

                    f.get("start_time")

                ),

                "end_time": normalise_time_seconds(

                    f.get("end_time")

                ),

                "effective_from": f.get("effective_from"),

                "effective_until": (

                    f.get("effective_until") or None

                ),

                "is_active": f.get("is_active") == "on"

            }



            if body["end_time"] <= body["start_time"]:

                raise ValueError(

                    "End time must be later than start time"

                )



            if (

                body["effective_until"]

                and body["effective_until"] < body["effective_from"]

            ):

                raise ValueError(

                    "Effective-until cannot precede effective-from"

                )



            if ident:

                result = put(

                    f"/doctors/availability/{int(ident)}",

                    body

                )

            else:

                result = post(

                    "/doctors/availability",

                    body

                )



            clear_schedule_cache()



            generation_message(

                result,

                "Availability saved and schedule slots regenerated.",

                "Availability saved, but slot generation did not complete. Check Slot Materializer logs."

            )



            return redirect(url_for("doctor.availability"))



        except (ValueError, APIError) as e:

            flash(

                getattr(e, "message", str(e)),

                "error"

            )



    rows, err = safe_call(

        get,

        "/doctors/availability"

    )



    types, _ = safe_call(

        get,

        "/doctors/consultation-types"

    )



    rows = rows if isinstance(rows, list) else []

    types = types if isinstance(types, list) else []



    hospitals = sorted({

        r.get("hospital_id")

        for r in rows

        if r.get("hospital_id") is not None

    })



    return page(

        "Weekly availability",

        "availability",

        availability=rows,

        types=types,

        hospitals=hospitals,

        error=err,

        days=[

            "Sunday", "Monday", "Tuesday", "Wednesday",

            "Thursday", "Friday", "Saturday"

        ]

    )





@bp.post("/availability/<int:ident>/delete")

@doctor_required

def delete_availability(ident):

    try:

        result = delete(

            f"/doctors/availability/{ident}"

        )



        clear_schedule_cache()



        generation_message(

            result,

            "Availability deleted and schedule refreshed.",

            "Availability deleted, but slot refresh failed. Check Lambda logs."

        )



    except APIError as e:

        flash(e.message, "error")



    return redirect(url_for("doctor.availability"))






@bp.get("/blackouts/conflicts")
@doctor_required
def blackout_conflicts():
    """Return active appointments overlapping a proposed blackout window."""
    start_at = request.args.get("start_at_ist", "").strip()
    end_at = request.args.get("end_at_ist", "").strip()
    if not start_at or not end_at:
        return jsonify({"message": "Start and end date/time are required."}), 400
    def parse_ist(value):
        if not value:
            return None
        try:
            parsed = value if isinstance(value, datetime) else datetime.fromisoformat(
                str(value).replace("Z", "+00:00")
            )
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
            return parsed
        except (TypeError, ValueError):
            return None

    blackout_start = parse_ist(start_at)
    blackout_end = parse_ist(end_at)
    if not blackout_start or not blackout_end or blackout_end <= blackout_start:
        return jsonify({"message": "Enter a valid blackout date and time range."}), 400

    try:
        # Use the same appointments endpoint already used by the doctor's
        # Appointments page. The /doctors/blackouts endpoint only lists saved
        # blackouts; it does not accept a proposed time range for conflict lookup.
        result = get("/appointments")
        appointments = result.get("appointments", []) if isinstance(result, dict) else []
        conflicts = []
        for appointment in appointments if isinstance(appointments, list) else []:
            status = str(appointment.get("status") or "").upper()
            if status not in {"BOOKED", "CONFIRMED"}:
                continue
            appointment_start = parse_ist(
                appointment.get("start_at_ist") or appointment.get("startAtIst")
            )
            appointment_end = parse_ist(
                appointment.get("end_at_ist") or appointment.get("endAtIst")
            )
            if not appointment_start or not appointment_end:
                continue
            if appointment_start < blackout_end and appointment_end > blackout_start:
                first = str(appointment.get("patient_first_name") or "").strip()
                last = str(appointment.get("patient_last_name") or "").strip()
                duration = max(0, int((appointment_end - appointment_start).total_seconds() // 60))
                conflicts.append({
                    "appointment_id": appointment.get("appointment_id"),
                    "patient_name": (first + " " + last).strip() or "Patient",
                    "start_at_ist": appointment_start.isoformat(sep=" "),
                    "end_at_ist": appointment_end.isoformat(sep=" "),
                    "consultation_type": appointment.get("consultation_type") or "Consultation",
                    "duration_minutes": duration,
                    "status": "CONFIRMED" if status == "BOOKED" else status,
                })
        conflicts.sort(key=lambda item: item["start_at_ist"])
        return jsonify({"conflicts": conflicts})
    except APIError as exc:
        return jsonify({"message": exc.message, "conflicts": []}), 502


def _slot_closure_note(cancellation):
    """Extra flash text when a doctor cancel also closed the slot and its waitlist."""
    if not isinstance(cancellation, dict) or not cancellation.get("slot_cancelled"):
        return ""
    note = ""
    others = int(cancellation.get("cancelled_appointments") or 1) - 1
    if others > 0:
        note += f" {others} other appointment(s) in the same slot were also cancelled."
    cleanup = cancellation.get("waitlist_cleanup") or {}
    removed = int(cleanup.get("removed_waitlists") or 0) if isinstance(cleanup, dict) else 0
    if removed:
        note += f" {removed} waitlisted patient(s) were removed and notified."
    return note


@bp.post("/blackouts/conflicts/<int:appointment_id>/cancel")
@doctor_required
def cancel_blackout_conflict(appointment_id):
    """Cancel a conflicting appointment through the existing booking API."""
    try:
        # The time is being blacked out, so the whole slot closes and its waitlist
        # is cancelled (and notified) rather than offered the freed seat.
        result = post(f"/appointments/{appointment_id}/cancel", {"reason": "BLACKOUT"})
        cancellation = result.get("cancellation", {}) if isinstance(result, dict) else {}
        refund_amount = cancellation.get("refund_amount")
        refund_percentage = cancellation.get("refund_percentage")
        message = "Appointment cancelled successfully."
        if refund_amount is not None:
            message += f" Refund recorded: ₹{refund_amount}"
            if refund_percentage is not None:
                message += f" ({refund_percentage}%)."
            else:
                message += "."
        message += _slot_closure_note(cancellation)
        if request.accept_mimetypes.best == "application/json":
            return jsonify({"success": True, "message": message}), 200
        flash(message, "success")
    except APIError as exc:
        message = getattr(exc, "message", str(exc))
        if request.accept_mimetypes.best == "application/json":
            status = getattr(exc, "status", 502)
            try:
                status = int(status)
            except (TypeError, ValueError):
                status = 502
            if status < 400 or status > 599:
                status = 502
            return jsonify({"success": False, "message": message}), status
        flash(message, "error")
    return redirect(url_for(
        "doctor.blackouts",
        start_date=request.form.get("start_date", ""),
        end_date=request.form.get("end_date", ""),
    ))

@bp.route("/blackouts", methods=["GET", "POST"])

@doctor_required

def blackouts():

    if request.method == "POST":

        f = request.form

        start = f.get("start_date")
        end = f.get("end_date") or start
        repeat_weekly = f.get("repeat_weekly") == "on"

        try:
            start_day = date.fromisoformat(start)
            end_day = date.fromisoformat(end)

            if end_day < start_day:
                raise ValueError("End date must be on or after start date")

            if (end_day - start_day).days > 90:
                raise ValueError("Blackout date range cannot exceed 90 days")

            if repeat_weekly:
                # Store one ordinary blackout row for each matching weekday.
                # This keeps the existing database schema and API unchanged.
                blackout_dates = []
                current_day = start_day
                while current_day <= end_day:
                    blackout_dates.append(current_day)
                    current_day += timedelta(days=7)
            else:
                # A normal blackout is a single continuous date/time range.
                blackout_dates = [None]

            results = []
            for blackout_day in blackout_dates:
                if repeat_weekly:
                    if f.get("full_day") == "on":
                        start_at, end_at = full_day_range(
                            blackout_day.isoformat(), blackout_day.isoformat()
                        )
                    else:
                        start_at = f"{blackout_day.isoformat()} {f.get('start_time')}:00"
                        end_at = f"{blackout_day.isoformat()} {f.get('end_time')}:00"
                elif f.get("full_day") == "on":
                    start_at, end_at = full_day_range(start, end)
                else:
                    start_at = f"{start} {f.get('start_time')}:00"
                    end_at = f"{end} {f.get('end_time')}:00"

                if end_at <= start_at:
                    raise ValueError("End must be after start")

                result = post(
                    "/doctors/blackouts",
                    {
                        "start_at_ist": start_at,
                        "end_at_ist": end_at,
                        "reason": f.get("reason", "").strip()
                    }
                )
                results.append(result)

            clear_schedule_cache()

            failed_refresh = any(
                isinstance(item, dict)
                and (
                    item.get("slot_generation", {}).get("status") == "FAILED"
                    or item.get("slot_generation", {}).get("function_error")
                )
                for item in results
            )
            if failed_refresh:
                flash(
                    "Blackout saved, but slot refresh failed. Check Slot Materializer logs.",
                    "warning"
                )
            else:
                count = len(results)
                flash(
                    f"{count} weekly blackout(s) added and schedule refreshed."
                    if repeat_weekly else "Blackout added and schedule refreshed.",
                    "success"
                )

            return redirect(url_for("doctor.blackouts"))

        except (ValueError, APIError) as e:

            flash(

                getattr(e, "message", str(e)),

                "error"

            )



    rows, err = safe_call(

        get,

        "/doctors/blackouts"

    )



    rows = rows if isinstance(rows, list) else []

    rows.sort(

        key=lambda x: x.get("start_at_ist", "")

    )



    return page(

        "Blackouts",

        "blackouts",

        blackouts=rows,

        error=err,

        hospitals=sorted({

            r.get("hospital_id")

            for r in rows

            if r.get("hospital_id") is not None

        })

    )





@bp.post("/blackouts/<int:ident>/delete")

@doctor_required

def delete_blackout(ident):

    try:

        result = delete(

            f"/doctors/blackouts/{ident}"

        )



        clear_schedule_cache()



        generation_message(

            result,

            "Blackout deleted and schedule refreshed.",

            "Blackout deleted, but slot refresh failed. Check Lambda logs."

        )



    except APIError as e:

        flash(e.message, "error")



    return redirect(url_for("doctor.blackouts"))





@bp.get("/schedule")

@doctor_required

def schedule():

    timezone = ZoneInfo("Asia/Kolkata")



    day = request.args.get(

        "date",

        datetime.now(timezone).date().isoformat()

    )



    view = request.args.get("view", "day")



    if view not in {"day", "week"}:

        view = "day"



    try:

        datetime.strptime(day, "%Y-%m-%d")

    except ValueError:

        day = datetime.now(timezone).date().isoformat()



    dates = (

        [

            (

                date.fromisoformat(day) + timedelta(days=i)

            ).isoformat()

            for i in range(7)

        ]

        if view == "week"

        else [day]

    )



    # Always retrieve the latest schedule from the Doctor API.
    clear_schedule_cache()
    pending = list(dates)
    schedules = {}

    def load(d):

        try:

            result = get(

                "/doctors/schedule",

                {"date": d}

            )



            return d, result, None



        except APIError as e:

            if e.status == 404:

                return d, {

                    "slots": [],

                    "appointments": [],

                    "blackouts": []

                }, None



            return d, None, e



    with ThreadPoolExecutor(max_workers=7) as pool:

        futures = [

            pool.submit(copy_context().run, load, d)

            for d in pending

        ]



        results = [

            future.result()

            for future in futures

        ]



    for d, result, error in results:
        if result is not None:
            schedules[d] = result

    errors = [

        error

        for d, result, error in results

        if error

    ]



    # Fetch consultation types.

    types, type_error = safe_call(

        get,

        "/doctors/consultation-types"

    )



    if type_error:

        errors.append(type_error)



    consultation_types = (

        types if isinstance(types, list) else []

    )



    type_map = {}



    for t in consultation_types:

        if not isinstance(t, dict):

            continue



        ident = (

            t.get("consultation_type_id")

            or t.get("consultationTypeId")

        )



        if ident is not None:

            type_map[str(ident)] = t



    def parse_time(value):

        if not value:

            return None



        try:

            if isinstance(value, time):

                return value



            value = str(value).replace("Z", "")



            if "T" in value:

                value = value.split("T", 1)[1]



            if " " in value:

                value = value.split(" ", 1)[1]



            return time.fromisoformat(value)



        except (ValueError, TypeError):

            return None



    def get_slot_time(item, *keys):

        for key in keys:

            if item.get(key):

                parsed = parse_time(item[key])



                if parsed:

                    return parsed



        return None



    def attach_consultation_type(item):

        ident = (

            item.get("consultationTypeId")

            or item.get("consultation_type_id")

        )



        consultation_type = type_map.get(

            str(ident),

            {}

        )



        item["consultationType"] = consultation_type



        item["consultationTypeName"] = (

            consultation_type.get("type_name")

            or consultation_type.get("typeName")

            or "Unknown"

        )



        item["durationMinutes"] = (

            consultation_type.get("duration_minutes")

            or consultation_type.get("durationMinutes")

        )



        if item.get("consultationFee") is None:

            item["consultationFee"] = (

                consultation_type.get("consultation_fee")

            )



        item["consultationCapacity"] = (

            item.get("capacity")

            or consultation_type.get("capacity")

        )



        return item



    schedule_items = {}



    for d in dates:

        data = schedules.get(d) or {}



        if not isinstance(data, dict):

            data = {}



        slots = data.get("slots") or []

        blackouts = data.get("blackouts") or []

        rds_appointments = data.get("appointments") or []

        # Build a slot_id -> confirmed booking count from RDS.
        # RDS is the system of record: a cancellation is reflected here
        # immediately, while DynamoDB bookedCount is updated by a separate
        # transaction that may lag. Using this count ensures the schedule
        # always shows the true number of live BOOKED seats, so a slot freed
        # by patient cancellation shows as Open rather than "Fully booked".
        rds_booked_by_slot = {}

        for appt in rds_appointments:

            sid = str(appt.get("slot_id") or "")
            if sid:
                rds_booked_by_slot[sid] = rds_booked_by_slot.get(sid, 0) + 1
            start_value = appt.get("start_at_ist")
            if start_value:
                start_key = str(start_value)[:19].replace(" ", "T")
                rds_booked_by_slot[start_key] = rds_booked_by_slot.get(start_key, 0) + 1



        combined = []



        for original_slot in slots:

            if str(original_slot.get("status", "")).upper() == "INACTIVE":
                continue

            slot = attach_consultation_type(

                dict(original_slot)

            )



            slot_start = get_slot_time(

                slot,

                "startTime",

                "start_time",

                "start"

            )



            slot_end = get_slot_time(

                slot,

                "endTime",

                "end_time",

                "end"

            )

            # DynamoDB is the seat-allocation authority. The booking Lambda
            # reserves/releases seats there with seatRevision CAS, so the
            # doctor dashboard must display the same counter used by patients
            # and by the booking endpoint. RDS appointments are retained for
            # patient details, but must not overwrite the atomic seat counter.
            slot_id_key = str(slot.get("slotId") or "")
            slot_time_key = str(slot.get("slotTime") or slot_start or "")[:19].replace(" ", "T")
            dynamodb_booked = booked_count_value(slot.get("bookedCount", 0))
            rds_booked = rds_booked_by_slot.get(
                slot_id_key,
                rds_booked_by_slot.get(slot_time_key, 0),
            )
            slot["capacitySyncPending"] = dynamodb_booked != rds_booked
            slot["rdsBookedCount"] = rds_booked
            booked = dynamodb_booked
            slot["bookedCount"] = booked



            capacity = int(

                slot.get("capacity", 1) or 1

            )



            overlapping_blackout = None



            for blackout in blackouts:

                blackout_start = get_slot_time(

                    blackout,

                    "startTime",

                    "start_time",

                    "start",

                    "start_at_ist"

                )



                blackout_end = get_slot_time(

                    blackout,

                    "endTime",

                    "end_time",

                    "end",

                    "end_at_ist"

                )



                if (

                    slot_start

                    and slot_end

                    and blackout_start

                    and blackout_end

                    and slot_start < blackout_end

                    and slot_end > blackout_start

                ):

                    overlapping_blackout = blackout

                    break



            slot["isBlackout"] = bool(

                slot.get("isBlackout") is True or overlapping_blackout

            )



            if str(slot.get("status", "")).upper() in {
                "SLOT_CANCELLED_BY_DOCTOR", "CANCELLED"
            }:
                slot["status"] = "SLOT_CANCELLED_BY_DOCTOR"

            elif slot.get("isBlackout"):

                slot["status"] = "BLACKOUT"

            elif overlapping_blackout:

                slot["status"] = "BLACKOUT"

                slot["blackoutReason"] = (

                    overlapping_blackout.get("reason")

                    or overlapping_blackout.get("description")

                    or "Doctor unavailable"

                )



            elif booked >= capacity:

                slot["status"] = "BOOKED"



            elif booked > 0:

                slot["status"] = "PARTIALLY_BOOKED"



            else:

                slot["status"] = "OPEN"



            slot["itemType"] = "SLOT"

            combined.append(slot)



        for appointment in data.get("appointments", []):

            attach_consultation_type(appointment)



        for blackout in blackouts:

            blackout_item = dict(blackout)



            blackout_item["itemType"] = "BLACKOUT"

            blackout_item["status"] = "BLACKOUT"



            blackout_item["startTime"] = (

                blackout.get("startTime")

                or blackout.get("start_time")

                or blackout.get("start")

                or blackout.get("start_at_ist")

            )



            blackout_item["endTime"] = (

                blackout.get("endTime")

                or blackout.get("end_time")

                or blackout.get("end")

                or blackout.get("end_at_ist")

            )



            combined.append(blackout_item)



        combined.sort(

            key=lambda item: (

                get_slot_time(

                    item,

                    "startTime",

                    "start_time",

                    "start",

                    "start_at_ist"

                ) or time.min,

                0 if item.get("itemType") == "BLACKOUT" else 1

            )

        )



        schedule_items[d] = combined



    day_data = (

        schedules.get(day, {})

        if view == "day"

        else {}

    )



    day_slots = [
        item for item in schedule_items.get(day, [])
        if item.get("itemType") == "SLOT"
    ]



    day_blackouts = (

        day_data.get("blackouts", [])

        if isinstance(day_data, dict)

        else []

    )



    total_slots = len(day_slots)

    blackout_slot_count = 0

    available_count = 0

    booked_count = 0



    for slot in day_slots:

        booked = booked_count_value(slot.get("bookedCount", 0))



        capacity = int(

            slot.get("capacity", 1) or 1

        )



        if str(slot.get("status", "")).upper() in {
            "SLOT_CANCELLED_BY_DOCTOR", "CANCELLED"
        }:
            blackout_slot_count += 1

        elif slot.get("isBlackout", False):

            blackout_slot_count += 1



        elif booked >= capacity:

            booked_count += 1



        else:

            available_count += 1



    return page(

        "Schedule",

        "schedule",

        view=view,

        day=day,

        now_ist=datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None),

        dates=dates,

        schedules=schedules,

        schedule_items=schedule_items,

        type_map=type_map,

        consultation_types=consultation_types,

        errors=errors,

        schedule_stats={

            "total": total_slots,

            "available": available_count,

            "booked": booked_count,

            "inactive": blackout_slot_count,

            "blackouts": len(day_blackouts)

        }

    )





@bp.get("/appointments")
@doctor_required
def appointments():
    """Show the doctor's appointments grouped into Upcoming, Today, Cancelled and Refunds."""
    view = (request.args.get("view") or "upcoming").strip().lower()
    if view not in {"upcoming", "today", "completed", "no_show", "cancelled", "refunds"}:
        view = "upcoming"

    now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
    today = now_ist.date().isoformat()
    now_local = now_ist.replace(tzinfo=None)

    def parse_appointment_datetime(value):
        if not value:
            return None
        try:
            parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
            return parsed
        except (TypeError, ValueError):
            return None

    try:
        result = get("/appointments")
        all_rows = result.get("appointments", []) if isinstance(result, dict) else []
        if not isinstance(all_rows, list):
            all_rows = []
        load_error = None
    except APIError as exc:
        all_rows = []
        load_error = exc.message
        flash(exc.message, "error")

    def row_status(row):
        status = str(row.get("status") or "").upper()
        if status == "BOOKED":
            return "CONFIRMED"
        return status

    def row_start(row):
        return parse_appointment_datetime(row.get("start_at_ist") or row.get("startAtIst"))

    def row_end(row):
        return parse_appointment_datetime(row.get("end_at_ist") or row.get("endAtIst"))

    for row in all_rows:
        status = row_status(row)
        start_at = row_start(row)
        end_at = row_end(row)
        row["_display_status"] = status
        row["_start_at"] = start_at
        row["_date"] = start_at.date().isoformat() if start_at else ""
        row["_can_mark_outcome"] = (
            status == "CONFIRMED"
            and start_at is not None
            and start_at <= now_local
        )

    if view == "upcoming":
        rows = [
            r for r in all_rows
            if r["_display_status"] in {"BOOKED", "CONFIRMED"}
            and r["_start_at"] is not None and r["_start_at"] > now_local
        ]
    elif view == "today":
        rows = [
            r for r in all_rows
            if r["_date"] == today
            and r["_display_status"] in {"BOOKED", "CONFIRMED", "COMPLETED", "NO_SHOW"}
        ]
    elif view == "completed":
        rows = [r for r in all_rows if r["_display_status"] == "COMPLETED"]
    elif view == "no_show":
        rows = [r for r in all_rows if r["_display_status"] == "NO_SHOW"]
    elif view == "cancelled":
        rows = [r for r in all_rows if r["_display_status"].startswith("CANCELLED")]
    else:
        rows = []

    refund_rows = []
    refunds_error = None
    if view == "refunds":
        try:
            refund_result = get("/appointments/refunds")
            refund_rows = refund_result.get("refunds", []) if isinstance(refund_result, dict) else []
            if not isinstance(refund_rows, list):
                refund_rows = []
        except APIError as exc:
            refunds_error = exc.message
            flash(exc.message, "error")

    return page(
        "Appointments", "appointments",
        appointments=rows, appointments_error=load_error,
        appointment_view=view, appointment_today=today,
        now_ist=now_local,
        refund_rows=refund_rows, refunds_error=refunds_error,
    )


@bp.post("/appointments/<int:appointment_id>/outcome")
@doctor_required
def appointment_outcome(appointment_id):
    """Record the treating doctor's Completed or No Show decision."""
    outcome = (request.form.get("outcome") or "").strip().upper()
    if outcome not in {"COMPLETED", "NO_SHOW"}:
        flash("Choose Completed or No Show.", "error")
        return redirect(url_for("doctor.appointments", view="today"))
    try:
        post(f"/appointments/{appointment_id}/outcome", {"outcome": outcome})
        flash(
            "Appointment marked as Completed." if outcome == "COMPLETED"
            else "Appointment marked as No Show.",
            "success",
        )
    except APIError as exc:
        flash(exc.message, "error")
    return redirect(url_for("doctor.appointments", view="today"))


@bp.post("/appointments/<int:appointment_id>/cancel")
@doctor_required
def cancel_appointment(appointment_id):
    """Cancel one appointment and display the backend-calculated refund."""
    try:
        result = post(f"/appointments/{appointment_id}/cancel", {})
        cancellation = result.get("cancellation", {}) if isinstance(result, dict) else {}
        refund_amount = cancellation.get("refund_amount", "0.00")
        refund_percentage = cancellation.get("refund_percentage", "100")
        flash(
            f"Appointment cancelled. Refund recorded: ₹{refund_amount} "
            f"({refund_percentage}% of the consultation fee)."
            + _slot_closure_note(cancellation),
            "success",
        )
    except APIError as exc:
        flash(exc.message, "error")
    return redirect(url_for("doctor.appointments"))