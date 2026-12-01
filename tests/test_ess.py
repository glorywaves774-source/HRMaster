"""Stage 9: employee self-service."""
import io
from datetime import date

import pytest
from sqlalchemy import text

from app.extensions import db
from app.models import (Announcement, AuditLog, Employee, EmployeeDocument, HRRequest, Notification,
                        ProfileChangeRequest, User)
from tests.conftest import add_employee, add_member, member_client

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


def _main(resp):
    return resp.get_data(as_text=True).split('id="main"', 1)[1].split("toast-region", 1)[0]


def _set(app, emp_id, **fields):
    with app.app_context():
        e = db.session.get(Employee, emp_id)
        for k, v in fields.items():
            setattr(e, k, v)
        db.session.commit()


def _get(app, model, id_):
    with app.app_context():
        obj = db.session.get(model, id_)
        db.session.expunge(obj)
        return obj


def _latest(app, model):
    with app.app_context():
        obj = db.session.scalar(db.select(model).order_by(model.id.desc()))
        db.session.expunge(obj)
        return obj


@pytest.fixture
def ess(app, two_tenants):
    ca = two_tenants["client_a"]
    r = ca.post("/app/departments/new", data={"name": "Finance", "code": "FIN"})
    r = ca.post("/app/departments/new", data={"name": "Academics", "code": "ACA"})
    with app.app_context():
        from app.models import Department
        depts = {d.code: d.id for d in db.session.scalars(db.select(Department))}
    kofi = add_employee(app, ca, first_name="Kofi", last_name="Owusu", hire_date="2019-09-02", gender="male",
                        department_id=depts["FIN"])
    _set(app, kofi, phone="0244111222", bank_name="GCB Bank", bank_account_number="1020304050",
         basic_salary="6500.00", user_id=two_tenants["emp_a"])
    c_kofi = member_client(app, "efua@alpha.example.com")
    hro = add_member(app, two_tenants["org_a"], "hro@alpha.example.com", "hr_officer")
    hrm = add_member(app, two_tenants["org_a"], "hrm@alpha.example.com", "hr_manager")
    teacher = add_employee(app, ca, first_name="Abena", last_name="Teacher", hire_date="2022-01-10",
                           department_id=depts["ACA"])
    tuser = add_member(app, two_tenants["org_a"], "abena@alpha.example.com", "employee")
    _set(app, teacher, user_id=tuser)
    return {**two_tenants, "kofi": kofi, "c_kofi": c_kofi, "c_hro": member_client(app, "hro@alpha.example.com"),
            "c_hrm": member_client(app, "hrm@alpha.example.com"), "hro": hro, "hrm": hrm, "depts": depts,
            "teacher": teacher, "c_teacher": member_client(app, "abena@alpha.example.com")}


# ---------------------------------------------------------------- home
def test_self_service_home_is_the_employee_dashboard(app, ess):
    html = _main(ess["c_kofi"].get("/app/"))
    assert "Hello, Kofi" in html and "What do you need?" in html and "Employment letter" in html
    assert "Clock in" in html
    # HR users keep the HR dashboard but can open their own home
    assert "Hello," not in _main(ess["client_a"].get("/app/"))
    assert ess["client_a"].get("/app/me/").status_code == 200
    r = ess["c_kofi"].post("/app/attendance/me/clock", data={"action": "in", "back": "home"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/app/me/")


def test_unlinked_user_sees_guidance(app, ess):
    add_member(app, ess["org_a"], "nolink@alpha.example.com", "employee")
    c = member_client(app, "nolink@alpha.example.com")
    for url in ("/app/me/profile", "/app/me/requests", "/app/me/documents"):
        assert b"not linked to an employee record" in c.get(url).data


# ---------------------------------------------------------------- profile changes
def test_contact_change_approved_by_hr(app, ess):
    c = ess["c_kofi"]
    r = c.post("/app/me/profile/contact", data={"phone": "not a phone", "alt_phone": "", "email": ""})
    assert b"Enter a valid phone number" in r.data
    r = c.post("/app/me/profile/contact", data={"phone": "0244111222", "alt_phone": "", "email": ""})
    assert b"Nothing has changed" in r.data
    r = c.post("/app/me/profile/contact", data={"phone": "0201234567", "alt_phone": "", "email": "Kofi@Mail.example.com",
                                                "note": "New number"}, follow_redirects=True)
    assert b"Change sent to HR" in r.data
    assert _get(app, Employee, ess["kofi"]).phone == "0244111222"  # unchanged until approved
    r = c.post("/app/me/profile/contact", data={"phone": "0207654321", "alt_phone": "", "email": ""})
    assert b"already have a pending change" in r.data
    req = _latest(app, ProfileChangeRequest)
    assert req.changes["email"]["new"] == "kofi@mail.example.com"
    with app.app_context():
        assert db.session.scalar(db.select(Notification).where(Notification.user_id == ess["hro"],
                                                               Notification.title.like("Kofi Owusu asked%")))
    # employee can't use the HR desk
    assert c.get("/app/requests/").status_code == 403
    assert c.post(f"/app/requests/profile/{req.id}", data={"action": "approve"}).status_code == 403
    # reject needs a note
    r = ess["c_hro"].post(f"/app/requests/profile/{req.id}", data={"action": "reject", "note": ""})
    assert b"Give a reason" in r.data
    r = ess["c_hro"].post(f"/app/requests/profile/{req.id}", data={"action": "approve", "note": ""},
                          follow_redirects=True)
    assert b"Change approved and applied" in r.data
    e = _get(app, Employee, ess["kofi"])
    assert e.phone == "0201234567" and e.email == "kofi@mail.example.com"
    assert b"Contact details" in c.get("/app/me/profile").data
    with app.app_context():
        assert db.session.scalar(db.select(AuditLog).where(AuditLog.action == "ess.profile_change_approved"))


def test_bank_change_needs_evidence_and_restricted_approver(app, ess):
    c = ess["c_kofi"]
    data = {"payment_method": "bank", "bank_name": "Ecobank Ghana", "bank_branch": "Ridge",
            "bank_account_number": "1441000999888", "mobile_money_network": "", "mobile_money_number": ""}
    r = c.post("/app/me/profile/bank", data=data)
    assert b"Attach a bank statement" in r.data
    r = c.post("/app/me/profile/bank", data={**data, "attachment": (io.BytesIO(PDF), "statement.pdf")},
               content_type="multipart/form-data", follow_redirects=True)
    assert b"Change sent to HR" in r.data
    req = _latest(app, ProfileChangeRequest)
    # never stored in the clear
    with app.app_context():
        raw = db.session.execute(text("SELECT changes FROM profile_change_requests WHERE id = :i"),
                                 {"i": req.id}).scalar()
    assert "1441000999888" not in raw and "1020304050" not in raw
    # HR officer has no restricted-data access: can't see or decide
    assert ess["c_hro"].get(f"/app/requests/profile/{req.id}").status_code == 404
    assert b"Ecobank" not in ess["c_hro"].get("/app/requests/?tab=profile").data
    desk = _main(ess["c_hrm"].get("/app/requests/?tab=profile"))
    assert "Bank and payment details" in desk and "Account number" in desk and "1441000999888" not in desk
    page = ess["c_hrm"].get(f"/app/requests/profile/{req.id}").get_data(as_text=True)
    assert "Check before approving" in page and "statement.pdf" in page
    assert ess["c_hrm"].get(f"/app/requests/profile/{req.id}/attachment").data == PDF
    ess["c_hrm"].post(f"/app/requests/profile/{req.id}", data={"action": "approve", "note": ""})
    e = _get(app, Employee, ess["kofi"])
    assert e.bank_name == "Ecobank Ghana" and e.bank_account_number == "1441000999888"
    with app.app_context():
        n = db.session.scalar(db.select(Notification).where(Notification.user_id == ess["emp_a"],
                                                            Notification.title.like("%bank%approved")))
        assert n and "contact HR immediately" in n.body
    # mobile money switch clears bank fields
    r = c.post("/app/me/profile/bank", data={"payment_method": "mobile_money", "bank_name": "", "bank_branch": "",
                                             "bank_account_number": "", "mobile_money_network": "mtn",
                                             "mobile_money_number": "0244999888",
                                             "attachment": (io.BytesIO(PDF), "momo.pdf")},
               content_type="multipart/form-data")
    req = _latest(app, ProfileChangeRequest)
    assert req.changes["bank_name"]["new"] is None and req.changes["mobile_money_number"]["new"] == "0244999888"


def test_cannot_approve_own_change_and_name_change_needs_evidence(app, ess):
    hrm_emp = add_employee(app, ess["client_a"], first_name="Hannah", last_name="Manager", hire_date="2018-01-08")
    _set(app, hrm_emp, user_id=ess["hrm"])
    c = ess["c_hrm"]
    r = c.post("/app/me/profile/personal", data={"title": "Mrs", "first_name": "Hannah", "middle_name": "",
                                                 "last_name": "Mensah", "marital_status": "married"})
    assert b"evidence of the name change" in r.data
    r = c.post("/app/me/profile/address", data={"residential_address": "12 Oxford St, Osu",
                                                "digital_address": "Osu near the castle"})
    assert b"GhanaPost digital address like" in r.data
    c.post("/app/me/profile/address", data={"residential_address": "12 Oxford St, Osu",
                                            "digital_address": "ga1234567"})
    req = _latest(app, ProfileChangeRequest)
    assert req.changes["digital_address"]["new"] == "GA-123-4567"
    page = c.get(f"/app/requests/profile/{req.id}").get_data(as_text=True)
    assert "can't approve changes to your own record" in page
    c.post(f"/app/requests/profile/{req.id}", data={"action": "approve"})
    assert _get(app, ProfileChangeRequest, req.id).status == "pending"
    # cancel
    r = c.post(f"/app/me/profile/changes/{req.id}/cancel", follow_redirects=True)
    assert b"Change request cancelled" in r.data and _get(app, ProfileChangeRequest, req.id).status == "cancelled"
    # someone else's change can't be cancelled by an employee
    ess["c_kofi"].post("/app/me/profile/emergency", data={"emergency_contact_name": "Ama Owusu",
                                                          "emergency_contact_relationship": "Sister",
                                                          "emergency_contact_phone": "0277000111"})
    other = _latest(app, ProfileChangeRequest)
    ess["c_teacher"].post(f"/app/me/profile/changes/{other.id}/cancel")
    assert _get(app, ProfileChangeRequest, other.id).status == "pending"


# ---------------------------------------------------------------- requests & letters
def test_employment_letter_issued_with_reference(app, ess):
    c = ess["c_kofi"]
    r = c.post("/app/me/requests", data={"kind": "employment_letter", "addressee": "", "purpose": ""})
    assert b"Say what the letter is for" in r.data
    r = c.post("/app/me/requests", data={"kind": "employment_letter", "addressee": "The Manager\nGCB Bank",
                                         "purpose": "Car loan application"}, follow_redirects=True)
    assert b"Request sent to HR" in r.data
    req = _latest(app, HRRequest)
    assert c.get(f"/app/me/requests/{req.id}/letter").status_code == 404  # not issued
    page = ess["c_hro"].get(f"/app/requests/hr/{req.id}").get_data(as_text=True)
    assert "Issue letter" in page and "Car loan application" in page
    preview = ess["c_hro"].get(f"/app/requests/hr/{req.id}/preview").get_data(as_text=True)
    assert "Preview — not issued" in preview and "DRAFT" in preview
    r = ess["c_hro"].post(f"/app/requests/hr/{req.id}", data={"action": "issue", "signatory_name": "Esi Badu",
                                                              "signatory_title": "HR Officer", "extra": ""},
                          follow_redirects=True)
    year = date.today().year
    assert f"Letter HR/{year}/0001 issued".encode() in r.data
    letter = c.get(f"/app/me/requests/{req.id}/letter").get_data(as_text=True)
    assert "CONFIRMATION OF EMPLOYMENT" in letter and "Kofi Owusu" in letter and "Car loan application" in letter
    assert "Esi Badu" in letter and f"HR/{year}/0001" in letter and "6,500" not in letter
    assert "The Manager" in letter
    # frozen: later record changes don't alter the issued letter
    _set(app, ess["kofi"], first_name="Kofiii")
    assert "Kofi Owusu" in c.get(f"/app/me/requests/{req.id}/letter").get_data(as_text=True)
    # second letter gets the next number; someone else can't view it
    c.post("/app/me/requests", data={"kind": "introduction_letter", "addressee": "Embassy of Japan, Accra",
                                     "purpose": "Visa application for a conference"})
    req2 = _latest(app, HRRequest)
    ess["c_hro"].post(f"/app/requests/hr/{req2.id}", data={"action": "issue", "signatory_name": "Esi Badu",
                                                           "signatory_title": "HR Officer", "extra": ""})
    assert _get(app, HRRequest, req2.id).reference == f"HR/{year}/0002"
    assert ess["c_teacher"].get(f"/app/me/requests/{req2.id}/letter").status_code == 404
    assert ess["c_teacher"].get(f"/app/me/requests/{req2.id}").status_code == 404
    with app.app_context():
        assert db.session.scalar(db.select(Notification).where(Notification.user_id == ess["emp_a"],
                                                               Notification.title.like("Your employment%ready")))


def test_salary_letter_needs_restricted_access(app, ess):
    c = ess["c_kofi"]
    c.post("/app/me/requests", data={"kind": "salary_letter", "addressee": "", "purpose": "Tenancy agreement"})
    req = _latest(app, HRRequest)
    assert ess["c_hro"].get(f"/app/requests/hr/{req.id}").status_code == 404
    assert b"Salary confirmation" not in ess["c_hro"].get("/app/requests/").data
    ess["c_hrm"].post(f"/app/requests/hr/{req.id}", data={"action": "issue", "signatory_name": "Hannah M",
                                                          "signatory_title": "HR Manager", "extra": "Kofi is a valued member of staff."})
    letter = c.get(f"/app/me/requests/{req.id}/letter").get_data(as_text=True)
    assert "GHS 6,500.00" in letter and "valued member of staff" in letter
    with app.app_context():
        raw = db.session.execute(text("SELECT letter FROM hr_requests WHERE id = :i"), {"i": req.id}).scalar()
    assert "6500" not in raw


def test_general_request_response_decline_and_cancel(app, ess):
    c = ess["c_kofi"]
    r = c.post("/app/me/requests", data={"kind": "document_copy", "details": ""})
    assert b"Tell HR what you need" in r.data
    c.post("/app/me/requests", data={"kind": "document_copy", "details": "A copy of my 2019 contract please"})
    req = _latest(app, HRRequest)
    r = ess["c_hro"].post(f"/app/requests/hr/{req.id}", data={"action": "respond", "response": "Attached.",
                                                              "attachment": (io.BytesIO(PDF), "contract.pdf")},
                          content_type="multipart/form-data", follow_redirects=True)
    assert b"Response sent" in r.data
    assert c.get(f"/app/me/requests/{req.id}/attachment").data == PDF
    assert ess["c_teacher"].get(f"/app/me/requests/{req.id}/attachment").status_code == 404
    c.post("/app/me/requests", data={"kind": "general", "subject": "Rent advance", "details": "Can I get one?"})
    req2 = _latest(app, HRRequest)
    r = ess["c_hro"].post(f"/app/requests/hr/{req2.id}", data={"action": "decline", "response": ""})
    assert b"Give a reason" in r.data
    ess["c_hro"].post(f"/app/requests/hr/{req2.id}", data={"action": "decline", "response": "Not offered."})
    assert _get(app, HRRequest, req2.id).status == "declined"
    c.post("/app/me/requests", data={"kind": "general", "subject": "Parking", "details": "Is there parking?"})
    req3 = _latest(app, HRRequest)
    c.post(f"/app/me/requests/{req3.id}/cancel")
    assert _get(app, HRRequest, req3.id).status == "cancelled"
    r = ess["c_hro"].post(f"/app/requests/hr/{req3.id}", data={"action": "respond", "response": "Yes"},
                          follow_redirects=True)
    assert b"can&#39;t be completed" in r.data or b"can't be completed" in r.data


# ---------------------------------------------------------------- documents
def test_employee_documents_upload_review_and_visibility(app, ess):
    ca, c = ess["client_a"], ess["c_kofi"]
    kofi = ess["kofi"]
    for title, extra in (("Appointment letter", {}), ("Disciplinary note", {"confidential": "y"}),
                         ("HR internal memo", {"shared_with_employee": ""})):
        data = {"title": title, "category": "other", "file": (io.BytesIO(PDF), "x.pdf")}
        if "confidential" in extra:
            data["confidential"] = "y"
        if "shared_with_employee" not in extra:
            data["shared_with_employee"] = "y"
        ca.post(f"/app/employees/{kofi}/documents", data=data, content_type="multipart/form-data")
    page = _main(c.get("/app/me/documents"))
    assert "Appointment letter" in page and "Disciplinary note" not in page and "HR internal memo" not in page
    r = c.post("/app/me/documents", data={"title": "MSc certificate", "category": "certificate",
                                          "file": (io.BytesIO(b"MZ\x90\x00 not a pdf"), "cert.pdf")},
               content_type="multipart/form-data")
    assert "<strong>MSc certificate</strong>" not in _main(c.get("/app/me/documents"))
    r = c.post("/app/me/documents", data={"title": "MSc certificate", "category": "certificate",
                                          "file": (io.BytesIO(PDF), "cert.pdf")},
               content_type="multipart/form-data", follow_redirects=True)
    assert b"HR will review it" in r.data and b"Being reviewed" in r.data
    doc = _latest(app, EmployeeDocument)
    assert doc.submitted_by_employee and doc.review_status == "pending"
    assert b"MSc certificate" in ess["c_hro"].get("/app/requests/?tab=documents").data
    r = ess["c_hro"].post(f"/app/requests/documents/{doc.id}/reject", data={"note": ""}, follow_redirects=True)
    assert b"Give a reason" in r.data
    ess["c_hro"].post(f"/app/requests/documents/{doc.id}/approve", data={"note": ""})
    assert _get(app, EmployeeDocument, doc.id).review_status == "approved"
    assert b"Accepted" in c.get("/app/me/documents").data
    assert c.get(f"/app/me/documents/{doc.id}").data == PDF
    with app.app_context():
        hidden = db.session.scalar(db.select(EmployeeDocument).where(EmployeeDocument.title == "Disciplinary note"))
    assert c.get(f"/app/me/documents/{hidden.id}").status_code == 404
    assert ess["c_teacher"].get(f"/app/me/documents/{doc.id}").status_code == 404
    assert b"Uploaded by employee" in ca.get(f"/app/employees/{kofi}?tab=documents").data


# ---------------------------------------------------------------- announcements
def test_announcements_audience_ack_and_escaping(app, ess):
    ca = ess["client_a"]
    r = ca.post("/app/announcements/new", data={
        "title": "New leave policy", "body": "Please read.\n\nIt starts <b>Monday</b>.", "category": "policy",
        "department_id": "", "requires_ack": "y", "publish": "1"}, follow_redirects=True)
    assert b"Announcement published" in r.data
    everyone = _latest(app, Announcement)
    ca.post("/app/announcements/new", data={"title": "Finance team lunch", "body": "Friday 1pm.",
                                            "category": "event", "department_id": str(ess["depts"]["FIN"]),
                                            "publish": "1"})
    fin = _latest(app, Announcement)
    ca.post("/app/announcements/new", data={"title": "Draft only", "body": "WIP", "category": "general",
                                            "department_id": ""})
    draft = _latest(app, Announcement)
    kofi, teacher = ess["c_kofi"], ess["c_teacher"]
    lst = _main(kofi.get("/app/announcements/"))
    assert "New leave policy" in lst and "Finance team lunch" in lst and "Draft only" not in lst
    assert "Please acknowledge" in lst
    tlst = _main(teacher.get("/app/announcements/"))
    assert "New leave policy" in tlst and "Finance team lunch" not in tlst
    assert teacher.get(f"/app/announcements/{fin.id}").status_code == 404
    assert kofi.get(f"/app/announcements/{draft.id}").status_code == 404
    assert kofi.get(f"/app/announcements/{everyone.id}/edit").status_code == 403
    show = kofi.get(f"/app/announcements/{everyone.id}").get_data(as_text=True)
    assert "&lt;b&gt;Monday&lt;/b&gt;" in show and "<b>Monday</b>" not in show and "I have read this" in show
    kofi.post(f"/app/announcements/{everyone.id}/acknowledge")
    assert "You acknowledged this" in kofi.get(f"/app/announcements/{everyone.id}").get_data(as_text=True)
    stats = ca.get(f"/app/announcements/{everyone.id}").get_data(as_text=True)
    assert "Acknowledged" in stats and "Not yet acknowledged" in stats
    with app.app_context():
        assert db.session.scalar(db.select(Notification).where(
            Notification.user_id == ess["emp_a"], Notification.title == "Action needed: New leave policy"))
        assert not db.session.scalar(db.select(Notification).where(
            Notification.title == "Finance team lunch",
            Notification.user_id == db.session.get(Employee, ess["teacher"]).user_id))
    # expiry hides it
    with app.app_context():
        a = db.session.get(Announcement, fin.id)
        a.expires_on = date(2020, 1, 1)
        db.session.commit()
    assert "Finance team lunch" not in _main(kofi.get("/app/announcements/"))


# ---------------------------------------------------------------- isolation & pages
def test_ess_tenant_isolation(app, ess):
    c = ess["c_kofi"]
    c.post("/app/me/requests", data={"kind": "general", "subject": "Q", "details": "Hi"})
    req = _latest(app, HRRequest)
    c.post("/app/me/profile/contact", data={"phone": "0209999999", "alt_phone": "", "email": ""})
    prof = _latest(app, ProfileChangeRequest)
    ess["client_a"].post("/app/announcements/new", data={"title": "Alpha only", "body": "x", "category": "general",
                                                         "department_id": "", "publish": "1"})
    ann = _latest(app, Announcement)
    cb = ess["client_b"]
    for url in (f"/app/requests/hr/{req.id}", f"/app/requests/profile/{prof.id}", f"/app/announcements/{ann.id}",
                f"/app/me/requests/{req.id}/letter", f"/app/announcements/{ann.id}/edit"):
        assert cb.get(url).status_code == 404, url
    assert b"Alpha only" not in cb.get("/app/announcements/").data
    assert b"Owusu" not in cb.get("/app/requests/").data


def test_pages_render(app, ess):
    for c, urls in ((ess["c_kofi"], ("/app/", "/app/me/", "/app/me/profile", "/app/me/profile/contact",
                                     "/app/me/profile/bank", "/app/me/profile/personal", "/app/me/requests",
                                     "/app/me/requests?kind=salary_letter", "/app/me/documents",
                                     "/app/announcements/")),
                    (ess["client_a"], ("/app/", "/app/requests/", "/app/requests/?tab=profile",
                                       "/app/requests/?tab=documents", "/app/requests/?tab=history",
                                       "/app/announcements/", "/app/announcements/new"))):
        for url in urls:
            assert c.get(url).status_code == 200, url
    bank = ess["c_kofi"].get("/app/me/profile/bank").get_data(as_text=True)
    assert "1020304050" not in bank and "Current ends 4050" in bank
    assert "•••• 4050" in ess["c_kofi"].get("/app/me/profile").get_data(as_text=True)
