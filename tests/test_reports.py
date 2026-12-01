"""Stage 16: reports & analytics — plan gate, RBAC and department scope, figures, small-group suppression,
exports (CSV/Excel/print), scheduled reports and tenant isolation."""
import html
import io
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from app.extensions import db
from app.models import (Application, ApplicationEvent, Appraisal, AppraisalCycle, AppraisalTemplate,
                        AttendanceRecord, AuditLog, Candidate, Department, Employee, LeaveRequest, LeaveType,
                        Nomination, Notification, Offer, Organization, PayrollLine, PayrollRun, ReportRun,
                        ReportSchedule, TrainingProgramme, TrainingSession, Vacancy, WorkSchedule)
from app.services import reports as svc
from tests.conftest import add_employee, add_member, member_client

YEAR = {"from": "2025-01-01", "to": "2025-12-31", "range": "custom"}
WEEK = {"from": "2025-03-10", "to": "2025-03-14", "range": "custom"}  # Mon–Fri, no Ghana public holiday


def _main(resp):
    return html.unescape(resp.get_data(as_text=True).split('id="main"', 1)[1])


def _set(app, model, id_, **fields):
    with app.app_context():
        o = db.session.get(model, id_)
        for k, v in fields.items():
            setattr(o, k, v)
        db.session.commit()


def _add(app, *objs):
    with app.app_context():
        for o in objs:
            db.session.add(o)
        db.session.commit()
        return [o.id for o in objs]


def _count(app, model, *where):
    with app.app_context():
        return len(db.session.scalars(db.select(model).where(*where).execution_options(skip_tenant_filter=True)).all())


def _charts(resp):
    """Chart specs embedded in data-chart attributes."""
    raw = resp.get_data(as_text=True)
    return {c["id"]: c for c in (json.loads(html.unescape(m)) for m in re.findall(r"data-chart='([^']*)'", raw))}


def _kpi(resp, label):
    m = re.search(r'<span class="stat-label">' + re.escape(label) + r'</span>\s*<div class="stat-value"[^>]*>([^<]*)</div>',
                  resp.get_data(as_text=True))
    assert m, f"KPI {label!r} not found"
    return html.unescape(m.group(1)).strip()


def _utc(d, h=8, m=0):
    return datetime.combine(d, time(h, m), tzinfo=timezone.utc)


@pytest.fixture
def data(app, two_tenants):
    """A small but complete organization (Alpha School, Business plan) with known figures for 2025."""
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _set(app, Organization, org, plan="business")
    ca.post("/app/departments/new", data={"name": "Operations", "code": "OPS"})
    ca.post("/app/departments/new", data={"name": "Finance", "code": "FIN"})
    with app.app_context():
        ops = db.session.scalar(db.select(Department.id).where(Department.code == "OPS"))
        fin = db.session.scalar(db.select(Department.id).where(Department.code == "FIN"))

    def emp(first, last, dept, gender, dob, hired, salary, **extra):
        eid = add_employee(app, ca, first_name=first, last_name=last, department_id=dept, gender=gender,
                           date_of_birth=dob, hire_date=hired, employment_type=extra.pop("etype", "permanent"))
        _set(app, Employee, eid, basic_salary=str(salary), **extra)
        return eid
    e = {
        "efua": emp("Efua", "Mensah", ops, "female", "1990-05-14", "2020-01-10", 3000, user_id=two_tenants["emp_a"]),
        "kwame": emp("Kwame", "Owusu", ops, "male", "1985-02-01", "2021-06-01", 4000),
        "akosua": emp("Akosua", "Darko", ops, "female", "1966-03-01", "2015-01-05", 5000),
        "yaw": emp("Yaw", "Boateng", fin, "male", "1995-07-20", "2025-03-01", 3500),
        "abena": emp("Abena", "Asare", fin, "female", "1992-09-09", "2018-01-01", 2500),
        "kojo": emp("Kojo", "Addo", fin, "male", "1998-11-11", "2025-02-01", 2000, etype="contract"),
    }
    _set(app, Employee, e["abena"], employment_status="resigned", exit_date=date(2025, 6, 30),
         exit_reason='=HYPERLINK("http://evil.example","x")')
    _set(app, Employee, e["kojo"], employment_status="terminated", exit_date=date(2025, 8, 31),
         exit_reason="Gross misconduct")
    # Yaw heads Finance and signs in as a department head.
    u_head = add_member(app, org, "yaw@alpha.example.com", "department_head")
    _set(app, Employee, e["yaw"], user_id=u_head)
    _set(app, Department, fin, head_employee_id=e["yaw"])
    add_member(app, org, "officer@alpha.example.com", "hr_officer")
    add_member(app, org, "audit@alpha.example.com", "auditor")
    add_member(app, org, "sup@alpha.example.com", "supervisor")

    # ---- leave
    al, sick = _add(app,
                    LeaveType(organization_id=org, name="Annual leave", code="AL", accrual="upfront",
                              annual_entitlement=Decimal(15), sort_order=10),
                    LeaveType(organization_id=org, name="Sick leave", code="SICK", accrual="per_request",
                              sort_order=20))
    _add(app,
         LeaveRequest(organization_id=org, employee_id=e["efua"], leave_type_id=al, start_date=date(2025, 3, 10),
                      end_date=date(2025, 3, 14), days=Decimal(5), status="approved"),
         LeaveRequest(organization_id=org, employee_id=e["kwame"], leave_type_id=sick, start_date=date(2025, 12, 29),
                      end_date=date(2026, 1, 2), days=Decimal(5), status="approved"),
         LeaveRequest(organization_id=org, employee_id=e["akosua"], leave_type_id=al, start_date=date(2025, 4, 1),
                      end_date=date(2025, 4, 2), days=Decimal(2), status="rejected"))

    # ---- attendance (week of 10 March 2025, default Mon–Fri schedule)
    _add(app, WorkSchedule(organization_id=org, name="Office", start_time=time(8, 0), end_time=time(17, 0),
                           working_days="0,1,2,3,4", is_default=True))
    recs = []
    week = [date(2025, 3, 10) + timedelta(days=i) for i in range(5)]
    for i, d in enumerate(week):
        late = {0: 15, 2: 30}.get(i, 0)
        recs.append(AttendanceRecord(organization_id=org, employee_id=e["kwame"], work_date=d,
                                     clock_in_at=_utc(d, 8, late), clock_out_at=_utc(d, 17),
                                     status="late" if late else "present", late_minutes=late, worked_minutes=480))
        recs.append(AttendanceRecord(organization_id=org, employee_id=e["yaw"], work_date=d, clock_in_at=_utc(d),
                                     clock_out_at=_utc(d, 17), status="present", worked_minutes=480))
        if i < 3:
            recs.append(AttendanceRecord(organization_id=org, employee_id=e["akosua"], work_date=d,
                                         clock_in_at=_utc(d), clock_out_at=_utc(d, 18), status="present",
                                         worked_minutes=540, overtime_minutes=60))
        if i < 4:
            recs.append(AttendanceRecord(organization_id=org, employee_id=e["kojo"], work_date=d, clock_in_at=_utc(d),
                                         clock_out_at=_utc(d, 17), status="present", worked_minutes=480))
    _add(app, *recs)

    # ---- payroll: January approved, February still draft
    jan, feb = _add(app,
                    PayrollRun(organization_id=org, year=2025, month=1, period_start=date(2025, 1, 1),
                               period_end=date(2025, 1, 31), pay_date=date(2025, 1, 28), status="approved",
                               active_key="2025-01"),
                    PayrollRun(organization_id=org, year=2025, month=2, period_start=date(2025, 2, 1),
                               period_end=date(2025, 2, 28), pay_date=date(2025, 2, 28), status="draft",
                               active_key="2025-02"))

    def line(run, eid, name, dept, gross):
        g = Decimal(gross)
        figs = {"gross": str(g), "employer_cost": str(g * Decimal("1.13")), "net_pay": str(g * Decimal("0.8")),
                "paye": str(g * Decimal("0.145")), "ssnit_employee": str(g * Decimal("0.055")),
                "ssnit_employer": str(g * Decimal("0.13"))}
        return PayrollLine(organization_id=org, run_id=run, employee_id=eid, employee_number=f"E{eid}",
                           employee_name=name, department_name=dept, figures=figs)
    _add(app, line(jan, e["efua"], "Efua Mensah", "Operations", 3000),
         line(jan, e["kwame"], "Kwame Owusu", "Operations", 4000),
         line(jan, e["akosua"], "Akosua Darko", "Operations", 5000),
         line(jan, e["abena"], "Abena Asare", "Finance", 2500),
         line(feb, e["efua"], "Efua Mensah", "Operations", 9999))

    # ---- recruitment: one Operations vacancy, four applications in April 2025
    vac, = _add(app, Vacancy(organization_id=org, reference="VAC-2025-001", slug="officer", title="Operations officer",
                             department_id=ops, description="Run operations.", status="open"))
    cands = _add(app, *[Candidate(organization_id=org, first_name=f"C{i}", last_name="Test",
                                  email=f"c{i}@example.com") for i in range(4)])
    applied = _utc(date(2025, 4, 1))
    apps = _add(app, *[Application(organization_id=org, vacancy_id=vac, candidate_id=c, stage=st, source=src,
                                   created_at=applied, stage_changed_at=applied)
                       for c, st, src in zip(cands, ["hired", "rejected", "screening", "applied"],
                                             ["referral", "careers_page", "careers_page", "careers_page"])])
    evs = []
    for k, stage in enumerate(["screening", "interview", "offer", "hired"], start=1):
        evs.append(ApplicationEvent(organization_id=org, application_id=apps[0], kind="stage", to_stage=stage,
                                    created_at=applied + timedelta(days=5 * k)))
    for k, stage in enumerate(["screening", "interview", "rejected"], start=1):
        evs.append(ApplicationEvent(organization_id=org, application_id=apps[1], kind="stage", to_stage=stage,
                                    created_at=applied + timedelta(days=3 * k)))
    evs.append(ApplicationEvent(organization_id=org, application_id=apps[2], kind="stage", to_stage="screening",
                                created_at=applied + timedelta(days=2)))
    _add(app, *evs)
    _add(app, Offer(organization_id=org, application_id=apps[0], department_id=ops, start_date=date(2025, 5, 1),
                    basic_salary="3200", expires_on=date(2025, 4, 30), status="accepted", reference="OFR-1"))

    # ---- performance: three completed reviews in Operations
    tpl, = _add(app, AppraisalTemplate(organization_id=org, name="Standard", competencies=[{"name": "Teamwork"}]))
    cyc, = _add(app, AppraisalCycle(organization_id=org, name="2025 annual", template_id=tpl,
                                    period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), status="closed"))
    for eid, rating, score in [(e["efua"], 4, "4.10"), (e["kwame"], 3, "3.20"), (e["akosua"], 5, "4.80")]:
        _add(app, Appraisal(organization_id=org, cycle_id=cyc, employee_id=eid, stage="completed",
                            final_rating=rating, overall_score=Decimal(score), department_name="Operations",
                            completed_at=_utc(date(2025, 11, 20))))

    # ---- training: one completed session
    prog, = _add(app, TrainingProgramme(organization_id=org, code="FS1", title="Fire safety", category="compliance",
                                        duration_hours=Decimal(8)))
    sess, = _add(app, TrainingSession(organization_id=org, programme_id=prog, start_date=date(2025, 5, 10),
                                      end_date=date(2025, 5, 10), status="completed", fixed_cost=Decimal(300)))
    _add(app,
         Nomination(organization_id=org, session_id=sess, employee_id=e["efua"], status="approved",
                    attendance="attended", result="passed", cost=Decimal(200), evaluation_rating=4),
         Nomination(organization_id=org, session_id=sess, employee_id=e["kwame"], status="approved",
                    attendance="attended", result="failed", cost=Decimal(200), evaluation_rating=5),
         Nomination(organization_id=org, session_id=sess, employee_id=e["akosua"], status="approved",
                    attendance="absent", cost=Decimal(200)))
    return {**two_tenants, **e, "ops": ops, "fin": fin, "al": al,
            "c_head": member_client(app, "yaw@alpha.example.com"),
            "c_officer": member_client(app, "officer@alpha.example.com"),
            "c_audit": member_client(app, "audit@alpha.example.com"),
            "c_sup": member_client(app, "sup@alpha.example.com"),
            "c_efua": member_client(app, "efua@alpha.example.com")}


# ---------------------------------------------------------------- gates, permissions, scope
def test_plan_gate_and_navigation(app, data):
    ca, org = data["client_a"], data["org_a"]
    assert ca.get("/app/reports/").status_code == 200
    assert 'href="/app/reports/"' in ca.get("/app/").get_data(as_text=True)
    _set(app, Organization, org, plan="professional")
    r = ca.get("/app/reports/headcount")
    assert r.status_code == 402 and "Business plan" in _main(r)
    assert 'href="/app/reports/"' not in ca.get("/app/").get_data(as_text=True)
    assert ca.get("/app/reports/headcount/export.xlsx").status_code == 402


def test_role_access(app, data):
    assert data["c_efua"].get("/app/reports/").status_code == 403
    assert data["c_sup"].get("/app/reports/headcount").status_code == 403
    # HR officer: workforce reports yes, payroll no (card shown as locked)
    off = data["c_officer"]
    assert off.get("/app/reports/headcount", query_string=YEAR).status_code == 200
    assert off.get("/app/reports/payroll", query_string=YEAR).status_code == 403
    assert off.get("/app/reports/payroll/export.csv", query_string=YEAR).status_code == 403
    page = _main(off.get("/app/reports/"))
    assert "is-locked" in page and 'href="/app/reports/payroll"' not in page
    # Auditor: read-only, organization-wide, payroll included, cannot schedule
    aud = data["c_audit"]
    assert aud.get("/app/reports/payroll", query_string=YEAR).status_code == 200
    assert aud.get("/app/reports/schedules/new").status_code == 403
    assert data["client_b"].get("/app/reports/nonsense").status_code in (402, 404)


def test_headcount_turnover_and_hires_figures(app, data):
    ca = data["client_a"]
    r = ca.get("/app/reports/headcount", query_string=YEAR)
    assert r.status_code == 200
    assert _kpi(r, "Headcount at period end") == "4" and _kpi(r, "Joiners") == "2" and _kpi(r, "Leavers") == "2"
    assert _kpi(r, "Turnover rate") == "50.0%"
    ch = _charts(r)
    assert ch["trend"]["labels"][0] == "Jan 2025" and ch["trend"]["series"][0]["values"][-1] == 4
    assert dict(zip(ch["by_department"]["labels"], ch["by_department"]["series"][0]["values"])) == \
        {"Operations": 3, "Finance": 1}
    t = _charts(ca.get("/app/reports/turnover", query_string=YEAR))
    by_month = {s["name"]: s for s in t["by_month"]["series"]}
    assert set(by_month) == {"Voluntary", "Involuntary"} and by_month["Voluntary"]["slot"] == 1
    assert sum(by_month["Involuntary"]["values"]) == 1 and t["by_month"]["stacked"]
    r = ca.get("/app/reports/turnover", query_string=YEAR)
    assert _kpi(r, "Left within first year") == "1" and _kpi(r, "Voluntary (resignations)") == "50.0%"
    r = ca.get("/app/reports/hires", query_string=YEAR)
    assert _kpi(r, "New hires") == "2" and _kpi(r, "Still employed") == "50.0%"
    assert "Yaw Boateng" in _main(r) and "Kojo Addo" in _main(r)


def test_department_head_sees_only_own_department(app, data):
    head = data["c_head"]
    r = head.get("/app/reports/headcount", query_string=YEAR)
    page = _main(r)
    assert r.status_code == 200 and "Your departments" in page
    assert _kpi(r, "Headcount at period end") == "1"
    assert "Operations" not in page
    # Filtering by a department outside the scope is refused and ignored
    r = head.get("/app/reports/headcount", query_string={**YEAR, "department": data["ops"]}, follow_redirects=True)
    assert "outside your reporting scope" in _main(r) and _kpi(r, "Headcount at period end") == "1"
    # Payroll is not part of a department head's role
    assert head.get("/app/reports/payroll", query_string=YEAR).status_code == 403
    # Without a headed department there is nothing to report on
    _set(app, Department, data["fin"], head_employee_id=None)
    r = head.get("/app/reports/headcount", query_string=YEAR)
    assert r.status_code == 200 and "No departments to report on" in _main(r)
    assert head.get("/app/reports/headcount/export.csv", query_string=YEAR).status_code == 404


def test_demographics_and_small_group_suppression(app, data):
    r = data["client_a"].get("/app/reports/demographics", query_string=YEAR)
    assert _kpi(r, "Employees") == "4" and _kpi(r, "Women") == "50.0%"
    assert _kpi(r, "Average age") == "41.0" and _kpi(r, "Retiring within 2 years") == "1"
    g = _charts(r)["gender_by_department"]
    slots = {s["name"]: s["slot"] for s in g["series"]}
    assert slots == {"Female": 1, "Male": 2}  # colour follows the gender, not its rank
    with app.app_context():
        from app.models import User
        from app.tenancy import set_tenant
        set_tenant(data["org_a"])
        admin = db.session.get(User, data["admin_a"])
        res = svc.compute(admin, "demographics", svc.parse_filters(YEAR))
    rows = {row["department"]: row for row in res["tables"][0]["rows"]}
    assert rows["Operations"]["avg_age"] == 44.7          # 3 people: shown
    assert rows["Finance"]["avg_age"] is None             # 1 person: suppressed
    assert rows["Finance"]["women"] is None


def test_leave_taken_pro_rata_and_liability(app, data):
    ca, off = data["client_a"], data["c_officer"]
    r = ca.get("/app/reports/leave", query_string=YEAR)
    # 5 annual days + 3 of 5 sick days that fall in 2025 (rejected request ignored)
    assert _kpi(r, "Leave days taken") == "8.0" and _kpi(r, "Sick leave days") == "3.0"
    # Outstanding annual leave for 2025: Efua 10, Kwame 15, Akosua 15, Yaw 12.5 (joined March, pro-rated)
    assert _kpi(r, "Outstanding paid leave (2025)") == "52.5"
    expected = sum(Decimal(s) / Decimal("21.67") * Decimal(d) for s, d in
                   [(3000, 10), (4000, 15), (5000, 15), (3500, "12.5")])
    assert _kpi(r, "Leave liability value") == f"GH₵ {float(expected):,.2f}"
    ch = _charts(r)["by_month"]
    assert [s["name"] for s in ch["series"]] == ["Annual leave", "Sick leave"]
    assert [s["slot"] for s in ch["series"]] == [1, 2]
    # Without payroll access the money value is not shown
    r = off.get("/app/reports/leave", query_string=YEAR)
    assert "Leave liability value" not in _main(r) and "Liability (GH₵)" not in _main(r)


def test_attendance_rates(app, data):
    r = data["client_a"].get("/app/reports/attendance", query_string=WEEK)
    # scheduled 25 (Efua on leave all week), present 17, absences 8, two late arrivals
    assert _kpi(r, "Attendance rate") == "68.0%"
    assert _kpi(r, "Late arrivals") == "2" and _kpi(r, "Unexplained absences") == "8"
    assert _kpi(r, "Overtime hours") == "3.0"
    late = _charts(r)["late_by_weekday"]
    assert dict(zip(late["labels"], late["series"][0]["values"]))["Mon"] == 1
    # Long ranges are clipped to 92 days with an explanation
    r = data["client_a"].get("/app/reports/attendance", query_string=YEAR)
    assert "Attendance covers at most 92 days" in _main(r)


def test_payroll_only_approved_runs_and_audited(app, data):
    aud = data["c_audit"]
    r = aud.get("/app/reports/payroll", query_string=YEAR)
    assert _kpi(r, "Gross pay") == "GH₵ 14,500"        # February draft (9,999) excluded
    assert _kpi(r, "Employer cost") == "GH₵ 16,385"
    page = _main(r)
    assert "Only approved payroll runs" in page
    with app.app_context():
        from app.models import User
        from app.tenancy import set_tenant
        set_tenant(data["org_a"])
        u = db.session.scalar(db.select(User).where(User.email == "audit@alpha.example.com"))
        res = svc.compute(u, "payroll", svc.parse_filters(YEAR))
    dept = {row["department"]: row for row in res["tables"][1]["rows"]}
    assert dept["Operations"]["avg_gross"] == 4000.0 and dept["Finance"]["avg_gross"] is None
    gap = res["tables"][2]["rows"]
    assert gap[0]["value"] is None and gap[2]["value"] is None  # only two women and two men: suppressed
    assert _count(app, AuditLog, AuditLog.action == "report.viewed", AuditLog.organization_id == data["org_a"]) == 1


def test_recruitment_funnel_and_time_to_hire(app, data):
    r = data["client_a"].get("/app/reports/recruitment", query_string=YEAR)
    funnel = _charts(r)["funnel"]
    assert funnel["series"][0]["values"] == [4, 3, 2, 1, 1]
    assert _kpi(r, "Median time to hire") == "20 days" and _kpi(r, "Offer acceptance") == "100.0%"
    src = _charts(r)["by_source"]
    assert dict(zip(src["labels"], src["series"][1]["values"]))["Employee referral"] == 1
    # The Finance head sees no Operations vacancies
    r = data["c_head"].get("/app/reports/recruitment", query_string=YEAR)
    assert _kpi(r, "Applications") == "0"


def test_performance_and_training(app, data):
    ca = data["client_a"]
    r = ca.get("/app/reports/performance", query_string=YEAR)
    assert _kpi(r, "Reviews completed") == "3" and _kpi(r, "Average overall score") == "4.03"
    dist = _charts(r)["distribution"]
    assert dist["series"][0]["values"] == [0, 0, 1, 1, 1] and dist["ordinal"]
    # Department head: 0 reviews → distribution hidden
    r = data["c_head"].get("/app/reports/performance", query_string=YEAR)
    assert "rating distribution is hidden" in _main(r)
    r = ca.get("/app/reports/training", query_string=YEAR)
    assert _kpi(r, "Participants") == "2" and _kpi(r, "Training hours") == "16.0"
    assert _kpi(r, "Cost") == "GH₵ 700.00" and _kpi(r, "Pass rate") == "50.0%"
    assert _kpi(r, "Average evaluation") == "4.50"


def test_filters_validation_and_employment_type(app, data):
    ca = data["client_a"]
    r = ca.get("/app/reports/headcount", query_string={"from": "2025-12-31", "to": "2025-01-01", "range": "custom"},
               follow_redirects=True)
    assert "start date must be on or before" in _main(r) and _kpi(r, "Headcount at period end") == "4"
    r = ca.get("/app/reports/headcount", query_string={"from": "nope", "to": "2025-01-01", "range": "custom"})
    assert "was not recognised" in _main(r)
    r = ca.get("/app/reports/headcount", query_string={"from": "2015-01-01", "to": "2025-12-31", "range": "custom"})
    assert "at most three years" in _main(r)
    r = ca.get("/app/reports/hires", query_string={**YEAR, "type": "contract"})
    assert _kpi(r, "New hires") == "1" and "Type: Fixed-term contract" in _main(r)
    f = svc.parse_filters({"range": "last_quarter"}, today=date(2026, 2, 10))
    assert (f.date_from, f.date_to) == (date(2025, 10, 1), date(2025, 12, 31))
    f = svc.parse_filters({}, today=date(2026, 2, 10))
    assert (f.date_from, f.date_to) == (date(2025, 2, 1), date(2026, 1, 31))
    f = svc.parse_filters({"range": "last_week"}, today=date(2026, 2, 11))
    assert (f.date_from, f.date_to) == (date(2026, 2, 2), date(2026, 2, 8))


def test_exports_csv_excel_print_and_audit(app, data):
    ca, org = data["client_a"], data["org_a"]
    r = ca.get("/app/reports/turnover/export.csv", query_string=YEAR)
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and body.startswith("﻿Turnover & exits")
    assert '\'=HYPERLINK' in body and ',=HYPERLINK' not in body   # formula injection neutralised
    r = ca.get("/app/reports/payroll/export.xlsx", query_string=YEAR)
    assert r.status_code == 200 and r.mimetype.endswith("spreadsheetml.sheet")
    wb = load_workbook(io.BytesIO(r.data))
    assert wb.sheetnames[0] == "Summary" and "By month" in wb.sheetnames
    summary = {row[0]: row[1] for row in wb["Summary"].iter_rows(values_only=True) if row and row[0]}
    assert summary["Gross pay"] == 14500.0
    assert wb["Summary"]["B" + str([i for i, row in enumerate(wb["Summary"].iter_rows(values_only=True), 1)
                                    if row[0] == "Gross pay"][0])].number_format == "#,##0.00"
    r = ca.get("/app/reports/headcount/print", query_string=YEAR)
    raw = r.get_data(as_text=True)
    assert r.status_code == 200 and "data-force-light" in raw and "Save as PDF" in raw and "Alpha School" in raw
    exported = _count(app, AuditLog, AuditLog.action == "report.exported", AuditLog.organization_id == org)
    assert exported == 3


def test_pages_have_no_inline_scripts_and_embed_chart_data(app, data):
    r = data["client_a"].get("/app/reports/headcount", query_string=YEAR)
    raw = r.get_data(as_text=True)
    scripts = re.findall(r"<script([^>]*)>(.*?)</script>", raw, re.S)
    assert scripts and all('src="' in attrs and not body.strip() for attrs, body in scripts)
    assert "vendor/chartjs/chart.umd.min.js" in raw and "js/charts.js" in raw
    assert "Show data table" in raw  # every chart has a table alternative
    assert r.headers["Content-Security-Policy"].count("script-src 'self'") == 1


def test_schedules_run_per_recipient_scope(app, data):
    ca, head = data["client_a"], data["c_head"]
    with app.app_context():
        from app.models import User
        uid = {u.email: u.id for u in db.session.scalars(db.select(User).execution_options(skip_tenant_filter=True))}
    # A department head may schedule only for themselves (and gets reports.schedule)
    r = head.post("/app/reports/schedules/new", data={"report_key": "headcount", "frequency": "monthly",
                                                       "range_key": "last_month", "department_id": "0",
                                                       "employment_type": "", "active": "y",
                                                       "recipients": [str(uid["ama@alpha.example.com"])]})
    assert r.status_code == 200 and _count(app, ReportSchedule) == 0  # others are not offered as recipients
    # The admin schedules a monthly headcount for themselves and the Finance head
    form = {"name": "Monthly headcount", "report_key": "headcount", "frequency": "monthly", "range_key": "ytd",
            "department_id": "0", "employment_type": "", "active": "y"}
    page = _main(ca.get("/app/reports/schedules/new"))
    assert "Yaw Boateng" in page or "yaw" in page.lower()
    assert f'value="{uid["efua@alpha.example.com"]}"' not in page  # employees cannot open reports
    r = ca.post("/app/reports/schedules/new", data={**form, "recipients": [str(uid["efua@alpha.example.com"])]})
    assert r.status_code == 200 and _count(app, ReportSchedule) == 0
    r = ca.post("/app/reports/schedules/new", data={
        **form, "recipients": [str(uid["ama@alpha.example.com"]), str(uid["yaw@alpha.example.com"])]},
        follow_redirects=True)
    assert r.status_code == 200 and "Schedule saved" in _main(r)
    with app.app_context():
        s = db.session.scalar(db.select(ReportSchedule).execution_options(skip_tenant_filter=True))
        sid, next_on = s.id, s.next_run_on
        assert len(s.recipients) == 2
    assert next_on.day == 1
    # Run as the cron would on the due date
    runner = app.test_cli_runner()
    out = runner.invoke(args=["reports", "run-scheduled", "--date", "2025-12-01"])
    assert "Ran 0 schedule" in out.output  # not due yet: the first run is the 1st of next month
    out = runner.invoke(args=["reports", "run-scheduled", "--date", next_on.isoformat()])
    assert "Ran 1 schedule(s): 2 delivered, 0 skipped" in out.output, out.output
    with app.app_context():
        runs = db.session.scalars(db.select(ReportRun).execution_options(skip_tenant_filter=True)).all()
        by_user = {r_.user_id: r_ for r_ in runs}
        admin_run, head_run = by_user[uid["ama@alpha.example.com"]], by_user[uid["yaw@alpha.example.com"]]
        admin_hc = next(k for k in admin_run.result["kpis"] if k["label"] == "Headcount at period end")["value"]
        head_hc = next(k for k in head_run.result["kpis"] if k["label"] == "Headcount at period end")["value"]
        assert head_run.result["filters"][1] == "Your departments"
        assert (admin_hc, head_hc) == (4, 1)  # each copy computed with the recipient's own scope
        s = db.session.get(ReportSchedule, sid)
        assert s.next_run_on > next_on and s.last_run_at is not None
        head_run_id, admin_run_id = head_run.id, admin_run.id
    assert _count(app, Notification, Notification.user_id == uid["yaw@alpha.example.com"],
                  Notification.title.like("Scheduled report ready%")) == 1
    # Recipients open only their own copy; it is marked read
    assert head.get(f"/app/reports/delivered/{head_run_id}").status_code == 200
    assert head.get(f"/app/reports/delivered/{admin_run_id}").status_code == 404
    assert data["client_b"].get(f"/app/reports/delivered/{head_run_id}").status_code in (402, 404)
    with app.app_context():
        assert db.session.get(ReportRun, head_run_id).read_at is not None
    x = head.get(f"/app/reports/delivered/{head_run_id}/export.xlsx")
    assert x.status_code == 200 and load_workbook(io.BytesIO(x.data)).sheetnames[0] == "Summary"
    # A recipient who loses access is skipped on the next run
    with app.app_context():
        from app.models import User
        from app.services.rbac import role_by_key
        u = db.session.get(User, uid["yaw@alpha.example.com"])
        u.role = role_by_key("supervisor")
        db.session.commit()
    r = ca.post(f"/app/reports/schedules/{sid}/run", follow_redirects=True)
    assert "1 skipped" in _main(r)
    # Deleting the schedule keeps delivered copies
    ca.post(f"/app/reports/schedules/{sid}/delete")
    assert _count(app, ReportSchedule) == 0 and _count(app, ReportRun, ReportRun.status == "ok") == 3


def test_tenant_isolation(app, data):
    cb, org_b = data["client_b"], data["org_b"]
    _set(app, Organization, org_b, plan="business")
    r = cb.get("/app/reports/headcount", query_string=YEAR)
    assert r.status_code == 200 and _kpi(r, "Headcount at period end") == "0"
    page = _main(r)
    assert "Operations" not in page and "Efua" not in page
    r = cb.get("/app/reports/payroll", query_string=YEAR)
    assert _kpi(r, "Gross pay") == "GH₵ 0.00"
    # Org B cannot use org A's department as a filter
    r = cb.get("/app/reports/headcount", query_string={**YEAR, "department": data["ops"]}, follow_redirects=True)
    assert "outside your reporting scope" in _main(r)
    with app.app_context():
        assert _count(app, ReportSchedule, ReportSchedule.organization_id == org_b) == 0
