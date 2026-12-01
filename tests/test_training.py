"""Stage 12: training and development."""
import io
from datetime import date, timedelta

import pytest

from app.extensions import db
from app.models import (AuditLog, Certificate, Department, DevelopmentAction, Employee, EmployeeSkill, Nomination,
                        Notification, Organization, TrainingProgramme, TrainingProvider, TrainingSession)
from app.services import training as svc
from tests.conftest import add_employee, add_member, member_client

TODAY = date.today()
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


def _main(resp):
    return resp.get_data(as_text=True).split('id="main"', 1)[1]


def _set(app, model, id_, **fields):
    with app.app_context():
        o = db.session.get(model, id_)
        for k, v in fields.items():
            setattr(o, k, v)
        db.session.commit()


def _one(app, model, *where):
    with app.app_context():
        o = db.session.scalar(db.select(model).where(*where).execution_options(skip_tenant_filter=True))
        if o is not None:
            db.session.expunge(o)
        return o


def _count(app, model, *where):
    with app.app_context():
        return len(db.session.scalars(db.select(model).where(*where).execution_options(skip_tenant_filter=True)).all())


def make_programme(ca, code="FIRE-01", **over):
    data = {"code": code, "title": "Fire safety and evacuation", "category": "health_safety", "provider_id": "",
            "delivery": "classroom", "description": "Use of extinguishers, evacuation drills.", "duration_hours": "6",
            "cost_per_participant": "250", "issues_certificate": "y", "certificate_valid_months": "12",
            "skills": "Fire safety, First aid", "mandatory": "y"}
    data.update(over)
    r = ca.post("/app/training/programmes/new", data=data)
    assert r.status_code == 302, _main(r)[:3000]
    return int(r.headers["Location"].rstrip("/").split("/")[-1])


def make_session(ca, pid, start=TODAY, end=TODAY, **over):
    data = {"programme_id": str(pid), "start_date": start.isoformat(), "end_date": end.isoformat(),
            "venue": "Head office boardroom", "trainer": "GNFS Accra", "capacity": "", "fixed_cost": "600",
            "open_for_requests": "y", "notes": ""}
    data.update(over)
    r = ca.post("/app/training/sessions/new", data=data)
    assert r.status_code == 302, _main(r)[:3000]
    return int(r.headers["Location"].rstrip("/").split("/")[-1])


@pytest.fixture
def tr(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _set(app, Organization, org, plan="business")
    ca.post("/app/departments/new", data={"name": "Operations", "code": "OPS"})
    with app.app_context():
        ops = db.session.scalar(db.select(Department).where(Department.code == "OPS")).id
    kojo = add_employee(app, ca, first_name="Kojo", last_name="Manager", hire_date="2018-01-08", department_id=ops,
                        gender="male")
    ama = add_employee(app, ca, first_name="Ama", last_name="Officer", hire_date="2021-03-01", department_id=ops)
    yaa = add_employee(app, ca, first_name="Yaa", last_name="Clerk", hire_date="2022-03-01", department_id=ops)
    other = add_employee(app, ca, first_name="Kweku", last_name="Elsewhere", hire_date="2022-03-01")
    u_kojo = add_member(app, org, "kojo@alpha.example.com", "supervisor")
    _set(app, Employee, kojo, user_id=u_kojo)
    _set(app, Employee, ama, user_id=two_tenants["emp_a"], supervisor_id=kojo)
    _set(app, Employee, yaa, supervisor_id=kojo)
    return {**two_tenants, "ops": ops, "kojo": kojo, "ama": ama, "yaa": yaa, "other": other, "u_kojo": u_kojo,
            "c_ama": member_client(app, "efua@alpha.example.com"),
            "c_kojo": member_client(app, "kojo@alpha.example.com")}


# ---------------------------------------------------------------- plan gate & RBAC
@pytest.mark.parametrize("plan", ["starter", "professional"])
def test_training_needs_business_plan(app, two_tenants, plan):
    _set(app, Organization, two_tenants["org_a"], plan=plan)
    ca = two_tenants["client_a"]
    r = ca.get("/app/training/")
    assert r.status_code == 402 and "part of the Business plan" in _main(r)
    assert ca.get("/app/training/programmes").status_code == 402
    assert "/app/training/" not in ca.get("/app/").get_data(as_text=True)


def test_business_plan_shows_nav_and_overview(app, tr):
    r = tr["client_a"].get("/app/training/")
    assert r.status_code == 200 and "Training &amp; development" in _main(r)
    page = tr["client_a"].get("/app/").get_data(as_text=True)
    assert 'href="/app/training/programmes"' in page and 'href="/app/training/me"' in page


def test_employee_cannot_manage(app, tr):
    c = tr["c_ama"]
    assert c.get("/app/training/").status_code == 302  # redirected to my training
    for url in ("/app/training/programmes", "/app/training/programmes/new", "/app/training/certificates",
                "/app/training/skills", "/app/training/reports", "/app/training/sessions/new"):
        assert c.get(url).status_code == 403, url
    assert c.get("/app/training/me").status_code == 200
    assert 'href="/app/training/programmes"' not in c.get("/app/training/me").get_data(as_text=True)


# ---------------------------------------------------------------- programmes, providers, sessions
def test_programme_and_provider_crud(app, tr):
    ca = tr["client_a"]
    r = ca.post("/app/training/providers/new", data={"name": "GIMPA Executive Education", "kind": "institution",
                                                     "email": "exec@gimpa.example.com", "website": "javascript:alert(1)"})
    assert r.status_code == 200 and "starting with https://" in _main(r)
    r = ca.post("/app/training/providers/new", data={"name": "GIMPA Executive Education", "kind": "institution",
                                                     "website": "https://gimpa.edu.gh", "accreditation": "NAB"})
    assert r.status_code == 302
    prov = _one(app, TrainingProvider, TrainingProvider.name == "GIMPA Executive Education")
    pid = make_programme(ca, code="lead-01", title="Supervisory leadership", provider_id=str(prov.id),
                         issues_certificate="", certificate_valid_months="24")
    p = _one(app, TrainingProgramme, TrainingProgramme.id == pid)
    assert p.code == "LEAD-01" and p.provider_id == prov.id and p.certificate_valid_months is None
    assert p.skills == ["Fire safety", "First aid"]
    r = ca.post("/app/training/programmes/new", data={"code": "LEAD-01", "title": "Dup", "category": "other",
                                                      "delivery": "online"})
    assert r.status_code == 200 and "already used" in _main(r)
    page = _main(ca.get(f"/app/training/programmes/{pid}"))
    assert "Supervisory leadership" in page and "GIMPA Executive Education" in page
    ca.post(f"/app/training/programmes/{pid}/archive")
    assert _one(app, TrainingProgramme, TrainingProgramme.id == pid).status == "archived"
    r = ca.post("/app/training/sessions/new", data={"programme_id": str(pid), "start_date": TODAY.isoformat(),
                                                    "end_date": TODAY.isoformat()})
    assert r.status_code == 200  # archived programme not offered
    assert _count(app, TrainingSession) == 0


def test_session_validation(app, tr):
    ca = tr["client_a"]
    pid = make_programme(ca)
    r = ca.post("/app/training/sessions/new", data={"programme_id": str(pid), "start_date": TODAY.isoformat(),
                                                    "end_date": (TODAY - timedelta(days=1)).isoformat()})
    assert r.status_code == 200 and "ends before it starts" in _main(r)
    sid = make_session(ca, pid, capacity="2")
    assert "2 places left" in _main(ca.get(f"/app/training/sessions/{sid}"))


# ---------------------------------------------------------------- requests, approvals, waitlist
def test_self_request_and_manager_approval(app, tr):
    ca, c_ama, c_kojo = tr["client_a"], tr["c_ama"], tr["c_kojo"]
    sid = make_session(ca, make_programme(ca), start=TODAY + timedelta(days=10), end=TODAY + timedelta(days=11))
    assert "Request a place" in _main(c_ama.get("/app/training/calendar"))
    c_ama.post(f"/app/training/sessions/{sid}/request", data={"reason": "Fire warden for my floor"})
    n = _one(app, Nomination, Nomination.session_id == sid)
    assert n.status == "pending" and n.approver_id == tr["kojo"] and n.source == "self"
    assert _count(app, Notification, Notification.user_id == tr["u_kojo"]) >= 1
    # duplicate request refused
    r = c_ama.post(f"/app/training/sessions/{sid}/request", follow_redirects=True)
    assert "already on this session" in r.get_data(as_text=True)
    # the employee can't approve her own request; the manager sees it in the nav count and the approvals page
    assert c_ama.post(f"/app/training/nominations/{n.id}/approve").status_code == 302
    assert _one(app, Nomination, Nomination.id == n.id).status == "pending"
    nav = c_kojo.get("/app/training/approvals").get_data(as_text=True)
    assert 'href="/app/training/approvals"' in nav and 'aria-label="1 waiting"' in nav
    page = _main(c_kojo.get("/app/training/approvals"))
    assert "Ama Officer" in page and "Fire warden for my floor" in page
    # declining needs a reason
    r = c_kojo.post(f"/app/training/nominations/{n.id}/reject", data={"note": ""}, follow_redirects=True)
    assert "Give a reason" in r.get_data(as_text=True)
    c_kojo.post(f"/app/training/nominations/{n.id}/approve")
    n = _one(app, Nomination, Nomination.id == n.id)
    assert n.status == "approved" and str(n.cost) == "250.00"
    assert _one(app, AuditLog, AuditLog.action == "training.request_approved") is not None
    assert "Confirmed" in _main(c_ama.get("/app/training/me"))


def test_by_nomination_session_refuses_self_requests(app, tr):
    ca = tr["client_a"]
    sid = make_session(ca, make_programme(ca), open_for_requests="")
    r = tr["c_ama"].post(f"/app/training/sessions/{sid}/request", follow_redirects=True)
    assert "by nomination only" in r.get_data(as_text=True)


def test_capacity_waitlist_and_withdraw_promotes(app, tr):
    ca = tr["client_a"]
    sid = make_session(ca, make_programme(ca), capacity="1")
    r = ca.post(f"/app/training/sessions/{sid}", data={"employees": [str(tr["ama"]), str(tr["yaa"])],
                                                       "reason": "Compliance"})
    assert r.status_code == 302
    a = _one(app, Nomination, Nomination.employee_id == tr["ama"])
    y = _one(app, Nomination, Nomination.employee_id == tr["yaa"])
    assert {a.status, y.status} == {"approved", "waitlisted"} and a.source == "hr"
    first = a if a.status == "approved" else y
    second = y if first is a else a
    ca.post(f"/app/training/nominations/{first.id}/withdraw")
    assert _one(app, Nomination, Nomination.id == first.id).status == "withdrawn"
    assert _one(app, Nomination, Nomination.id == second.id).status == "approved"
    # capacity can't drop below confirmed seats... (1 confirmed, 1 allowed: ok) and the nominee can re-join waitlisted
    ca.post(f"/app/training/sessions/{sid}", data={"employees": [str(first.employee_id)]})
    assert _one(app, Nomination, Nomination.id == first.id).status == "waitlisted"


def test_manager_can_nominate_only_own_team(app, tr):
    ca, c_kojo = tr["client_a"], tr["c_kojo"]
    sid = make_session(ca, make_programme(ca), open_for_requests="")
    page = _main(c_kojo.get(f"/app/training/sessions/{sid}"))
    assert "Ama Officer" in page and "Kweku Elsewhere" not in page
    c_kojo.post(f"/app/training/sessions/{sid}", data={"employees": [str(tr["yaa"]), str(tr["other"])]})
    assert _one(app, Nomination, Nomination.employee_id == tr["yaa"]).source == "manager"
    assert _one(app, Nomination, Nomination.employee_id == tr["other"]) is None
    # a plain employee can't nominate
    assert tr["c_ama"].post(f"/app/training/sessions/{sid}", data={"employees": [str(tr["yaa"])]}).status_code == 403


# ---------------------------------------------------------------- completion, certificates, skills, evaluation
def test_complete_session_issues_certificates_and_skills(app, tr):
    ca, c_ama = tr["client_a"], tr["c_ama"]
    pid = make_programme(ca)
    sid = make_session(ca, pid)
    ca.post(f"/app/training/sessions/{sid}", data={"employees": [str(tr["ama"]), str(tr["yaa"])]})
    a = _one(app, Nomination, Nomination.employee_id == tr["ama"])
    y = _one(app, Nomination, Nomination.employee_id == tr["yaa"])
    # Kweku asked but was never approved: released on completion
    with app.app_context():
        s = db.session.get(TrainingSession, sid)
        db.session.add(Nomination(session_id=sid, employee_id=tr["other"], organization_id=s.organization_id,
                                  status="pending", source="self"))
        db.session.commit()
    # evaluation before completion is refused
    r = c_ama.post(f"/app/training/nominations/{a.id}/evaluate", data={"rating": "5"}, follow_redirects=True)
    assert "completed the training" in r.get_data(as_text=True)
    # attendance must be recorded for everyone
    r = ca.post(f"/app/training/sessions/{sid}/complete", data={f"att-{a.id}": "attended", f"res-{a.id}": "passed"},
                follow_redirects=True)
    assert "Record attendance for" in r.get_data(as_text=True)
    r = ca.post(f"/app/training/sessions/{sid}/complete", data={
        f"att-{a.id}": "attended", f"res-{a.id}": "passed", f"score-{a.id}": "86.5",
        f"att-{y.id}": "absent"}, follow_redirects=True)
    assert "1 certificate issued" in r.get_data(as_text=True)
    assert _one(app, TrainingSession, TrainingSession.id == sid).status == "completed"
    a = _one(app, Nomination, Nomination.id == a.id)
    assert a.status == "completed" and a.result == "passed" and str(a.score) == "86.5"
    assert _one(app, Nomination, Nomination.id == y.id).status == "did_not_attend"
    assert _one(app, Nomination, Nomination.employee_id == tr["other"]).status == "withdrawn"
    cert = _one(app, Certificate, Certificate.employee_id == tr["ama"])
    assert cert.verified and cert.issued_on == TODAY and cert.expires_on == svc.add_months(TODAY, 12)
    skills = {(k.skill, k.level) for k in [_one(app, EmployeeSkill, EmployeeSkill.skill == n) for n in
                                            ("Fire safety", "First aid")]}
    assert skills == {("Fire safety", 2), ("First aid", 2)}
    assert _count(app, EmployeeSkill, EmployeeSkill.employee_id == tr["yaa"]) == 0
    # completed session is closed
    r = ca.post(f"/app/training/sessions/{sid}/complete", data={}, follow_redirects=True)
    assert "already closed" in r.get_data(as_text=True)
    # the participant evaluates
    page = _main(c_ama.get("/app/training/me"))
    assert "Send feedback" in page and "Fire safety and evacuation" in page
    assert tr["c_kojo"].post(f"/app/training/nominations/{a.id}/evaluate", data={"rating": "2"}).status_code == 302
    assert _one(app, Nomination, Nomination.id == a.id).evaluation_rating is None
    c_ama.post(f"/app/training/nominations/{a.id}/evaluate", data={"rating": "4", "comment": "Very practical"})
    page = _main(ca.get(f"/app/training/sessions/{sid}"))
    assert "Very practical" in page and '<div class="stat-value">4.0</div>' in page
    # employee record shows the training history to HR
    page = _main(ca.get(f"/app/employees/{tr['ama']}?tab=history"))
    assert "Training and qualifications" in page and "Fire safety and evacuation" in page and "Intermediate" in page


def test_cannot_complete_future_session(app, tr):
    ca = tr["client_a"]
    sid = make_session(ca, make_programme(ca), start=TODAY + timedelta(days=3), end=TODAY + timedelta(days=3))
    ca.post(f"/app/training/sessions/{sid}", data={"employees": [str(tr["ama"])]})
    n = _one(app, Nomination, Nomination.employee_id == tr["ama"])
    r = ca.post(f"/app/training/sessions/{sid}/complete", data={f"att-{n.id}": "attended", f"res-{n.id}": "passed"},
                follow_redirects=True)
    assert "once it has started" in r.get_data(as_text=True)
    assert "once the session starts" in _main(ca.get(f"/app/training/sessions/{sid}"))


def test_failed_result_gets_no_certificate(app, tr):
    ca = tr["client_a"]
    sid = make_session(ca, make_programme(ca))
    ca.post(f"/app/training/sessions/{sid}", data={"employees": [str(tr["ama"])]})
    n = _one(app, Nomination, Nomination.employee_id == tr["ama"])
    ca.post(f"/app/training/sessions/{sid}/complete", data={f"att-{n.id}": "attended", f"res-{n.id}": "failed"})
    assert _count(app, Certificate) == 0 and _count(app, EmployeeSkill) == 0


def test_cancel_session_notifies_and_releases(app, tr):
    ca = tr["client_a"]
    sid = make_session(ca, make_programme(ca), start=TODAY + timedelta(days=5), end=TODAY + timedelta(days=5))
    ca.post(f"/app/training/sessions/{sid}", data={"employees": [str(tr["ama"])]})
    r = ca.post(f"/app/training/sessions/{sid}/cancel", data={"reason": ""}, follow_redirects=True)
    assert "Give a reason" in r.get_data(as_text=True)
    ca.post(f"/app/training/sessions/{sid}/cancel", data={"reason": "Trainer unavailable"})
    assert _one(app, TrainingSession, TrainingSession.id == sid).status == "cancelled"
    n = _one(app, Nomination, Nomination.employee_id == tr["ama"])
    assert n.status == "withdrawn" and "Trainer unavailable" in n.decision_note
    assert _one(app, Notification, Notification.user_id == tr["emp_a"],
                Notification.title.like("Training cancelled%")) is not None


def test_development_plan_nomination_marks_action_done(app, tr):
    from app.models import Appraisal, AppraisalCycle, AppraisalTemplate
    ca = tr["client_a"]
    with app.app_context():
        org_id = tr["org_a"]
        t = AppraisalTemplate(organization_id=org_id, name="T", objectives_weight=60, competencies=[])
        db.session.add(t)
        db.session.flush()
        c = AppraisalCycle(organization_id=org_id, name="Cycle", template_id=t.id, period_start=date(TODAY.year, 1, 1),
                           period_end=date(TODAY.year, 12, 31), status="active")
        db.session.add(c)
        db.session.flush()
        a = Appraisal(organization_id=org_id, cycle_id=c.id, employee_id=tr["ama"], stage="completed")
        db.session.add(a)
        db.session.flush()
        d = DevelopmentAction(organization_id=org_id, appraisal_id=a.id, need="Fire warden duties",
                              action_type="training")
        db.session.add(d)
        db.session.commit()
        did = d.id
    sid = make_session(ca, make_programme(ca))
    page = _main(ca.get(f"/app/training/calendar?development_action_id={did}"))
    assert "Fire warden duties" in page and f"development_action_id={did}" in page
    page = _main(ca.get(f"/app/training/sessions/{sid}?development_action_id={did}"))
    assert f'value="{tr["ama"]}" checked' in page
    ca.post(f"/app/training/sessions/{sid}", data={"employees": [str(tr["ama"])], "development_action_id": str(did)})
    n = _one(app, Nomination, Nomination.employee_id == tr["ama"])
    assert n.source == "development_plan" and n.development_action_id == did
    ca.post(f"/app/training/sessions/{sid}/complete", data={f"att-{n.id}": "attended", f"res-{n.id}": "passed"})
    assert _one(app, DevelopmentAction, DevelopmentAction.id == did).status == "done"


def test_self_uploaded_certificate_needs_verification(app, tr):
    ca, c_ama = tr["client_a"], tr["c_ama"]
    r = c_ama.post("/app/training/me/certificates", data={
        "cert-name": "Defensive driving", "cert-issuer": "DVLA", "cert-issued_on": "2025-06-01",
        "cert-expires_on": (TODAY + timedelta(days=30)).isoformat(),
        "cert-file": (io.BytesIO(PNG), "licence.png")}, content_type="multipart/form-data", follow_redirects=True)
    assert "HR will verify it" in r.get_data(as_text=True)
    c = _one(app, Certificate, Certificate.name == "Defensive driving")
    assert not c.verified and c.file_id
    # bad file content refused
    r = c_ama.post("/app/training/me/certificates", data={
        "cert-name": "Fake", "cert-issued_on": "2025-06-01", "cert-file": (io.BytesIO(b"MZ\x90\x00not a png"), "x.png")},
        content_type="multipart/form-data", follow_redirects=True)
    assert _one(app, Certificate, Certificate.name == "Fake") is None
    # HR sees it as expiring and unverified, and verifies it
    assert "Defensive driving" in _main(ca.get("/app/training/certificates?show=unverified"))
    assert "Defensive driving" in _main(ca.get("/app/training/certificates?show=expiring"))
    assert "Defensive driving" in _main(ca.get("/app/training/"))
    ca.post(f"/app/training/certificates/{c.id}/verify")
    assert _one(app, Certificate, Certificate.id == c.id).verified
    # owner and HR can download; another employee can't
    assert c_ama.get(f"/app/training/certificates/{c.id}/file").status_code == 200
    assert ca.get(f"/app/training/certificates/{c.id}/file").status_code == 200
    add_member(app, tr["org_a"], "yaa@alpha.example.com", "employee")
    with app.app_context():
        u = db.session.scalar(db.select(Employee).where(Employee.id == tr["yaa"]))
        from app.models import User
        u.user_id = db.session.scalar(db.select(User.id).where(User.email == "yaa@alpha.example.com"))
        db.session.commit()
    assert member_client(app, "yaa@alpha.example.com").get(f"/app/training/certificates/{c.id}/file").status_code == 404


def test_hr_records_certificate_and_skill(app, tr):
    ca = tr["client_a"]
    r = ca.post("/app/training/certificates", data={
        "cert-employee_id": str(tr["yaa"]), "cert-name": "ICAG Level 1", "cert-issued_on": "2024-01-01",
        "cert-expires_on": "2023-01-01"})
    assert r.status_code == 200 and "expires before" in _main(r)
    r = ca.post("/app/training/certificates", data={"cert-employee_id": str(tr["yaa"]), "cert-name": "ICAG Level 1",
                                                    "cert-issued_on": "2024-01-01"})
    assert r.status_code == 302 and _one(app, Certificate, Certificate.name == "ICAG Level 1").verified
    ca.post("/app/training/skills", data={"employee_id": str(tr["yaa"]), "skill": "Excel", "level": "3"})
    ca.post("/app/training/skills", data={"employee_id": str(tr["ama"]), "skill": "excel", "level": "1"})
    page = _main(ca.get("/app/training/skills?q=exc&level=2")).split("<tbody>", 1)[1].split("</tbody>")[0]
    assert "Yaa Clerk" in page and "Ama Officer" not in page and "Advanced" in page
    assert "Ama Officer" in _main(ca.get("/app/training/skills?q=excel")).split("<tbody>", 1)[1]


# ---------------------------------------------------------------- reporting & isolation
def test_cost_report_and_csv(app, tr):
    ca = tr["client_a"]
    sid = make_session(ca, make_programme(ca), fixed_cost="600")
    ca.post(f"/app/training/sessions/{sid}", data={"employees": [str(tr["ama"]), str(tr["yaa"]), str(tr["kojo"])]})
    noms = {n: _one(app, Nomination, Nomination.employee_id == tr[n]) for n in ("ama", "yaa", "kojo")}
    ca.post(f"/app/training/sessions/{sid}/complete", data={
        f"att-{noms['ama'].id}": "attended", f"res-{noms['ama'].id}": "passed",
        f"att-{noms['yaa'].id}": "attended", f"res-{noms['yaa'].id}": "attended",
        f"att-{noms['kojo'].id}": "absent"})
    with app.app_context():
        from app.tenancy import set_tenant
        set_tenant(tr["org_a"])
        rep = svc.cost_report(TODAY.year)
    # 2 attendees × 250 + 600 session cost; the absentee costs nothing
    assert str(rep["total"]) == "1100.00" and rep["participants"] == 2 and rep["hours"] == 12
    assert dict(rep["by_department"])["Operations"]["cost"] == 1100
    page = _main(ca.get("/app/training/reports"))
    assert "1,100.00" in page and "Operations" in page
    r = ca.get(f"/app/training/reports/{TODAY.year}.csv")
    assert r.mimetype == "text/csv" and "TOTAL,1,2,12.0,1100.00" in r.get_data(as_text=True)
    assert _one(app, AuditLog, AuditLog.action == "training.report_exported") is not None


def test_tenant_isolation(app, tr):
    ca, cb = tr["client_a"], tr["client_b"]
    _set(app, Organization, tr["org_b"], plan="business")
    pid = make_programme(ca)
    sid = make_session(ca, pid)
    ca.post(f"/app/training/sessions/{sid}", data={"employees": [str(tr["ama"])]})
    n = _one(app, Nomination, Nomination.employee_id == tr["ama"])
    for url in (f"/app/training/sessions/{sid}", f"/app/training/programmes/{pid}",
                f"/app/training/programmes/{pid}/edit", f"/app/training/sessions/{sid}/edit"):
        assert cb.get(url).status_code == 404, url
    assert cb.post(f"/app/training/nominations/{n.id}/withdraw").status_code == 404
    assert cb.post(f"/app/training/sessions/{sid}/cancel", data={"reason": "x"}).status_code == 404
    assert "Fire safety" not in _main(cb.get("/app/training/calendar"))
    # org B can't nominate org A's employee into its own session
    pid_b = make_programme(cb)
    sid_b = make_session(cb, pid_b)
    cb.post(f"/app/training/sessions/{sid_b}", data={"employees": [str(tr["ama"])]})
    assert _count(app, Nomination, Nomination.session_id == sid_b) == 0
    # the same programme code is allowed in another tenant
    assert _one(app, TrainingProgramme, TrainingProgramme.id == pid_b).code == "FIRE-01"


def test_add_months_clamps_month_end():
    assert svc.add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert svc.add_months(date(2024, 1, 31), 1) == date(2024, 2, 29)
    assert svc.add_months(date(2026, 11, 15), 14) == date(2028, 1, 15)
