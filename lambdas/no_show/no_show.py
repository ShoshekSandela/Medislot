"""No-show sweeper, every fifteen minutes.

Marks CONFIRMED appointments NO_SHOW once the configured grace period has
elapsed. It publishes one notification event per committed status transition.
The SELECT ... FOR UPDATE and conditional UPDATE make concurrent sweeps safe.
"""

import logging

from lambdas.appointment import appointment as appt
from lambdas.common.settings import get_setting

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def lambda_handler(event, context):
    grace_minutes = int(get_setting("no-show/grace-minutes", 30))
    connection = appt.connect_db()
    marked_rows = []
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT appointment_id, patient_id, doctor_id,
                          start_at_ist, end_at_ist
                   FROM appointments
                   WHERE status = 'CONFIRMED'
                     AND end_at_ist <= DATE_SUB(NOW(), INTERVAL %s MINUTE)
                   FOR UPDATE""",
                (grace_minutes,),
            )
            candidates = cursor.fetchall() or []
            for row in candidates:
                cursor.execute(
                    """UPDATE appointments
                       SET status = 'NO_SHOW', outcome_at_ist = NOW()
                       WHERE appointment_id = %s AND status = 'CONFIRMED'""",
                    (int(row["appointment_id"]),),
                )
                if cursor.rowcount == 1:
                    marked_rows.append(row)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    if marked_rows:
        appt.emit_metric("NoShowRate", len(marked_rows))
        for row in marked_rows:
            appt.publish_event("AppointmentNoShow", {
                "appointment_id": int(row["appointment_id"]),
                "patient_id": int(row["patient_id"]),
                "doctor_id": int(row["doctor_id"]),
                "start_at_ist": row["start_at_ist"].isoformat() if hasattr(row["start_at_ist"], "isoformat") else str(row["start_at_ist"]),
                "end_at_ist": row["end_at_ist"].isoformat() if hasattr(row["end_at_ist"], "isoformat") else str(row["end_at_ist"]),
                "status": "NO_SHOW",
                "source": "automatic_sweeper",
            })
    return {"marked_no_show": len(marked_rows)}
