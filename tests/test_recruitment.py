"""Stage 10: recruitment."""
import io
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import text

from app.extensions import db
from app.models import (Application, AuditLog, Candidate, Employee, EmployeeDocument, Interview, Notification, Offer,
                        Organization, Position, User, Vacancy)
from tests.conftest import add_member, member_client

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
TODAY = date.today()


def _main(resp):
    return resp.get_data(as_text=True).split('id="main"', 1)[1]


def _latest(app, model):
    with app.app_context():
        obj = db.session.scalar(db.select(model).order_by(model.id.desc()))
        db.session.expunge(obj)
        return obj


def _get(app, model, id_):
    with app.app_context():
        obj = db.session.get(model, id_)
        db.session.expunge(obj)
        return obj


def _plan(app, org_id, plan="business"):
    with app.app_context():
        db.session.get(Organization, org_id).plan = plan
        db.session.commit()


def _slug(app, org_id):
    with app.app_context():
        return db.session.get(Organization, org_id).slug


def apply(client, org_slug, job_slug, **over):
    data = {"first_name": "Yaa", "last_name": "Asantewaa", "email": "yaa@example.com", "phone": "0244000001",
            "location": "Kumasi", "cover_letter": "I love finance.", "source": "linkedin", "consent": "y",
            "website": "", "cv": (io.BytesIO(PDF), "cv.pdf")}
    data.update(over)
    return client.post(f"/careers/{org_slug}/jobs/{job_slug}", data=data, content_type="multipart/form-data")


@pytest.fixture
def rec(app, two_tenants):
    ca = two_tenants["client_a"]
    _plan(app, two_tenants["org_a"])
    ca.post("/app/departments/new", data={"name": "Finance", "code": "FIN"})
    with app.app_context():
        from app.models import Department
        fin = db.session.scalar(db.select(Department)).id
    ca.post("/app/positions/new", data={"title": "Accounts Officer", "department_id": fin, "establishment": "1"})
    with app.app_context():
        pos = db.session.scalar(db.select(Position)).id
    hm = add_member(app, two_tenants["org_a"], "hm@alpha.example.com", "department_head")
    panel = add_member(app, two_tenants["org_a"], "panel@alpha.example.com", "supervisor")
    r = ca.post("/app/recruitment/vacancies/new", data={
        "title": "Accounts Officer", "position_id": pos, "department_id": "", "employment_type": "permanent",
        "location": "Accra", "openings": "1", "description": "Keep our books.\n\nReport to the Finance Manager.",
        "requirements": "HND Accounting; 2 years' experience.", "salary_min": "4000", "salary_max": "5500",
        "show_salary": "y", "closing_date": (TODAY + timedelta(days=30)).isoformat(), "is_public": "y",
        "hiring_manager_id": str(hm), "criteria": "Technical skills\nCommunication\nIntegrity", "publish": "1"},
        follow_redirects=True)
    assert b"Vacancy published" in r.data
    v = _latest(app, Vacancy)
    return {**two_tenants, "v": v, "pos": pos, "fin": fin, "hm": hm, "panel": panel,
            "org_slug": _slug(app, two_tenants["org_a"]), "c_hm": member_client(app, "hm@alpha.example.com"),
            "c_panel": member_client(app, "panel@alpha.example.com")}


# ---------------------------------------------------------------- plan & public site
def test_plan_gate(app, two_tenants):
    ca = two_tenants["client_a"]
    assert ca.get("/app/recruitment/").status_code == 402
    assert app.test_client().get(f"/careers/{_slug(app, two_tenants['org_a'])}/").status_code == 404
    assert b'href="/app/recruitment/"' not in ca.get("/app/").data


def test_careers_site_lists_only_open_public_jobs(app, rec):
    ca, anon = rec["client_a"], app.test_client()
    v = rec["v"]
    assert v.reference == f"VAC/{TODAY.year}/0001" and v.slug == "accounts-officer" and v.status == "open"
    ca.post("/app/recruitment/vacancies/new", data={"title": "Driver", "employment_type": "contract",
                                                    "openings": "1", "description": "Drive.", "criteria": ""})
    draft = _latest(app, Vacancy)
    ca.post("/app/recruitment/vacancies/new", data={"title": "Internal Auditor", "employment_type": "permanent",
                                                    "openings": "1", "description": "Audit.", "publish": "1"})
    internal = _latest(app, Vacancy)
    assert internal.is_public is False and internal.status == "open"
    page = anon.get(f"/careers/{rec['org_slug']}/").get_data(as_text=True)
    assert "Accounts Officer" in page and "Driver" not in page and "Internal Auditor" not in page
    job = anon.get(f"/careers/{rec['org_slug']}/jobs/{v.slug}").get_data(as_text=True)
    assert "Keep our books." in job and "4,000.00" in job and "Submit application" in job
    assert anon.get(f"/careers/{rec['org_slug']}/jobs/{draft.slug}").status_code == 404
    assert anon.get(f"/careers/{rec['org_slug']}/jobs/{internal.slug}").status_code == 404
    assert anon.get("/careers/no-such-org/").status_code == 404
    # closed vacancies show but don't accept applications
    ca.post(f"/app/recruitment/vacancies/{v.id}/closed")
    job = anon.get(f"/careers/{rec['org_slug']}/jobs/{v.slug}").get_data(as_text=True)
    assert "Applications closed" in job and "Accounts Officer" not in anon.get(f"/careers/{rec['org_slug']}/").get_data(as_text=True)
    apply(anon, rec["org_slug"], v.slug)
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(Application.id))) == 0


def test_public_application(app, rec):
    anon, v, slug = app.test_client(), rec["v"], rec["org_slug"]
    assert b"Please confirm you agree" in apply(anon, slug, v.slug, consent="").data
    assert b"could not be submitted" in apply(anon, slug, v.slug, website="http://spam.example").data
    r = apply(anon, slug, v.slug, cv=(io.BytesIO(b"MZ\x90 evil"), "cv.pdf"))
    assert b"does not match a valid .pdf" in r.data
    assert b"PDF or Word" in apply(anon, slug, v.slug, cv=(io.BytesIO(b"\x89PNG\r\n\x1a\n...."), "cv.png")).data
    r = apply(anon, slug, v.slug)
    assert r.status_code == 302 and r.headers["Location"].endswith("/thanks")
    assert b"Thank you for applying" in anon.get(r.headers["Location"]).data
    assert b"already applied" in apply(anon, slug, v.slug, email="YAA@example.com").data
    a = _latest(app, Application)
    c = _get(app, Candidate, a.candidate_id)
    assert a.stage == "applied" and a.source == "linkedin" and a.cv_file_id and c.consent_at
    assert c.email == "yaa@example.com" and a.ip_hash and len(a.ip_hash) == 64
    with app.app_context():
        for uid in (rec["admin_a"], rec["hm"]):
            assert db.session.scalar(db.select(Notification).where(
                Notification.user_id == uid, Notification.title == "New applicant for Accounts Officer"))
        assert db.session.scalar(db.select(AuditLog).where(AuditLog.action == "recruitment.application_received")
                                 ).organization_id == rec["org_a"]


def test_signed_in_user_of_another_org_applies_to_the_right_org(app, rec):
    cb = rec["client_b"]
    page = cb.get(f"/careers/{rec['org_slug']}/").get_data(as_text=True)
    assert "Accounts Officer" in page
    apply(cb, rec["org_slug"], rec["v"].slug, email="bob@beta.example.com")
    a = _latest(app, Application)
    assert a.organization_id == rec["org_a"]
    assert cb.get("/app/recruitment/").status_code in (402, 403)  # org B is on Starter


def test_application_rate_limit(app, rec, monkeypatch):
    from app.services import recruitment as svc
    monkeypatch.setattr(svc, "APPLY_LIMIT_PER_HOUR", 2)
    anon = app.test_client()
    for i in range(2):
        assert apply(anon, rec["org_slug"], rec["v"].slug, email=f"p{i}@example.com").status_code == 302
    assert b"Too many applications" in apply(anon, rec["org_slug"], rec["v"].slug, email="p9@example.com").data


# ---------------------------------------------------------------- pipeline, interviews, scoring
def test_pipeline_interview_and_independent_scoring(app, rec):
    ca, c_panel, c_hm = rec["client_a"], rec["c_panel"], rec["c_hm"]
    apply(app.test_client(), rec["org_slug"], rec["v"].slug)
    a = _latest(app, Application)
    url = f"/app/recruitment/applications/{a.id}"
    page = ca.get(url).get_data(as_text=True)
    assert "Yaa Asantewaa" in page and "I love finance." in page and "View CV" in page
    assert ca.get(f"{url}/cv").data == PDF
    r = ca.post(url, data={"which": "stage", "stage-stage": "rejected", "stage-reason": "", "stage-note": ""})
    assert b"Choose a reason" in r.data
    ca.post(url, data={"which": "stage", "stage-stage": "screening", "stage-reason": "", "stage-note": "Good CV"})
    assert _get(app, Application, a.id).stage == "screening"
    # panelist can't see the application before being on a panel
    assert c_panel.get(url).status_code == 404
    when = (datetime.now() + timedelta(days=3)).replace(hour=10, minute=0, second=0, microsecond=0)
    r = ca.post(url, data={"which": "interview", "iv-title": "First interview",
                           "iv-scheduled_at": when.strftime("%Y-%m-%dT%H:%M"), "iv-duration_minutes": "45",
                           "iv-mode": "in_person", "iv-location": "Board room",
                           "iv-panel": [str(rec["admin_a"]), str(rec["panel"])]}, follow_redirects=True)
    assert b"Interview scheduled" in r.data
    assert _get(app, Application, a.id).stage == "interview"
    iv = _latest(app, Interview)
    with app.app_context():
        assert db.session.scalar(db.select(Notification).where(Notification.user_id == rec["panel"],
                                                               Notification.title.like("Interview: Yaa%")))
    # panelist scores; ratings must be 1..5
    ivurl = f"/app/recruitment/interviews/{iv.id}"
    assert b"Score this interview" in c_panel.get(ivurl).data
    r = c_panel.post(ivurl, data={"r0": "5", "r1": "9", "r2": "4", "recommendation": "yes", "comments": ""})
    assert "Rate “Communication” from 1 to 5" in r.get_data(as_text=True)
    c_panel.post(ivurl, data={"r0": "5", "r1": "4", "r2": "3", "recommendation": "yes", "comments": "Solid."})
    assert _get(app, Interview, iv.id).status == "scheduled"  # still waiting for the other panelist
    assert "Yaa Asantewaa" in _main(ca.get("/app/recruitment/interviews"))
    # admin is also on the panel: must score before seeing others
    page = ca.get(ivurl).get_data(as_text=True)
    assert "Submit your own score to see" in page and "Solid." not in page
    ca.post(ivurl, data={"r0": "4", "r1": "4", "r2": "4", "recommendation": "strong_yes", "comments": "Hire."})
    page = ca.get(ivurl).get_data(as_text=True)
    assert "Solid." in page and "Hire." in page
    assert _get(app, Interview, iv.id).status == "completed"
    summary = ca.get(url).get_data(as_text=True)
    assert "4.0" in summary and "Hire × 1" in summary and "Strong hire × 1" in summary
    # a non-panel employee can't score or view
    add_member(app, rec["org_a"], "other@alpha.example.com", "employee")
    other = member_client(app, "other@alpha.example.com")
    assert other.get(ivurl).status_code == 404
    # hiring manager can see the vacancy board and the application
    assert c_hm.get(f"/app/recruitment/vacancies/{rec['v'].id}").status_code == 200
    assert c_hm.get(url).status_code == 200
    assert b"My interviews" in c_panel.get("/app/recruitment/interviews").data


# ---------------------------------------------------------------- offers & hiring
def _offer(app, ca, a, **over):
    data = {"position_id": "", "department_id": "", "employment_type": "permanent",
            "start_date": (TODAY + timedelta(days=30)).isoformat(), "basic_salary": "5,200.00",
            "probation_months": "6", "expires_on": (TODAY + timedelta(days=7)).isoformat(),
            "extra_terms": "Transport allowance GHS 400 a month.", "signatory_name": "Ama Admin",
            "signatory_title": "HR Manager"}
    data.update(over)
    return ca.post(f"/app/recruitment/applications/{a.id}/offer", data=data, follow_redirects=True)


def test_offer_accept_online_and_hire(app, rec):
    ca, anon = rec["client_a"], app.test_client()
    apply(anon, rec["org_slug"], rec["v"].slug)
    a = _latest(app, Application)
    r = _offer(app, ca, a, basic_salary="abc")
    assert b"Enter a valid amount" in r.data
    r = _offer(app, ca, a)
    assert b"Offer saved as a draft" in r.data
    o = _latest(app, Offer)
    assert o.basic_salary == "5200.00" and o.position_id == rec["pos"] and o.status == "draft"
    preview = ca.get(f"/app/recruitment/offers/{o.id}/letter").get_data(as_text=True)
    assert "Draft — not issued" in preview and "GHS 5,200.00" in preview and "Transport allowance" in preview
    with app.app_context():
        raw = db.session.execute(text("SELECT basic_salary FROM offers")).scalar()
    assert "5200" not in raw
    r = ca.post(f"/app/recruitment/offers/{o.id}/issue")
    html = r.get_data(as_text=True)
    assert f"Offer OFF/{TODAY.year}/0001 issued" in html
    link = html.split('id="offer-link" class="mono" readonly value="', 1)[1].split('"', 1)[0]
    path = link.split("://", 1)[1].split("/", 1)[1]
    assert _get(app, Application, a.id).stage == "offer"
    # the token is never stored in clear
    with app.app_context():
        assert path.rsplit("/", 1)[1] not in (db.session.execute(text("SELECT token_hash FROM offers")).scalar() or "")
    page = anon.get("/" + path)
    assert page.status_code == 200 and b"OFFER OF EMPLOYMENT" in page.data and b"Accept the offer" in page.data
    assert page.headers["Referrer-Policy"] == "no-referrer"
    # wrong org slug with a valid token → invalid
    with app.app_context():
        db.session.get(Organization, rec["org_b"]).plan = "business"
        db.session.commit()
    other = "/careers/" + _slug(app, rec["org_b"]) + "/offer/" + path.rsplit("/", 1)[1]
    assert anon.get(other).status_code == 404
    r = anon.post("/" + path, data={"decision": "accept", "note": "Thrilled!"})
    assert b"Welcome aboard" in r.data
    o = _get(app, Offer, o.id)
    assert o.status == "accepted" and o.response_channel == "link" and o.token_hash is None
    assert anon.get("/" + path).status_code == 404  # single use
    with app.app_context():
        assert db.session.scalar(db.select(Notification).where(Notification.user_id == rec["admin_a"],
                                                               Notification.title == "Yaa Asantewaa accepted the offer"))
    # hire → employee record without re-keying
    r = ca.post(f"/app/recruitment/offers/{o.id}/hire", follow_redirects=True)
    assert b"is now employee" in r.data
    with app.app_context():
        emp = db.session.scalar(db.select(Employee).where(Employee.email == "yaa@example.com"))
        assert emp.position_id == rec["pos"] and emp.department_id == rec["fin"] and emp.basic_salary == "5200.00"
        assert emp.hire_date == TODAY + timedelta(days=30) and emp.employment_status == "probation"
        assert emp.probation_end_date is not None and emp.phone == "0244000001"
        doc = db.session.scalar(db.select(EmployeeDocument).where(EmployeeDocument.employee_id == emp.id))
        assert doc.category == "cv" and doc.file_id != _get(app, Application, a.id).cv_file_id
        assert db.session.get(Vacancy, rec["v"].id).status == "filled"
        assert db.session.get(Application, a.id).stage == "hired"
        assert db.session.get(Candidate, a.candidate_id).employee_id == emp.id
    r = ca.post(f"/app/recruitment/offers/{o.id}/hire", follow_redirects=True)
    assert b"hasn&#39;t been converted" in r.data or b"hasn't been converted" in r.data


def test_offer_decline_record_withdraw_and_reoffer(app, rec):
    ca, anon = rec["client_a"], app.test_client()
    apply(anon, rec["org_slug"], rec["v"].slug)
    a1 = _latest(app, Application)
    _offer(app, ca, a1)
    o1 = _latest(app, Offer)
    html = ca.post(f"/app/recruitment/offers/{o1.id}/issue").get_data(as_text=True)
    path = html.split('id="offer-link" class="mono" readonly value="', 1)[1].split('"', 1)[0].split("://", 1)[1].split("/", 1)[1]
    # new link invalidates the old one
    html2 = ca.post(f"/app/recruitment/offers/{o1.id}/link").get_data(as_text=True)
    path2 = html2.split('id="offer-link" class="mono" readonly value="', 1)[1].split('"', 1)[0].split("://", 1)[1].split("/", 1)[1]
    assert anon.get("/" + path).status_code == 404 and anon.get("/" + path2).status_code == 200
    anon.post("/" + path2, data={"decision": "decline", "note": "Accepted elsewhere"})
    assert _get(app, Offer, o1.id).status == "declined" and _get(app, Application, a1.id).stage == "withdrawn"
    # second candidate: HR records acceptance; then withdraw; then re-offer
    apply(anon, rec["org_slug"], rec["v"].slug, email="kwesi@example.com", first_name="Kwesi")
    a2 = _latest(app, Application)
    _offer(app, ca, a2)
    o2 = _latest(app, Offer)
    ca.post(f"/app/recruitment/offers/{o2.id}/issue")
    r = ca.post(f"/app/recruitment/applications/{a2.id}", data={"which": "stage", "stage-stage": "rejected",
                                                               "stage-reason": "other", "stage-note": ""})
    assert b"Withdraw the offer first" in r.data
    r = ca.post(f"/app/recruitment/offers/{o2.id}/withdraw", data={"reason": ""}, follow_redirects=True)
    assert b"Give a reason" in r.data
    ca.post(f"/app/recruitment/offers/{o2.id}/withdraw", data={"reason": "Budget freeze"})
    assert _get(app, Offer, o2.id).status == "withdrawn"
    r = _offer(app, ca, a2, basic_salary="5000")
    assert b"Offer saved as a draft" in r.data
    o2 = _get(app, Offer, o2.id)
    assert o2.status == "draft" and o2.reference is None and o2.basic_salary == "5000.00"
    ca.post(f"/app/recruitment/offers/{o2.id}/issue")
    ca.post(f"/app/recruitment/offers/{o2.id}/accepted")
    o2 = _get(app, Offer, o2.id)
    assert o2.status == "accepted" and o2.response_channel == "recorded" and o2.reference == f"OFF/{TODAY.year}/0003"
    # expiry
    with app.app_context():
        from app.services import recruitment as svc
        o = db.session.get(Offer, o2.id)
        o.status, o.expires_on = "issued", TODAY - timedelta(days=1)
        db.session.commit()
        svc.expire_if_due(o)
        assert db.session.get(Offer, o2.id).status == "expired"


def test_anonymize_candidate(app, rec):
    ca = rec["client_a"]
    apply(app.test_client(), rec["org_slug"], rec["v"].slug)
    a = _latest(app, Application)
    cv_id = a.cv_file_id
    ca.post(f"/app/recruitment/applications/{a.id}", data={"which": "note", "note-note": "Called Yaa on 0244000001"})
    r = ca.post(f"/app/recruitment/candidates/{a.candidate_id}/anonymize", follow_redirects=True)
    assert b"Personal data removed" in r.data
    c = _get(app, Candidate, a.candidate_id)
    assert c.first_name == "Removed" and c.email.endswith("@candidates.invalid") and c.phone is None
    with app.app_context():
        from app.models import StoredFile
        assert db.session.get(StoredFile, cv_id) is None
        notes = db.session.execute(text("SELECT note FROM application_events")).scalars().all()
        assert not any(n and "0244000001" in n for n in notes)
    assert b"Yaa" not in ca.get("/app/recruitment/candidates").data


def test_add_applicant_manually_and_isolation(app, rec):
    ca, cb = rec["client_a"], rec["client_b"]
    r = ca.post(f"/app/recruitment/vacancies/{rec['v'].id}/applicants/new", data={
        "first_name": "Kwaku", "last_name": "Walkin", "email": "kwaku@example.com", "phone": "", "location": "",
        "source": "walk_in", "cover_letter": ""}, content_type="multipart/form-data", follow_redirects=True)
    assert b"Kwaku Walkin added" in r.data
    a = _latest(app, Application)
    assert a.source == "walk_in" and a.created_by_id == rec["admin_a"]
    _plan(app, rec["org_b"])
    for url in (f"/app/recruitment/vacancies/{rec['v'].id}", f"/app/recruitment/applications/{a.id}",
                f"/app/recruitment/candidates/{a.candidate_id}", f"/app/recruitment/vacancies/{rec['v'].id}/edit",
                f"/app/recruitment/applications/{a.id}/cv"):
        assert cb.get(url).status_code == 404, url
    assert b"Walkin" not in cb.get("/app/recruitment/candidates").data
    assert cb.post(f"/app/recruitment/vacancies/{rec['v'].id}/closed").status_code == 404
    # employee without recruitment rights
    add_member(app, rec["org_a"], "emp2@alpha.example.com", "employee")
    e = member_client(app, "emp2@alpha.example.com")
    assert e.get("/app/recruitment/").status_code == 403
    assert e.get(f"/app/recruitment/applications/{a.id}").status_code == 404


def test_pages_render(app, rec):
    ca = rec["client_a"]
    apply(app.test_client(), rec["org_slug"], rec["v"].slug)
    a = _latest(app, Application)
    for url in ("/app/recruitment/", "/app/recruitment/?status=filled", "/app/recruitment/vacancies/new",
                f"/app/recruitment/vacancies/{rec['v'].id}", f"/app/recruitment/vacancies/{rec['v'].id}?view=list",
                f"/app/recruitment/vacancies/{rec['v'].id}/edit", f"/app/recruitment/vacancies/{rec['v'].id}/applicants/new",
                f"/app/recruitment/applications/{a.id}", f"/app/recruitment/applications/{a.id}/offer",
                "/app/recruitment/candidates", f"/app/recruitment/candidates/{a.candidate_id}",
                "/app/recruitment/interviews", "/app/"):
        assert ca.get(url).status_code == 200, url
    board = ca.get(f"/app/recruitment/vacancies/{rec['v'].id}").get_data(as_text=True)
    assert "pipeline-card" in board and "at its approved establishment" not in board
    # fill the establishment → warning appears
    from tests.conftest import add_employee
    add_employee(app, ca, first_name="Existing", last_name="Officer", hire_date="2020-01-06",
                 position_id=rec["pos"])
    assert "at its approved establishment" in ca.get(f"/app/recruitment/vacancies/{rec['v'].id}").get_data(as_text=True)
