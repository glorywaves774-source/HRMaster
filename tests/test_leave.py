"""Stage 7: leave management."""
import io
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.extensions import db
from app.models import (AuditLog, Employee, LeaveAdjustment, LeaveRequest, LeaveType, Notification, Organization, User)
from app.services import leave as svc
from tests.conftest import add_employee, add_member, member_client

TODAY = date.today()
PDF = b"%PDF-1.4\n%%EOF"


def monday(weeks_ahead=2):
    d = TODAY + timedelta(days=7 * weeks_ahead)
    return d - timedelta(days=d.weekday())


def _link(app, org_id, emp_id, email, role):
    uid = add_member(app, org_id, email, role)
    with app.app_context():
        db.session.get(Employee, emp_id).user_id = uid
        db.session.commit()
    return member_client(app, email)


def _type(app, code):
    with app.app_context():
        return db.session.scalar(db.select(LeaveType).where(LeaveType.code == code))


@pytest.fixture
def lv(app, two_tenants):
    ca = two_tenants["client_a"]
    r = ca.post("/app/leave/types/load-defaults", follow_redirects=True)
    assert b"7 leave type(s) added" in r.data
    ca.post("/app/attendance/schedules/new", data={"name": "Std", "start_time": "08:00", "end_time": "17:00",
                                                   "break_minutes": 60, "working_days": ["0", "1", "2", "3", "4"],
                                                   "late_grace_minutes": 10, "early_grace_minutes": 10,
                                                   "overtime_threshold_minutes": 30, "is_default": "y"})
    mgr = add_employee(app, ca, first_name="Mary", last_name="Manager", gender="female", hire_date="2018-01-08")
    wk = add_employee(app, ca, first_name="Wendy", last_name="Worker", gender="female", hire_date="2020-01-06",
                      supervisor_id=mgr)
    man = add_employee(app, ca, first_name="Mike", last_name="Male", gender="male", hire_date="2020-01-06",
                       supervisor_id=mgr)
    c_mgr = _link(app, two_tenants["org_a"], mgr, "mary@alpha.example.com", "supervisor")
    c_wk = _link(app, two_tenants["org_a"], wk, "wendy@alpha.example.com", "employee")
    c_man = _link(app, two_tenants["org_a"], man, "mike@alpha.example.com", "employee")
    add_member(app, two_tenants["org_a"], "hr@alpha.example.com", "hr_manager")
    c_hr = member_client(app, "hr@alpha.example.com")
    return {**two_tenants, "mgr": mgr, "wk": wk, "man": man, "c_mgr": c_mgr, "c_wk": c_wk, "c_man": c_man, "c_hr": c_hr}


def apply(client, app, code, start, end, **extra):
    t = _type(app, code)
    data = {"leave_type_id": t.id, "start_date": start.isoformat(), "end_date": end.isoformat(), "reason": "Family",
            "relief_employee_id": "", "contact_during_leave": ""}
    data.update(extra)
    return client.post("/app/leave/me", data=data, content_type="multipart/form-data", follow_redirects=True)


def last_request(app):
    with app.app_context():
        return db.session.scalars(db.select(LeaveRequest).order_by(LeaveRequest.id.desc())).first()


# ---------------------------------------------------------------- policy & calculations
def test_ghana_defaults(app, lv):
    with app.app_context():
        types = {t.code: t for t in db.session.scalars(db.select(LeaveType))}
        assert types["ANNUAL"].annual_entitlement == 15 and types["ANNUAL"].unit == "working_days"
        assert types["MATERNITY"].unit == "calendar_days" and types["MATERNITY"].gender == "female"
        assert types["MATERNITY"].max_days_per_request == 98 and "Act 651" in types["MATERNITY"].legal_note
        assert types["UNPAID"].paid is False and types["PATERNITY"].gender == "male"
    r = lv["client_a"].post("/app/leave/types/load-defaults", follow_redirects=True)
    assert b"already set up" in r.data
    with app.app_context():
        db.session.get(Organization, lv["org_b"]).country_code = "NG"
        db.session.commit()
    r = lv["client_b"].post("/app/leave/types/load-defaults", follow_redirects=True)
    assert b"available for Ghana" in r.data


def test_entitlement_rules(app, lv):
    with app.app_context():
        annual = db.session.scalar(db.select(LeaveType).where(LeaveType.code == "ANNUAL"))
        e = Employee(hire_date=date(2026, 7, 15))
        assert svc.entitlement(e, annual, 2026) == Decimal("7.5")       # Jul–Dec = 6/12 of 15
        assert svc.entitlement(e, annual, 2027) == 15
        assert svc.entitlement(e, annual, 2025) == 0
        annual.eligible_after_months = 12                                 # Act 651 strict reading
        e2 = Employee(hire_date=date(2026, 3, 1))
        assert svc.entitlement(e2, annual, 2026) == 0
        assert svc.entitlement(e2, annual, 2027) == Decimal("12.5")      # from Mar 2027: 10/12
        annual.eligible_after_months, annual.accrual = 0, "monthly"
        old = Employee(hire_date=date(2019, 1, 1))
        assert svc.entitlement(old, annual, 2026, today=date(2026, 4, 10)) == 5   # 4 months accrued
        assert svc.entitlement(old, annual, 2025, today=date(2026, 4, 10)) == 15  # past year fully accrued
        db.session.rollback()


def test_day_counting(app, lv):
    with app.app_context():
        annual = db.session.scalar(db.select(LeaveType).where(LeaveType.code == "ANNUAL"))
        mat = db.session.scalar(db.select(LeaveType).where(LeaveType.code == "MATERNITY"))
        wk = db.session.get(Employee, lv["wk"])
        assert svc.count_days(wk, annual, date(2026, 11, 16), date(2026, 11, 22), None) == {2026: 5}  # Mon–Sun
        from app.models import Holiday
        db.session.add(Holiday(organization_id=lv["org_a"], date=date(2026, 11, 18), name="Org day"))
        db.session.flush()
        assert svc.count_days(wk, annual, date(2026, 11, 16), date(2026, 11, 20), None) == {2026: 4}
        assert sum(svc.count_days(wk, mat, date(2026, 3, 2), date(2026, 5, 24), None).values()) == 84  # 12 weeks
        split = svc.count_days(wk, annual, date(2026, 12, 28), date(2027, 1, 8), None)
        assert split == {2026: 4, 2027: 6}  # Mon 28–Thu 31 Dec; Fri 1 Jan + Mon 4–Fri 8 Jan (no holidays loaded)
        db.session.rollback()


# ---------------------------------------------------------------- workflow
def test_apply_and_manager_approval(app, lv):
    start = monday(3)
    r = apply(lv["c_wk"], app, "ANNUAL", start, start + timedelta(days=2))
    assert b"request sent (3.0 working days)" in r.data
    req = last_request(app)
    assert req.status == "pending" and req.total_steps == 1
    with app.app_context():
        mgr_uid = db.session.get(Employee, lv["mgr"]).user_id
        assert db.session.scalar(db.select(db.func.count(Notification.id)).where(Notification.user_id == mgr_uid)) == 1
    assert b"12.0" in lv["c_wk"].get("/app/leave/me").data  # 15 − 3 pending
    assert "Wendy Worker" in lv["c_mgr"].get("/app/leave/approvals").get_data(as_text=True)
    assert lv["c_wk"].post(f"/app/leave/requests/{req.id}/approve", data={"note": ""}, follow_redirects=True).status_code == 200
    assert last_request(app).status == "pending"  # own request: refused
    r = lv["c_mgr"].post(f"/app/leave/requests/{req.id}/approve", data={"note": "Enjoy"}, follow_redirects=True)
    assert b"Approved." in r.data
    with app.app_context():
        req = db.session.get(LeaveRequest, req.id)
        assert req.status == "approved" and req.approvals[0].decided_by.email == "mary@alpha.example.com"
        b = svc.balance(req.employee, req.leave_type, start.year)
        assert (b.taken, b.pending, b.available) == (3, 0, 12)
        wk_uid = db.session.get(Employee, lv["wk"]).user_id
        assert db.session.scalar(db.select(Notification.title).where(Notification.user_id == wk_uid)
                                 .order_by(Notification.id.desc())) == "Leave approved"
        assert {"leave.requested", "leave.approved"} <= set(db.session.scalars(db.select(AuditLog.action)))


def test_two_step_hr_approval(app, lv):
    start = monday(3)
    apply(lv["c_wk"], app, "UNPAID", start, start + timedelta(days=1))
    req = last_request(app)
    assert req.total_steps == 2
    lv["c_mgr"].post(f"/app/leave/requests/{req.id}/approve", data={"note": ""})
    req = last_request(app)
    assert req.status == "pending" and req.current_step == 2
    main = lambda c: c.get("/app/leave/approvals").get_data(as_text=True).split('id="main"', 1)[1].split("toast-region", 1)[0]
    assert "Wendy Worker" not in main(lv["c_mgr"])
    lv["c_mgr"].post(f"/app/leave/requests/{req.id}/approve", data={"note": ""})
    assert last_request(app).status == "pending"  # manager cannot decide the HR step
    assert "Wendy Worker" in lv["c_hr"].get("/app/leave/approvals").get_data(as_text=True)
    lv["c_hr"].post(f"/app/leave/requests/{req.id}/approve", data={"note": ""})
    assert last_request(app).status == "approved"


def test_reject_requires_note_and_restores_balance(app, lv):
    start = monday(3)
    apply(lv["c_wk"], app, "ANNUAL", start, start + timedelta(days=4))
    req = last_request(app)
    r = lv["c_mgr"].post(f"/app/leave/requests/{req.id}/reject", data={"note": ""}, follow_redirects=True)
    assert b"give a reason" in r.data and last_request(app).status == "pending"
    lv["c_mgr"].post(f"/app/leave/requests/{req.id}/reject", data={"note": "Exams week"})
    assert last_request(app).status == "rejected"
    assert b"15.0" in lv["c_wk"].get("/app/leave/me").data


def test_no_manager_routes_to_hr(app, lv):
    start = monday(3)
    apply(lv["c_mgr"], app, "ANNUAL", start, start)  # Mary has no supervisor or department head
    req = last_request(app)
    with app.app_context():
        req = db.session.get(LeaveRequest, req.id)
        assert [a.role for a in req.approvals] == ["hr"]


def test_department_head_is_fallback_approver(app, lv):
    ca = lv["client_a"]
    from tests.conftest import make_department
    make_department(ca, "Science", "SCI", head=lv["mgr"])
    with app.app_context():
        e = db.session.get(Employee, lv["man"])
        e.supervisor_id = None
        e.department_id = db.session.scalar(db.text("SELECT id FROM departments WHERE code = 'SCI'"))
        db.session.commit()
    apply(lv["c_man"], app, "ANNUAL", monday(3), monday(3))
    with app.app_context():
        req = db.session.get(LeaveRequest, last_request(app).id)
        assert req.approvals[0].role == "manager" and req.approvals[0].approver_employee_id == lv["mgr"]


# ---------------------------------------------------------------- validation
def test_validation_rules(app, lv):
    c = lv["c_wk"]
    start = monday(3)
    # 60 days: more than 15 working days fall in one leave year even if the request crosses 31 December
    assert b"Not enough annual leave" in apply(c, app, "ANNUAL", start, start + timedelta(days=60)).data
    apply(c, app, "ANNUAL", start, start + timedelta(days=1))
    assert b"overlap another pending request" in apply(c, app, "ANNUAL", start + timedelta(days=1), start + timedelta(days=2)).data
    soon = TODAY + timedelta(days=2)
    assert b"days&#39; notice" in apply(c, app, "ANNUAL", soon, soon).data
    sat = start - timedelta(days=2)
    assert b"contain no working days" in apply(c, app, "COMPASSIONATE", sat, sat + timedelta(days=1)).data
    assert b"requires a supporting document" in apply(c, app, "SICK", start + timedelta(days=7), start + timedelta(days=7)).data
    assert b"Not a valid choice" in apply(lv["c_man"], app, "MATERNITY", start, start + timedelta(days=83)).data  # hidden
    with app.app_context():
        mike, mat = db.session.get(Employee, lv["man"]), db.session.scalar(db.select(LeaveType).where(LeaveType.code == "MATERNITY"))
        with pytest.raises(svc.LeaveError, match="only available to female"):
            svc.validate_request(mike, mat, start, start + timedelta(days=83), None, by_hr=True)
    assert b"limited to 5.0 working days" in apply(lv["c_man"], app, "PATERNITY", start, start + timedelta(days=7)).data
    old = TODAY - timedelta(days=20)
    assert b"recorded by HR" in apply(c, app, "COMPASSIONATE", old, old).data
    # leave types not available to a gender are hidden from the form
    assert "Paternity" not in c.get("/app/leave/me").get_data(as_text=True).split('id="leave_type_id"')[1].split("</select>")[0]


def test_sick_leave_with_certificate(app, lv):
    start = monday(3)
    r = apply(lv["c_wk"], app, "SICK", start, start, attachment=(io.BytesIO(PDF), "medical.pdf"))
    assert b"request sent" in r.data
    req = last_request(app)
    assert lv["c_mgr"].get(f"/app/leave/requests/{req.id}/attachment").data == PDF
    assert lv["c_man"].get(f"/app/leave/requests/{req.id}/attachment").status_code == 404
    r = apply(lv["c_wk"], app, "SICK", start + timedelta(days=1), start + timedelta(days=1),
              attachment=(io.BytesIO(b"MZ fake"), "medical.pdf"))
    assert b"does not match" in r.data


def test_maternity_calendar_days(app, lv):
    start = monday(4)
    r = apply(lv["c_wk"], app, "MATERNITY", start, start + timedelta(days=83), attachment=(io.BytesIO(PDF), "cert.pdf"))
    assert b"(84.0 calendar days)" in r.data
    assert last_request(app).total_steps == 2  # manager → HR


# ---------------------------------------------------------------- cancellation
def test_cancellation_rules(app, lv):
    start = monday(3)
    apply(lv["c_wk"], app, "ANNUAL", start, start)
    req = last_request(app)
    lv["c_wk"].post(f"/app/leave/requests/{req.id}/cancel", data={"reason": "Changed plans"})
    assert last_request(app).status == "cancelled"
    # HR records leave that has already started; the employee can't cancel it, HR can
    r = lv["c_hr"].post("/app/leave/record", content_type="multipart/form-data", follow_redirects=True, data={
        "employee_id": lv["wk"], "leave_type_id": _type(app, "ANNUAL").id, "start_date": (TODAY - timedelta(days=3)).isoformat(),
        "end_date": (TODAY + timedelta(days=1)).isoformat(), "reason": "", "relief_employee_id": ""})
    assert b"recorded for Wendy Worker" in r.data
    rec = last_request(app)
    assert rec.status == "approved"
    r = lv["c_wk"].post(f"/app/leave/requests/{rec.id}/cancel", data={"reason": ""}, follow_redirects=True)
    assert b"can only be cancelled by HR" in r.data
    lv["c_hr"].post(f"/app/leave/requests/{rec.id}/cancel", data={"reason": "Recalled"})
    assert last_request(app).status == "cancelled"


# ---------------------------------------------------------------- attendance integration
def test_approved_leave_shows_in_attendance(app, lv):
    past_mon = TODAY - timedelta(days=TODAY.weekday() + 7)
    lv["c_hr"].post("/app/leave/record", content_type="multipart/form-data", data={
        "employee_id": lv["wk"], "leave_type_id": _type(app, "UNPAID").id, "start_date": past_mon.isoformat(),
        "end_date": (past_mon + timedelta(days=1)).isoformat(), "reason": "", "relief_employee_id": ""})
    html = lv["client_a"].get(f"/app/attendance/?date={past_mon.isoformat()}").get_data(as_text=True)
    row = html.split("Wendy Worker", 1)[1].split("</tr>", 1)[0]
    assert ">On leave<" in row and "Unpaid leave" in row and ">Absent<" not in row
    csv_text = lv["client_a"].get(f"/app/attendance/reports?from={past_mon}&to={past_mon + timedelta(days=4)}&format=csv") \
        .data.decode("utf-8-sig")
    wendy = next(l for l in csv_text.splitlines() if "Wendy Worker" in l)
    assert wendy.endswith(",2,2")  # leave days, unpaid leave days
    assert ",3,0,0,0,0,3," in wendy  # scheduled 3 (leave excluded), present 0, rate 0%, late 0, late min 0, absent 3


# ---------------------------------------------------------------- balances, adjustments, carry-over
def test_adjustment_and_carry_over(app, lv):
    hr = lv["c_hr"]
    annual = _type(app, "ANNUAL")
    r = hr.post(f"/app/leave/balances/{lv['wk']}", data={"leave_type_id": annual.id, "year": TODAY.year - 1, "days": "-12",
                                                         "kind": "adjustment", "reason": "Taken before HRMaster+"},
                follow_redirects=True)
    assert b"adjusted by -12.0" in r.data
    r = hr.post("/app/leave/carry-over", data={"year": TODAY.year - 1}, follow_redirects=True)
    assert b"Carried unused leave" in r.data
    hr.post("/app/leave/carry-over", data={"year": TODAY.year - 1})  # idempotent
    with app.app_context():
        adj = db.session.scalars(db.select(LeaveAdjustment).where(LeaveAdjustment.kind == "carry_over",
                                                                  LeaveAdjustment.employee_id == lv["wk"])).all()
        assert len(adj) == 1 and adj[0].days == 3   # 15 − 12 = 3 (below the 5-day cap)
        mgr_adj = db.session.scalars(db.select(LeaveAdjustment).where(LeaveAdjustment.employee_id == lv["mgr"],
                                                                      LeaveAdjustment.kind == "carry_over")).one()
        assert mgr_adj.days == 5                     # capped at max_carry_over
    assert b"close a year that has ended" in hr.post("/app/leave/carry-over", data={"year": TODAY.year},
                                                     follow_redirects=True).data
    csv_text = hr.get(f"/app/leave/balances?year={TODAY.year}&format=csv").data.decode("utf-8-sig")
    assert "Wendy Worker" in csv_text and "Annual leave available" in csv_text


# ---------------------------------------------------------------- pages, permissions, isolation
def test_pages_and_permissions(app, lv):
    apply(lv["c_wk"], app, "ANNUAL", monday(3), monday(3))
    for path in ("/app/leave/", "/app/leave/calendar", "/app/leave/approvals"):
        assert lv["c_mgr"].get(path).status_code == 200, path
    cal = lv["c_mgr"].get(f"/app/leave/calendar?month={monday(3):%Y-%m}").get_data(as_text=True)
    assert "Wendy Worker" in cal and "lc-pending" in cal
    for path in ("/app/leave/", "/app/leave/calendar", "/app/leave/approvals"):
        assert lv["c_wk"].get(path).status_code == 403, path
    for path in ("/app/leave/balances", "/app/leave/types", "/app/leave/record"):
        assert lv["c_mgr"].get(path).status_code == 403, path
        assert lv["c_hr"].get(path).status_code == 200, path
    other = last_request(app)
    assert lv["c_man"].get(f"/app/leave/requests/{other.id}").status_code == 404  # colleague can't see it
    r = lv["c_hr"].post("/app/leave/types/new", data={"name": "Sabbatical", "code": "SAB", "color": "#000000", "unit": "working_days",
                                                      "accrual": "per_request", "gender": "any"})
    assert b"maximum days per request" in r.data


def test_leave_tenant_isolation(app, lv):
    apply(lv["c_wk"], app, "SICK", monday(3), monday(3), attachment=(io.BytesIO(PDF), "m.pdf"))
    req = last_request(app)
    cb = lv["client_b"]
    for path in (f"/app/leave/requests/{req.id}", f"/app/leave/requests/{req.id}/attachment",
                 f"/app/leave/balances/{lv['wk']}", f"/app/leave/types/{req.leave_type_id}/edit"):
        assert cb.get(path).status_code == 404, path
    for path in (f"/app/leave/requests/{req.id}/approve", f"/app/leave/requests/{req.id}/cancel",
                 f"/app/leave/types/{req.leave_type_id}/archive"):
        assert cb.post(path, data={"note": "x", "reason": "x"}).status_code == 404, path
    for path in ("/app/leave/", "/app/leave/calendar", "/app/leave/balances", "/app/leave/types", "/app/leave/approvals"):
        assert "Wendy Worker" not in cb.get(path).get_data(as_text=True), path
    # Beta cannot record leave against Alpha's types/employees
    r = cb.post("/app/leave/record", content_type="multipart/form-data", data={
        "employee_id": lv["wk"], "leave_type_id": req.leave_type_id, "start_date": TODAY.isoformat(),
        "end_date": TODAY.isoformat(), "reason": "", "relief_employee_id": ""})
    assert r.status_code == 404 or b"Not a valid choice" in r.data  # unknown employee in this tenant → 404
    assert last_request(app).id == req.id


def test_dashboard_leave_card(app, lv):
    apply(lv["c_wk"], app, "ANNUAL", monday(3), monday(3))
    assert "Requests waiting for you" in lv["c_mgr"].get("/app/").get_data(as_text=True)
    # employees get the self-service home, which shows their leave balance
    home = lv["c_wk"].get("/app/").get_data(as_text=True)
    assert "Annual leave" in home and "days left" in home
