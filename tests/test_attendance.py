"""Stage 6: attendance & time management."""
import io
from datetime import date, datetime, time, timedelta, timezone

import pytest

from app.extensions import db
from app.holidays.ghana import easter_sunday, proposed_holidays
from app.models import (AttendanceCorrection, AttendancePunch, AttendanceRecord, AuditLog, BiometricDevice, Employee,
                        Holiday, Notification, Organization, ScheduleAssignment, WorkSchedule)
from app.services import attendance as svc
from tests.conftest import add_employee, add_member, make_department, member_client

MON = date(2026, 11, 16)  # a Monday in the past
SAT = date(2026, 11, 14)


def _link(app, org_id, emp_id, email, role):
    uid = add_member(app, org_id, email, role)
    with app.app_context():
        db.session.get(Employee, emp_id).user_id = uid
        db.session.commit()
    return member_client(app, email)


def _schedule(client, name="Standard", start="08:00", end="17:00", days=("0", "1", "2", "3", "4"), default=True, **kw):
    data = {"name": name, "start_time": start, "end_time": end, "break_minutes": kw.get("brk", 60),
            "working_days": list(days), "late_grace_minutes": kw.get("grace", 10), "early_grace_minutes": 10,
            "overtime_threshold_minutes": kw.get("ot", 30)}
    if default:
        data["is_default"] = "y"
    return client.post("/app/attendance/schedules/new", data=data)


@pytest.fixture
def att(app, two_tenants):
    ca = two_tenants["client_a"]
    assert _schedule(ca).status_code == 302
    make_department(ca, "Academics", "ACAD")
    sup = add_employee(app, ca, first_name="Sena", last_name="Supervisor", hire_date="2020-01-01")
    worker = add_employee(app, ca, first_name="Wole", last_name="Worker", hire_date="2020-01-01", supervisor_id=sup)
    other = add_employee(app, ca, first_name="Ola", last_name="Other", hire_date="2020-01-01")
    return {**two_tenants, "sup": sup, "worker": worker, "other": other}


def _set(app, client, emp, d, cin=None, cout=None):
    r = client.post(f"/app/attendance/employees/{emp}/edit", data={
        "work_date": d.isoformat(), "clock_in": cin or "", "clock_out": cout or "", "notes": ""})
    assert r.status_code == 302, r.get_data(as_text=True)[-3000:]
    with app.app_context():
        return db.session.scalar(db.select(AttendanceRecord).where(AttendanceRecord.employee_id == emp,
                                                                   AttendanceRecord.work_date == d))


# ---------------------------------------------------------------- calculation rules
@pytest.mark.parametrize("cin,cout,late,early,worked,ot,status", [
    ("08:25", "17:00", 25, 0, 455, 0, "late"),        # late beyond grace (515 − 60 break)
    ("08:08", "17:00", 0, 0, 472, 0, "present"),      # within 10-minute grace
    ("07:55", "19:00", 0, 0, 605, 125, "present"),    # overtime above threshold (605 - 480)
    ("07:58", "17:20", 0, 0, 502, 0, "present"),      # 22 min extra < 30 min threshold → no overtime
    ("08:00", "16:30", 0, 30, 450, 0, "present"),     # early departure beyond grace
    ("08:00", "16:55", 0, 0, 475, 0, "present"),      # early within grace
])
def test_workday_calculations(app, att, cin, cout, late, early, worked, ot, status):
    rec = _set(app, att["client_a"], att["worker"], MON, cin, cout)
    assert (rec.late_minutes, rec.early_minutes, rec.worked_minutes, rec.overtime_minutes, rec.status) == \
        (late, early, worked, ot, status)
    assert rec.break_minutes == 60 and rec.is_workday and rec.source == "manual"


def test_rest_day_work_is_all_overtime(app, att):
    rec = _set(app, att["client_a"], att["worker"], SAT, "09:00", "13:00")
    assert rec.status == "rest_day_work" and not rec.is_workday
    assert rec.worked_minutes == 240 and rec.overtime_minutes == 240 and rec.late_minutes == 0


def test_overnight_shift(app, att):
    ca = att["client_a"]
    _schedule(ca, name="Night", start="22:00", end="06:00", default=False, brk=30)
    with app.app_context():
        night = db.session.scalar(db.select(WorkSchedule.id).where(WorkSchedule.name == "Night"))
    ca.post("/app/attendance/schedules/assign", data={"schedule_id": night, "employee_id": att["worker"],
                                                      "department_id": "", "start_date": "2026-11-01", "end_date": ""})
    rec = _set(app, ca, att["worker"], MON, "22:20", "06:05")
    assert rec.clock_out_at.replace(tzinfo=timezone.utc).date() == MON + timedelta(days=1)
    assert rec.late_minutes == 20 and rec.early_minutes == 0
    assert rec.worked_minutes == 465 - 30 and rec.overtime_minutes == 0  # span 7h45m, 30 min break


def test_timezone_conversion(app, att):
    with app.app_context():
        org = db.session.get(Organization, att["org_a"])
        org.timezone = "Africa/Nairobi"  # UTC+3
        db.session.commit()
    rec = _set(app, att["client_a"], att["worker"], MON, "08:15", "17:00")
    assert rec.clock_in_at.replace(tzinfo=timezone.utc) == datetime(2026, 11, 16, 5, 15, tzinfo=timezone.utc)
    assert rec.late_minutes == 15


def test_recorded_breaks_replace_default_break(app, att):
    with app.app_context():
        rec = AttendanceRecord(organization_id=att["org_a"], employee_id=att["worker"], work_date=MON,
                               clock_in_at=datetime(2026, 11, 16, 8, 0, tzinfo=timezone.utc),
                               clock_out_at=datetime(2026, 11, 16, 17, 0, tzinfo=timezone.utc))
        from app.models import AttendanceBreak
        rec.breaks.append(AttendanceBreak(organization_id=att["org_a"], start_at=datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc),
                                          end_at=datetime(2026, 11, 16, 12, 25, tzinfo=timezone.utc)))
        db.session.add(rec)
        db.session.flush()
        svc.recalculate(rec, db.session.get(Organization, att["org_a"]))
        assert rec.break_minutes == 25 and rec.worked_minutes == 515 and rec.overtime_minutes == 35


def test_manual_validation(app, att):
    ca = att["client_a"]
    r = ca.post(f"/app/attendance/employees/{att['worker']}/edit", follow_redirects=True,
                data={"work_date": (date.today() + timedelta(days=3)).isoformat(), "clock_in": "08:00", "clock_out": ""})
    assert b"future date" in r.data
    r = ca.post(f"/app/attendance/employees/{att['worker']}/edit", follow_redirects=True,
                data={"work_date": "2019-06-03", "clock_in": "08:00", "clock_out": "17:00"})
    assert b"outside this person" in r.data
    r = ca.post(f"/app/attendance/employees/{att['worker']}/edit", follow_redirects=True,
                data={"work_date": MON.isoformat(), "clock_in": "", "clock_out": ""})
    assert b"Enter a clock-in or clock-out" in r.data


# ---------------------------------------------------------------- Ghana holidays
def test_ghana_holiday_rules():
    assert easter_sunday(2026) == date(2026, 4, 5) and easter_sunday(2025) == date(2025, 4, 20)
    h26 = {h["name"]: h for h in proposed_holidays(2026)}
    assert h26["Constitution Day"]["observed"] == date(2026, 1, 9)        # Wed → Fri (official)
    assert h26["Republic Day"]["observed"] == date(2026, 7, 3)            # Wed → Fri (official)
    assert h26["New Year's Day"]["observed"] == date(2026, 1, 1)          # not moved (official)
    assert h26["Founder's Day"]["observed"] == date(2026, 9, 21)
    assert h26["Farmers' Day"]["observed"] == date(2026, 12, 4)
    assert h26["Good Friday"]["observed"] == date(2026, 4, 3) and h26["Easter Monday"]["observed"] == date(2026, 4, 6)
    assert h26["Boxing Day"]["observed"] == date(2026, 12, 26)            # exempt from substitution
    h25 = {h["name"]: h for h in proposed_holidays(2025)}
    assert h25["Republic Day"]["observed"] == date(2025, 7, 4)            # official 2025 observance
    assert h25["Founder's Day"]["observed"] == date(2025, 9, 22)          # Sun → Mon (official)
    assert h25["May Day (Workers' Day)"]["observed"] == date(2025, 5, 1)  # before Act 1142: not moved
    assert "Eid-ul-Fitr" not in h26 and len(h26) == 11                    # lunar holidays added by HR


def test_load_holidays_and_holiday_work(app, att):
    ca = att["client_a"]
    r = ca.post("/app/attendance/holidays/load", data={"year": 2026}, follow_redirects=True)
    assert b"11 public holiday(s) added" in r.data
    r = ca.post("/app/attendance/holidays/load", data={"year": 2026}, follow_redirects=True)
    assert b"already loaded" in r.data
    html = ca.get("/app/attendance/holidays?year=2026").get_data(as_text=True)
    assert "Constitution Day" in html and "Falls on Wed 07 Jan; observed Fri 09 Jan" in html
    rec = _set(app, ca, att["worker"], date(2026, 9, 21), "08:00", "12:00")  # Founder's Day (Monday)
    assert rec.status == "holiday_work" and rec.overtime_minutes == 240
    reg = ca.get("/app/attendance/?date=2026-09-21").get_data(as_text=True)
    assert "Founder&#39;s Day" in reg and ">Holiday<" in reg
    # removing the holiday recalculates stored attendance
    with app.app_context():
        hid = db.session.scalar(db.select(Holiday.id).where(Holiday.date == date(2026, 9, 21)))
    ca.post(f"/app/attendance/holidays/{hid}/delete")
    with app.app_context():
        rec = db.session.get(AttendanceRecord, rec.id)
        assert rec.status == "present" and rec.overtime_minutes == 0 and rec.early_minutes == 300


def test_custom_holiday_and_country_without_calendar(app, att):
    cb = att["client_b"]
    with app.app_context():
        db.session.get(Organization, att["org_b"]).country_code = "GB"
        db.session.commit()
    r = cb.post("/app/attendance/holidays/load", data={"year": 2026}, follow_redirects=True)
    assert b"No built-in public-holiday calendar" in r.data
    r = cb.post("/app/attendance/holidays", data={"date": "2026-03-20", "name": "Eid-ul-Fitr", "kind": "statutory"},
                follow_redirects=True)
    assert b"Eid-ul-Fitr added" in r.data
    with app.app_context():
        assert db.session.scalars(db.select(Holiday)).one().kind == "statutory"


# ---------------------------------------------------------------- self-service clocking
def test_self_service_clock_cycle(app, att):
    c = _link(app, att["org_a"], att["worker"], "wole@alpha.example.com", "employee")
    assert b"Clock in" in c.get("/app/attendance/me").data
    r = c.post("/app/attendance/me/clock", data={"action": "in"}, follow_redirects=True)
    assert b"Clocked in at" in r.data
    r = c.post("/app/attendance/me/clock", data={"action": "in"}, follow_redirects=True)
    assert b"already clocked in" in r.data
    c.post("/app/attendance/me/clock", data={"action": "break_start"})
    assert b"On break since" in c.get("/app/attendance/me").data
    c.post("/app/attendance/me/clock", data={"action": "break_end"})
    r = c.post("/app/attendance/me/clock", data={"action": "out"}, follow_redirects=True)
    assert b"Clocked out at" in r.data
    with app.app_context():
        rec = db.session.scalars(db.select(AttendanceRecord).where(AttendanceRecord.employee_id == att["worker"])).one()
        assert rec.clock_in_at and rec.clock_out_at and len(rec.breaks) == 1 and rec.source == "web"
        assert rec.clock_in_ip == "127.0.0.1"
        acts = set(db.session.scalars(db.select(AuditLog.action)).all())
        assert {"attendance.in", "attendance.break_start", "attendance.break_end", "attendance.out"} <= acts
    r = c.post("/app/attendance/me/clock", data={"action": "in"}, follow_redirects=True)
    assert b"already clocked out today" in r.data
    assert c.post("/app/attendance/me/clock", data={"action": "explode"}).status_code == 400


def test_unlinked_user_cannot_clock(app, att):
    c = member_client(app, "efua@alpha.example.com")  # employee role, no employee record link
    assert b"not linked to an employee record" in c.get("/app/attendance/me").data
    assert c.post("/app/attendance/me/clock", data={"action": "in"}).status_code == 403
    assert c.get("/app/attendance/").status_code == 403  # no team permission


def test_suspended_employee_cannot_clock(app, att):
    c = _link(app, att["org_a"], att["worker"], "wole@alpha.example.com", "employee")
    att["client_a"].post(f"/app/employees/{att['worker']}/status", data={"action": "suspension", "effective_date": "2026-11-01"})
    r = c.post("/app/attendance/me/clock", data={"action": "in"}, follow_redirects=True)
    assert b"not available for your current employment status" in r.data


# ---------------------------------------------------------------- corrections
def test_correction_request_and_supervisor_approval(app, att):
    worker = _link(app, att["org_a"], att["worker"], "wole@alpha.example.com", "employee")
    sup = _link(app, att["org_a"], att["sup"], "sena@alpha.example.com", "supervisor")
    r = worker.post("/app/attendance/me/corrections", data={"work_date": MON.isoformat(), "clock_in": "08:05",
                                                            "clock_out": "17:10", "reason": "Reader was offline"},
                    follow_redirects=True)
    assert b"sent for approval" in r.data
    r = worker.post("/app/attendance/me/corrections", data={"work_date": MON.isoformat(), "clock_in": "08:00",
                                                            "clock_out": "", "reason": "Again please"}, follow_redirects=True)
    assert b"already have a pending correction" in r.data
    with app.app_context():
        c = db.session.scalars(db.select(AttendanceCorrection)).one()
        sup_uid = db.session.get(Employee, att["sup"]).user_id
        assert db.session.scalar(db.select(db.func.count(Notification.id)).where(Notification.user_id == sup_uid)) == 1
    html = sup.get("/app/attendance/corrections").get_data(as_text=True)
    assert "Wole Worker" in html and "Reader was offline" in html
    assert worker.post(f"/app/attendance/corrections/{c.id}/approve", data={"note": ""}).status_code == 403
    r = sup.post(f"/app/attendance/corrections/{c.id}/approve", data={"note": "OK"}, follow_redirects=True)
    assert b"approved and applied" in r.data
    with app.app_context():
        rec = db.session.scalar(db.select(AttendanceRecord).where(AttendanceRecord.employee_id == att["worker"]))
        assert rec.source == "correction" and rec.worked_minutes == 485 and "Reader was offline" in rec.notes
        assert db.session.get(AttendanceCorrection, c.id).status == "approved"
    r = sup.post(f"/app/attendance/corrections/{c.id}/reject", data={"note": ""}, follow_redirects=True)
    assert b"already been reviewed" in r.data


def test_correction_scope_rejection_and_cancel(app, att):
    worker = _link(app, att["org_a"], att["worker"], "wole@alpha.example.com", "employee")
    unrelated = _link(app, att["org_a"], att["other"], "ola@alpha.example.com", "supervisor")
    worker.post("/app/attendance/me/corrections", data={"work_date": MON.isoformat(), "clock_in": "08:00",
                                                        "clock_out": "17:00", "reason": "Forgot to clock"})
    with app.app_context():
        cid = db.session.scalar(db.select(AttendanceCorrection.id))
    assert "Wole Worker" not in unrelated.get("/app/attendance/corrections").get_data(as_text=True)
    assert unrelated.post(f"/app/attendance/corrections/{cid}/approve", data={"note": ""}).status_code == 404
    r = att["client_a"].post(f"/app/attendance/corrections/{cid}/reject", data={"note": "No evidence"}, follow_redirects=True)
    assert b"rejected" in r.data
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(AttendanceRecord.id))) == 0
    worker.post("/app/attendance/me/corrections", data={"work_date": (MON - timedelta(days=1)).isoformat(),
                                                        "clock_in": "08:00", "clock_out": "", "reason": "Second try"})
    with app.app_context():
        cid2 = db.session.scalar(db.select(AttendanceCorrection.id).where(AttendanceCorrection.status == "pending"))
    worker.post(f"/app/attendance/me/corrections/{cid2}/cancel")
    with app.app_context():
        assert db.session.get(AttendanceCorrection, cid2).status == "cancelled"
    r = worker.post("/app/attendance/me/corrections", data={"work_date": "2025-01-06", "clock_in": "08:00",
                                                            "clock_out": "", "reason": "Too old"}, follow_redirects=True)
    assert b"last 60 days" in r.data


# ---------------------------------------------------------------- register & reports
def test_register_states_and_scope(app, att):
    ca = att["client_a"]
    _set(app, ca, att["worker"], MON, "08:30", "17:00")
    html = ca.get(f"/app/attendance/?date={MON.isoformat()}").get_data(as_text=True)
    assert "Wole Worker" in html and ">Late<" in html and ">Absent<" in html  # Sena & Ola have no record
    rest = ca.get(f"/app/attendance/?date={SAT.isoformat()}").get_data(as_text=True)
    table = rest.split("table-wrap", 1)[1]
    assert ">Rest day<" in table and ">Absent<" not in table
    only_absent = ca.get(f"/app/attendance/?date={MON.isoformat()}&state=absent").get_data(as_text=True)
    assert "Wole Worker" not in only_absent.split("table-wrap", 1)[1] and "Ola Other" in only_absent
    sup = _link(app, att["org_a"], att["sup"], "sena@alpha.example.com", "supervisor")
    html = sup.get(f"/app/attendance/?date={MON.isoformat()}").get_data(as_text=True)
    assert "Wole Worker" in html and "Ola Other" not in html
    assert sup.get(f"/app/attendance/employees/{att['other']}").status_code == 404
    assert sup.get(f"/app/attendance/employees/{att['worker']}/edit").status_code == 403  # no manage


def test_period_report_and_csv(app, att):
    ca = att["client_a"]
    for d, cin, cout in ((MON, "08:30", "17:00"), (MON + timedelta(days=1), "08:00", "19:00"),
                         (MON + timedelta(days=2), "08:00", "16:00")):
        _set(app, ca, att["worker"], d, cin, cout)
    with app.app_context():
        from flask_login import login_user
        from app.models import User
        with app.test_request_context():
            admin = db.session.get(User, att["admin_a"])
            login_user(admin)
            from app.tenancy import set_tenant
            set_tenant(att["org_a"])
            rows = {r["employee"].id: r for r in svc.period_summary(admin, admin.organization, MON, MON + timedelta(days=4))}
    w = rows[att["worker"]]
    assert (w["scheduled"], w["present"], w["absent"], w["late"], w["late_minutes"]) == (5, 3, 2, 1, 30)
    assert w["early"] == 1 and w["early_minutes"] == 60 and w["overtime_minutes"] == 120 and w["rate"] == 60
    r = ca.get(f"/app/attendance/reports?from={MON}&to={MON + timedelta(days=4)}&format=csv")
    text = r.data.decode("utf-8-sig")
    assert r.mimetype == "text/csv" and "Wole Worker" in text and ",5,3,60,1,30,2,1,60," in text
    assert b"Attendance report" in ca.get(f"/app/attendance/reports?from={MON}&to={MON + timedelta(days=4)}").data


# ---------------------------------------------------------------- schedules
def test_schedule_validation_and_default(app, att):
    ca = att["client_a"]
    r = _schedule(ca, name="Bad", start="08:00", end="09:00", brk=90, default=False)
    assert b"break must be shorter" in r.data
    r = ca.post("/app/attendance/schedules/new", data={"name": "No days", "start_time": "08:00", "end_time": "17:00",
                                                       "break_minutes": 60, "late_grace_minutes": 10, "early_grace_minutes": 10,
                                                       "overtime_threshold_minutes": 30})
    assert b"at least one working day" in r.data
    _schedule(ca, name="Six day", days=("0", "1", "2", "3", "4", "5"), default=True)
    with app.app_context():
        defaults = db.session.scalars(db.select(WorkSchedule.name).where(WorkSchedule.is_default.is_(True))).all()
        assert defaults == ["Six day"]
    assert "Mon–Sat" in ca.get("/app/attendance/schedules").get_data(as_text=True)


def test_assignment_by_department_and_recalculation(app, att):
    ca = att["client_a"]
    rec = _set(app, ca, att["worker"], MON, "09:05", "18:00")
    assert rec.late_minutes == 65
    _schedule(ca, name="Late start", start="09:00", end="18:00", default=False)
    with app.app_context():
        sid = db.session.scalar(db.select(WorkSchedule.id).where(WorkSchedule.name == "Late start"))
        acad = db.session.scalar(db.select(db.text("id FROM departments WHERE code = 'ACAD'")))
        db.session.get(Employee, att["worker"]).department_id = acad
        db.session.commit()
    r = ca.post("/app/attendance/schedules/assign", data={"schedule_id": sid, "department_id": acad, "employee_id": "",
                                                          "start_date": "2026-11-01", "end_date": ""}, follow_redirects=True)
    assert b"assigned to 1 employee" in r.data
    with app.app_context():
        rec = db.session.get(AttendanceRecord, rec.id)
        assert rec.late_minutes == 0 and rec.schedule_id == sid  # recalculated against the new shift
    # a later assignment closes the earlier open-ended one
    with app.app_context():
        std = db.session.scalar(db.select(WorkSchedule.id).where(WorkSchedule.name == "Standard"))
    ca.post("/app/attendance/schedules/assign", data={"schedule_id": std, "department_id": "", "employee_id": att["worker"],
                                                      "start_date": "2026-12-01", "end_date": ""})
    with app.app_context():
        rows = db.session.scalars(db.select(ScheduleAssignment).where(ScheduleAssignment.employee_id == att["worker"])
                                  .order_by(ScheduleAssignment.start_date)).all()
        assert rows[0].end_date == date(2026, 11, 30) and rows[1].end_date is None


# ---------------------------------------------------------------- devices
def _register_device(client, **data):
    base = {"name": "Gate", "vendor": "zkteco_adms", "serial_number": "", "location": "", "allowed_ips": ""}
    base.update(data)
    return client.post("/app/attendance/devices/new", data=base)


def test_zkteco_adms_push(app, att):
    ca = att["client_a"]
    ca.post(f"/app/employees/{att['worker']}/edit", data=__import__("tests.conftest", fromlist=["x"]).employee_payload(
        first_name="Wole", last_name="Worker", hire_date="2020-01-01", supervisor_id=att["sup"], biometric_id="12"))
    r = _register_device(ca, serial_number="CKJG201760123")
    assert b"Cloud Server Setting" in r.data
    dev = app.test_client()  # the terminal: no session, no CSRF token
    r = dev.get("/iclock/cdata?SN=CKJG201760123&options=all&pushver=2.4.1")
    assert r.status_code == 200 and b"GET OPTION FROM: CKJG201760123" in r.data
    body = "12\t2026-11-16 08:21:44\t0\t1\t0\t0\n12\t2026-11-16 17:02:10\t1\t1\t0\t0\n99\t2026-11-16 08:00:00\t0\t1\n"
    r = dev.post("/iclock/cdata?SN=CKJG201760123&table=ATTLOG&Stamp=1", data=body, content_type="text/plain")
    assert r.status_code == 200 and r.data == b"OK: 3"
    r = dev.post("/iclock/cdata?SN=CKJG201760123&table=ATTLOG&Stamp=2", data=body, content_type="text/plain")
    assert r.data == b"OK: 3"  # resent → duplicates ignored
    with app.app_context():
        rec = db.session.scalar(db.select(AttendanceRecord).where(AttendanceRecord.employee_id == att["worker"]))
        assert rec.source == "device" and rec.late_minutes == 21 and rec.worked_minutes == 460  # 520 − 60 break
        assert db.session.scalar(db.select(db.func.count(AttendancePunch.id))) == 3
        assert db.session.scalar(db.select(db.func.count(AttendancePunch.id)).where(AttendancePunch.employee_id.is_(None))) == 1
        assert db.session.scalars(db.select(BiometricDevice)).one().last_seen_at is not None
    assert dev.get("/iclock/getrequest?SN=CKJG201760123").data == b"OK"
    assert dev.get("/iclock/cdata?SN=UNKNOWN1").status_code == 403
    html = ca.get("/app/attendance/devices").get_data(as_text=True)
    assert "Unmatched time-clock IDs" in html and ">99<" in html
    # assign id 99 to Ola, reprocess → matched
    ca.post(f"/app/employees/{att['other']}/edit", data=__import__("tests.conftest", fromlist=["x"]).employee_payload(
        first_name="Ola", last_name="Other", hire_date="2020-01-01", biometric_id="99"))
    r = ca.post("/app/attendance/devices/reprocess", follow_redirects=True)
    assert b"1 previously unmatched punch(es) linked" in r.data


def test_device_security_controls(app, att):
    ca = att["client_a"]
    _register_device(ca, serial_number="SN-LOCKED", allowed_ips="10.9.8.7")
    dev = app.test_client()
    assert dev.get("/iclock/cdata?SN=SN-LOCKED").status_code == 403  # IP not on the allow-list
    assert dev.get("/iclock/cdata?SN=SN-LOCKED", environ_base={"REMOTE_ADDR": "10.9.8.7"}).status_code == 200
    with app.app_context():
        did = db.session.scalar(db.select(BiometricDevice.id))
    ca.post(f"/app/attendance/devices/{did}/disable")
    assert dev.get("/iclock/cdata?SN=SN-LOCKED", environ_base={"REMOTE_ADDR": "10.9.8.7"}).status_code == 403
    r = _register_device(ca, serial_number="SN-LOCKED")
    assert b"already registered" in r.data
    r = _register_device(ca, name="No SN")
    assert b"serial number is required" in r.data


def test_rest_api_device(app, att):
    from tests.conftest import employee_payload
    ca = att["client_a"]
    ca.post(f"/app/employees/{att['worker']}/edit", data=employee_payload(
        first_name="Wole", last_name="Worker", hire_date="2020-01-01", supervisor_id=att["sup"], biometric_id="A-7"))
    r = _register_device(ca, name="Face terminal", vendor="api")
    token = __import__("re").search(r'id="device-token" type="text" readonly value="([^"]+)"', r.get_data(as_text=True)).group(1)
    api = app.test_client()
    payload = {"punches": [{"user_id": "A-7", "timestamp": "2026-11-16T07:50:00", "direction": "in"},
                           {"user_id": "A-7", "timestamp": "2026-11-16 16:00", "direction": "check-out"},
                           {"user_id": "A-7", "timestamp": "not a date"}]}
    r = api.post("/api/v1/attendance/punches", json=payload, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200 and r.json["stored"] == 2 and r.json["records"] == 1 and len(r.json["errors"]) == 1
    with app.app_context():
        rec = db.session.scalar(db.select(AttendanceRecord).where(AttendanceRecord.employee_id == att["worker"]))
        assert rec.early_minutes == 60 and rec.source == "device"
    assert api.post("/api/v1/attendance/punches", json=payload, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert api.post("/api/v1/attendance/punches", json=payload).status_code == 401
    assert api.post("/api/v1/attendance/punches", json={"bad": 1}, headers={"Authorization": f"Bearer {token}"}).status_code == 400
    # rotate → old token rejected
    with app.app_context():
        did = db.session.scalar(db.select(BiometricDevice.id))
    ca.post(f"/app/attendance/devices/{did}/rotate")
    assert api.post("/api/v1/attendance/punches", json=payload, headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_device_punches_do_not_override_manual_times(app, att):
    from tests.conftest import employee_payload
    ca = att["client_a"]
    ca.post(f"/app/employees/{att['worker']}/edit", data=employee_payload(
        first_name="Wole", last_name="Worker", hire_date="2020-01-01", supervisor_id=att["sup"], biometric_id="12"))
    _set(app, ca, att["worker"], MON, "08:00", "17:00")
    _register_device(ca, serial_number="SN1")
    app.test_client().post("/iclock/cdata?SN=SN1&table=ATTLOG", data="12\t2026-11-16 07:00:00\t0\t1\n",
                           content_type="text/plain")
    with app.app_context():
        rec = db.session.scalar(db.select(AttendanceRecord).where(AttendanceRecord.employee_id == att["worker"]))
        assert rec.clock_in_at.replace(tzinfo=timezone.utc).hour == 8 and rec.source == "manual"


def test_csv_import_zkteco_export_and_employee_numbers(app, att):
    from tests.conftest import employee_payload
    ca = att["client_a"]
    ca.post(f"/app/employees/{att['worker']}/edit", data=employee_payload(
        first_name="Wole", last_name="Worker", hire_date="2020-01-01", supervisor_id=att["sup"], biometric_id="12"))
    zk = b"AC-No.,Name,Time,State\n12,Wole,16/11/2026 07:59,C/In\n12,Wole,16/11/2026 17:01,C/Out\n77,Nobody,16/11/2026 08:00,C/In\n"
    r = ca.post("/app/attendance/devices/import", content_type="multipart/form-data", follow_redirects=True,
                data={"file": (io.BytesIO(zk), "attlog.csv"), "device_id": ""})
    assert b"Imported 3 punch(es) into 1 attendance record(s)" in r.data and b"1 unmatched" in r.data
    with app.app_context():
        ola_no = db.session.get(Employee, att["other"]).employee_number
    by_number = f"employee_number;date;clock\n{ola_no};2026-11-16;08:40\n{ola_no};2026-11-16;17:00\nXX-9;2026-11-16;08:00\n".encode()
    r = ca.post("/app/attendance/devices/import", content_type="multipart/form-data", follow_redirects=True,
                data={"file": (io.BytesIO(by_number), "hr.csv"), "device_id": ""})
    assert b"Imported 2 punch(es)" in r.data and b"unknown employee number XX-9" in r.data
    with app.app_context():
        rec = db.session.scalar(db.select(AttendanceRecord).where(AttendanceRecord.employee_id == att["other"]))
        assert rec.late_minutes == 40
        assert db.session.get(Employee, att["other"]).biometric_id is None  # employee data untouched
    r = ca.post("/app/attendance/devices/import", content_type="multipart/form-data", follow_redirects=True,
                data={"file": (io.BytesIO(b"foo,bar\n1,2\n"), "x.csv"), "device_id": ""})
    assert b"Columns needed" in r.data


# ---------------------------------------------------------------- permissions & isolation
def test_management_pages_require_manage(app, att):
    sup = _link(app, att["org_a"], att["sup"], "sena@alpha.example.com", "supervisor")
    for path in ("/app/attendance/schedules", "/app/attendance/holidays", "/app/attendance/devices",
                 "/app/attendance/schedules/new", "/app/attendance/devices/new"):
        assert sup.get(path).status_code == 403, path
    for path in ("/app/attendance/", "/app/attendance/corrections", "/app/attendance/reports"):
        assert sup.get(path).status_code == 200, path


def test_attendance_tenant_isolation(app, att):
    ca, cb = att["client_a"], att["client_b"]
    _set(app, ca, att["worker"], MON, "08:00", "17:00")
    worker = _link(app, att["org_a"], att["worker"], "wole@alpha.example.com", "employee")
    worker.post("/app/attendance/me/corrections", data={"work_date": (MON - timedelta(days=1)).isoformat(),
                                                        "clock_in": "08:00", "clock_out": "", "reason": "Forgot"})
    _register_device(ca, serial_number="ALPHA-SN")
    ca.post("/app/attendance/holidays", data={"date": "2026-12-31", "name": "Alpha retreat", "kind": "organization"})
    with app.app_context():
        cid = db.session.scalar(db.select(AttendanceCorrection.id))
        did = db.session.scalar(db.select(BiometricDevice.id))
        hid = db.session.scalar(db.select(Holiday.id))
        sid = db.session.scalar(db.select(WorkSchedule.id))
    for path in (f"/app/attendance/employees/{att['worker']}", f"/app/attendance/employees/{att['worker']}/edit?date={MON}",
                 f"/app/attendance/schedules/{sid}/edit"):
        assert cb.get(path).status_code == 404, path
    for path, data in ((f"/app/attendance/corrections/{cid}/approve", {"note": ""}), (f"/app/attendance/devices/{did}/disable", {}),
                       (f"/app/attendance/holidays/{hid}/delete", {}), (f"/app/attendance/schedules/{sid}/archive", {}),
                       (f"/app/attendance/employees/{att['worker']}/delete", {"date": MON.isoformat()})):
        assert cb.post(path, data=data).status_code == 404, path
    for path in ("/app/attendance/?date=" + MON.isoformat(), "/app/attendance/corrections", "/app/attendance/devices",
                 "/app/attendance/holidays?year=2026", f"/app/attendance/reports?from={MON}&to={MON}"):
        body = cb.get(path).get_data(as_text=True)
        assert "Wole Worker" not in body and "ALPHA-SN" not in body and "Alpha retreat" not in body, path
    # Beta's device cannot inject punches for Alpha's employees
    _register_device(cb, serial_number="BETA-SN")
    with app.app_context():
        db.session.get(Employee, att["worker"]).biometric_id = "12"
        db.session.commit()
    app.test_client().post("/iclock/cdata?SN=BETA-SN&table=ATTLOG", data="12\t2026-11-17 08:00:00\t0\t1\n",
                           content_type="text/plain")
    with app.app_context():
        p = db.session.scalars(db.select(AttendancePunch)).one()
        assert p.organization_id == att["org_b"] and p.employee_id is None
        assert db.session.scalar(db.select(db.func.count(AttendanceRecord.id)).where(
            AttendanceRecord.employee_id == att["worker"], AttendanceRecord.work_date == MON + timedelta(days=1))) == 0


def test_dashboard_attendance_card(app, att):
    html = att["client_a"].get("/app/").get_data(as_text=True)
    assert "Today&#39;s attendance" in html or "Today's attendance" in html
    emp_html = member_client(app, "efua@alpha.example.com").get("/app/").get_data(as_text=True)
    assert "Today&#39;s attendance" not in emp_html and "Today's attendance" not in emp_html
