"""Regression tests for:
1. PATCH /appointments/{id} failing with "Appointment time is unavailable;
   rescheduling cannot be verified" (start_at_ist was never selected).
2. Reschedule API traffic being logged in the medislot-<env>-reschedule Lambda.
3. The weekly per-doctor appointment limit (booking, waitlist and reschedule).
4. Dashboard alarm widget covering every alarm the stack defines.
"""

import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from lambdas.appointment import appointment as appt
from lambdas.reschedule import reschedule as rs
from lambdas.waitlist import waitlist as wl
from tests.test_m6_reschedule import (  # noqa: F401  (world is a fixture)
    DOCTOR, TARGET_START, FakeSfn, appointment_row,
    counts, iso, patch_event, run_saga, world,
)

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. The reported UI error
# ---------------------------------------------------------------------------

def test_reschedule_api_reads_appointment_start_and_starts_saga(monkeypatch, world):
    monkeypatch.setenv("RESCHEDULE_STATE_MACHINE_ARN", "arn:sm")
    sfn = FakeSfn()
    monkeypatch.setattr(rs, "get_sfn", lambda: sfn)
    result = rs.lambda_handler(patch_event(1, iso(TARGET_START)), None)
    body = json.loads(result["body"])
    assert result["statusCode"] == 202, body
    assert "rescheduling cannot be verified" not in body["message"]
    assert len(sfn.calls) == 1


def test_start_reschedule_selects_start_at_ist():
    import inspect
    source = inspect.getsource(rs.start_reschedule)
    select = re.search(r'"SELECT ([^"]*)"\s*"FROM appointments', source)
    assert select and "start_at_ist" in select.group(1)


# ---------------------------------------------------------------------------
# 2. Logging in the reschedule Lambda
# ---------------------------------------------------------------------------

def test_reschedule_api_logs_request_and_rejection(monkeypatch, world, caplog):
    monkeypatch.setenv("RESCHEDULE_STATE_MACHINE_ARN", "arn:sm")
    monkeypatch.setattr(rs, "get_sfn", lambda: FakeSfn())
    world["db"].rows[1]["reschedule_count"] = 2
    with caplog.at_level(logging.INFO):
        result = rs.lambda_handler(patch_event(1, iso(TARGET_START)), None)
    assert result["statusCode"] == 409
    assert "RESCHEDULE API REQUEST" in caplog.text
    assert "RESCHEDULE API REJECTED" in caplog.text


def test_reschedule_api_unexpected_error_is_logged_and_returns_json_500(monkeypatch, caplog):
    monkeypatch.setenv("RESCHEDULE_STATE_MACHINE_ARN", "arn:sm")

    def broken_db():
        raise RuntimeError("database unreachable")

    monkeypatch.setattr(appt, "connect_db", broken_db)
    with caplog.at_level(logging.INFO):
        result = rs.lambda_handler(patch_event(1, iso(TARGET_START)), None)
    assert result["statusCode"] == 500
    assert json.loads(result["body"]) == {"message": "Internal server error"}
    assert "RESCHEDULE API FAILED" in caplog.text


def _template(name):
    return (ROOT / "cloudformation" / name).read_text(encoding="utf-8")


def _resource_block(template, logical_id):
    match = re.search(rf"(?ms)^  {logical_id}:\n(.*?)(?=^  \w+:\n|^Outputs:)", template)
    assert match, f"{logical_id} must be defined"
    return match.group(1)


def test_patch_route_goes_to_reschedule_lambda():
    template = _template("application-stack.yaml")
    method = _resource_block(template, "AppointmentsProxyPatchMethod")
    assert "HttpMethod: PATCH" in method
    assert "ResourceId: !Ref AppointmentsProxyResource" in method
    assert "AuthorizerId: !Ref MediSlotApiAuthorizer" in method
    assert "FunctionArn: !GetAtt RescheduleLambda.Arn" in method
    # Every other method on the proxy is unchanged and still reaches the Appointment Lambda.
    proxy = _resource_block(template, "AppointmentsProxyMethod")
    assert "HttpMethod: ANY" in proxy and "AppointmentLambda.Arn" in proxy

    permission = _resource_block(template, "RescheduleApiPermission")
    assert "FunctionName: !Ref RescheduleLambda" in permission
    assert "/PATCH/appointments/*" in permission


def test_api_is_redeployed_with_the_patch_route():
    template = _template("application-stack.yaml")
    deployments = re.findall(r"(?m)^  (MediSlotApiDeploymentV\d+):\n", template)
    assert deployments == ["MediSlotApiDeploymentV7"]
    assert "- AppointmentsProxyPatchMethod" in _resource_block(template, "MediSlotApiDeploymentV7")
    assert "DeploymentId: !Ref MediSlotApiDeploymentV7" in _resource_block(template, "MediSlotApiStage")


def test_reschedule_lambda_can_start_the_saga():
    template = _template("application-stack.yaml")
    function = _resource_block(template, "RescheduleLambda")
    assert ("RESCHEDULE_STATE_MACHINE_ARN: !Sub arn:${AWS::Partition}:states:${AWS::Region}:"
            "${AWS::AccountId}:stateMachine:medislot-${Environment}-reschedule-saga") in function
    # A !Ref to the state machine would be a circular dependency.
    assert "!Ref RescheduleStateMachine" not in function

    role = _resource_block(_template("iam-stack.yaml"), "RescheduleLambdaRole")
    assert "states:StartExecution" in role
    assert "stateMachine:medislot-${Environment}-reschedule-saga" in role


# ---------------------------------------------------------------------------
# 3. Weekly per-doctor limit
# ---------------------------------------------------------------------------

def test_week_is_monday_to_sunday_ist():
    wednesday = datetime(2026, 12, 23, 15, 0)
    start, end = appt.ist_week_bounds(wednesday)
    assert start == datetime(2026, 12, 21, 0, 0) and start.weekday() == 0
    assert end == datetime(2026, 12, 28, 0, 0)
    assert appt.ist_week_bounds(datetime(2026, 12, 27, 23, 59))[0] == start   # Sunday night
    assert appt.ist_week_bounds(datetime(2026, 12, 28, 0, 0))[0] == end       # next Monday


class CountCursor:
    def __init__(self, count):
        self.count = count
        self.calls = []

    def execute(self, sql, params=()):
        self.calls.append((" ".join(sql.split()), params))

    def fetchone(self):
        return {"doctor_week_count": self.count}


def test_weekly_limit_query_counts_the_right_window_and_statuses():
    cursor = CountCursor(2)
    appt.enforce_weekly_doctor_limit(cursor, 7, 42, datetime(2026, 12, 23, 15, 0))
    sql, params = cursor.calls[0]
    assert "start_at_ist >= %s AND start_at_ist < %s" in sql
    assert "appointment_id <> %s" not in sql
    assert params[:2] == (7, 42)
    assert set(params[2:6]) == {"CONFIRMED", "BOOKED", "COMPLETED", "NO_SHOW"}
    assert params[6:] == (datetime(2026, 12, 21), datetime(2026, 12, 28))


@pytest.mark.parametrize("count, allowed", [(0, True), (2, True), (3, False), (5, False)])
def test_weekly_limit_allows_up_to_three(count, allowed):
    assert appt.MAX_APPOINTMENTS_PER_DOCTOR_PER_WEEK == 3
    cursor = CountCursor(count)
    if allowed:
        appt.enforce_weekly_doctor_limit(cursor, 7, 42, datetime(2026, 12, 23, 15, 0))
    else:
        with pytest.raises(appt.ApiError) as error:
            appt.enforce_weekly_doctor_limit(cursor, 7, 42, datetime(2026, 12, 23, 15, 0))
        assert error.value.status_code == 409
        assert "at most 3 appointments with the same doctor in one week" in error.value.message
        assert "21 Dec to 27 Dec 2026" in error.value.message


def test_waitlist_acceptance_enforces_weekly_limit(monkeypatch):
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def execute(self, sql, params=()):
            sql_norm = " ".join(sql.split())
            if "FROM patients" in sql_norm:
                self.result = {"patient_id": 7, "account_status": "ACTIVE"}
            elif "AS doctor_week_count" in sql_norm:
                self.result = {"doctor_week_count": 3}
            elif "COUNT(*) AS n" in sql_norm:
                self.result = {"n": 0}
            elif sql_norm.startswith("INSERT INTO appointments"):
                raise AssertionError("no appointment may be inserted over the weekly limit")
            else:
                self.result = None
        def fetchone(self): return self.result

    class Connection:
        def cursor(self): return Cursor()
        def commit(self): raise AssertionError("nothing may be committed")
        def rollback(self): pass
        def close(self): pass

    monkeypatch.setattr(appt, "connect_db", lambda: Connection())
    offer = {"slotTime": "2099-12-01T09:30:00+05:30", "patientId": "7", "doctorId": "42",
             "slotId": "42#7#3#2099-12-01T09:30:00+05:30"}
    slot = {"endTime": "2099-12-01T10:00:00+05:30", "hospitalId": 7, "consultationTypeId": 3}
    with pytest.raises(appt.ApiError) as error:
        wl._insert_appointment(offer, slot, "offer-1")
    assert error.value.status_code == 409


def _add_appointment(world, appointment_id, start, status="CONFIRMED", doctor=int(DOCTOR)):
    row = appointment_row(start=start)
    row.update(appointment_id=appointment_id, slot_id=f"other-{appointment_id}",
               status=status, doctor_id=doctor)
    world["db"].rows[appointment_id] = row


def _same_week_as_target(hours):
    week_start, _ = appt.ist_week_bounds(TARGET_START)
    return week_start + timedelta(hours=hours)


def test_reschedule_into_a_full_week_is_rejected_before_any_seat_is_claimed(world):
    for i, hours in enumerate((10, 34, 58), start=10):
        _add_appointment(world, i, _same_week_as_target(hours))
    with pytest.raises(rs.RescheduleRejected) as error:
        rs.validate({"patient_id": 7, "appointment_id": 1, "target_slot_time": iso(TARGET_START)})
    assert error.value.status_code == 409
    assert "one week" in str(error.value)
    assert counts(world) == (1, 0), "no seat may be claimed"


def test_cancelled_and_other_doctor_appointments_do_not_count(world):
    for i, hours in enumerate((10, 34, 58), start=10):
        _add_appointment(world, i, _same_week_as_target(hours), status="CANCELLED_BY_PATIENT")
    _add_appointment(world, 20, _same_week_as_target(80), doctor=99)
    assert run_saga(world) == "RESCHEDULED"


def test_the_appointment_being_moved_is_not_counted_against_itself(world):
    # Two other appointments in the target week: the moved one makes 3, which is allowed.
    _add_appointment(world, 10, _same_week_as_target(1))
    _add_appointment(world, 11, _same_week_as_target(2))
    assert run_saga(world) == "RESCHEDULED"
    assert world["db"].week_queries, "validate and commit must both check the weekly limit"
    assert all(q[-1] == 1 for q in world["db"].week_queries), "the moved appointment is excluded"
    assert len(world["db"].week_queries) == 2


def test_weekly_limit_is_rechecked_at_commit_and_compensates(world):
    record = rs.validate({"patient_id": 7, "appointment_id": 1, "target_slot_time": iso(TARGET_START)})
    rs.claim_target(record)
    rs.release_original(record)
    # A concurrent booking fills the target week after validation.
    for i, hours in enumerate((10, 34, 58), start=10):
        _add_appointment(world, i, _same_week_as_target(hours))
    with pytest.raises(rs.RescheduleRejected):
        rs.commit_appointment(record)
    assert world["db"].rows[1]["slot_id"] != record["target_slot_id"]


# ---------------------------------------------------------------------------
# 4. Dashboard
# ---------------------------------------------------------------------------

def test_dashboard_alarm_widget_lists_every_alarm_that_notifies():
    template = _template("monitoring-stack.yaml")
    notifying = set()
    for block in re.split(r"(?m)^  (?=\w+:\n    Type: AWS::CloudWatch::Alarm)", template)[1:]:
        if "AlarmActions:" in block:
            notifying.add(re.search(r"AlarmName: !Sub (medislot-\$\{Environment\}-[\w-]+)", block).group(1))
    widget = template.split('"type": "alarm"')[1]
    listed = set(re.findall(r"alarm:(medislot-\$\{Environment\}-[\w-]+)", widget))
    assert notifying and notifying <= listed, notifying - listed


def test_no_show_rate_is_averaged_not_summed():
    template = _template("monitoring-stack.yaml")
    line = next(l for l in template.splitlines() if '"NoShowRate"' in l)
    assert '"stat": "Average"' in line
