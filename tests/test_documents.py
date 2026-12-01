"""Stage 14: documents & contracts — library, letters, e-signatures, expiry and reminders."""
import html
import io
from datetime import date, timedelta

import pytest

from app.extensions import db
from app.models import (AuditLog, Department, Document, DocumentAcknowledgement, Employee, EmployeeDocument,
                        EmploymentContract, GeneratedLetter, LetterTemplate, Notification, Organization, ReminderLog,
                        SignatureRequest, StoredFile)
from app.services import documents as svc
from tests.conftest import add_employee, add_member, member_client

TODAY = date.today()
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
PDF2 = b"%PDF-1.4\n2 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


def _main(resp):
    return html.unescape(resp.get_data(as_text=True).split('id="main"', 1)[1])


def _page(resp):
    return html.unescape(resp.get_data(as_text=True))


def _set(app, model, id_, **fields):
    with app.app_context():
        o = db.session.get(model, id_)
        for k, v in fields.items():
            setattr(o, k, v)
        db.session.commit()


def _get(app, model, *where):
    with app.app_context():
        o = db.session.scalar(db.select(model).where(*where).execution_options(skip_tenant_filter=True))
        if o is not None:
            db.session.expunge(o)
        return o


def _count(app, model, *where):
    with app.app_context():
        return len(db.session.scalars(db.select(model).where(*where).execution_options(skip_tenant_filter=True)).all())


def _id_from(resp):
    return int(resp.headers["Location"].rstrip("/").split("/")[-1].split("?")[0])


@pytest.fixture
def dc(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _set(app, Organization, org, plan="professional", address="Plot 12, Spintex Road, Accra", phone="0302 810 455")
    ca.post("/app/departments/new", data={"name": "Operations", "code": "OPS"})
    ca.post("/app/departments/new", data={"name": "Finance", "code": "FIN"})
    with app.app_context():
        ops = db.session.scalar(db.select(Department.id).where(Department.code == "OPS"))
        fin = db.session.scalar(db.select(Department.id).where(Department.code == "FIN"))
    efua = add_employee(app, ca, first_name="Efua", last_name="Mensah", hire_date="2021-03-01", department_id=ops)
    yaw = add_employee(app, ca, first_name="Yaw", last_name="Boateng", hire_date="2022-03-01", department_id=fin,
                       gender="male")
    kojo = add_employee(app, ca, first_name="Kojo", last_name="Nologin", hire_date="2022-03-01", department_id=ops)
    _set(app, Employee, efua, user_id=two_tenants["emp_a"], title="Ms", basic_salary="4500.00",
         salary_currency="GHS", probation_end_date=None)
    u_yaw = add_member(app, org, "yaw@alpha.example.com", "employee")
    _set(app, Employee, yaw, user_id=u_yaw)
    add_member(app, org, "officer@alpha.example.com", "hr_officer")
    return {**two_tenants, "ops": ops, "fin": fin, "efua": efua, "yaw": yaw, "kojo": kojo,
            "c_efua": member_client(app, "efua@alpha.example.com"),
            "c_yaw": member_client(app, "yaw@alpha.example.com"),
            "c_officer": member_client(app, "officer@alpha.example.com")}


def publish(ca, **over):
    data = {"title": "Leave policy", "category_id": "", "description": "How annual, sick and maternity leave work.",
            "audience": "all", "requires_acknowledgement": "y", "notes": "First issue",
            "file": (io.BytesIO(PDF), "leave-policy.pdf")}
    data.update(over)
    if not data["category_id"]:
        ca.get("/app/documents/library")  # seeds the default categories
        with ca.application.app_context():
            from app.models import DocumentCategory
            data["category_id"] = str(db.session.scalar(db.select(DocumentCategory.id).where(
                DocumentCategory.name == "Policies").execution_options(skip_tenant_filter=True)))
    r = ca.post("/app/documents/library/new", data=data, content_type="multipart/form-data")
    assert r.status_code == 302, _main(r)[:2000]
    return _id_from(r)


# ---------------------------------------------------------------- plan gate & RBAC
def test_documents_need_professional_plan(app, two_tenants):
    _set(app, Organization, two_tenants["org_a"], plan="starter")
    ca = two_tenants["client_a"]
    r = ca.get("/app/documents/")
    assert r.status_code == 402 and "part of the Professional plan" in _main(r)
    assert ca.get("/app/me/library").status_code == 402
    assert 'href="/app/documents/"' not in ca.get("/app/").get_data(as_text=True)


def test_rbac(app, dc):
    page = dc["client_a"].get("/app/").get_data(as_text=True)
    assert 'href="/app/documents/"' in page and 'href="/app/documents/expiring"' in page
    c = dc["c_efua"]
    for url in ("/app/documents/", "/app/documents/library", "/app/documents/templates", "/app/documents/letters/new",
                "/app/documents/signatures", "/app/documents/expiring"):
        assert c.get(url).status_code == 403, url
    emp_page = c.get("/app/me/library").get_data(as_text=True)
    assert 'href="/app/me/letters"' in emp_page and 'href="/app/documents/' not in emp_page


# ---------------------------------------------------------------- library
def test_library_versions_audience_and_acknowledgements(app, dc):
    ca, c_efua, c_yaw = dc["client_a"], dc["c_efua"], dc["c_yaw"]
    did = publish(ca, audience="departments", department_ids=[str(dc["ops"])])
    doc = _get(app, Document, Document.id == did)
    assert doc.department_ids == [dc["ops"]] and doc.requires_acknowledgement
    # audience: Efua (Operations) sees and is notified; Yaw (Finance) doesn't
    assert _count(app, Notification, Notification.user_id == dc["emp_a"], Notification.title == "New document: Leave policy") == 1
    assert "Leave policy" in _main(c_efua.get("/app/me/library"))
    assert "Leave policy" not in _main(c_yaw.get("/app/me/library"))
    assert c_yaw.get(f"/app/me/library/{did}").status_code == 404
    v1 = doc.current_version_id
    assert c_yaw.get(f"/app/documents/library/{did}/versions/{v1}/file").status_code == 404
    assert c_efua.get(f"/app/documents/library/{did}/versions/{v1}/file").status_code == 200
    # acknowledgement
    assert "1 document to read and acknowledge" in _main(c_efua.get("/app/me/library"))
    c_efua.post(f"/app/me/library/{did}/acknowledge")
    c_efua.post(f"/app/me/library/{did}/acknowledge")  # idempotent
    assert _count(app, DocumentAcknowledgement) == 1
    page = _main(ca.get(f"/app/documents/library/{did}"))
    assert "1/2 acknowledged" in page  # Efua + Kojo are in Operations
    # reminders go only to people still pending who have a login (Kojo has none) and only once a day
    ca.post(f"/app/documents/library/{did}/remind")
    assert _count(app, ReminderLog) == 0
    # new version: everyone must acknowledge again; old file closed to employees, open to HR
    r = ca.post(f"/app/documents/library/{did}/version", data={"notes": "", "file": (io.BytesIO(PDF2), "v2.pdf")},
                content_type="multipart/form-data", follow_redirects=True)
    assert "What changed" in _page(r)
    ca.post(f"/app/documents/library/{did}/version", data={"notes": "Paternity leave increased to 5 days",
                                                           "file": (io.BytesIO(PDF2), "v2.pdf")},
            content_type="multipart/form-data")
    doc = _get(app, Document, Document.id == did)
    assert doc.current_version_id != v1
    assert "Please acknowledge" in _main(c_efua.get("/app/me/library"))
    assert "Paternity leave increased" in _main(c_efua.get(f"/app/me/library/{did}"))
    assert c_efua.get(f"/app/documents/library/{did}/versions/{v1}/file").status_code == 404
    assert ca.get(f"/app/documents/library/{did}/versions/{v1}/file").status_code == 200
    # archive hides it
    ca.post(f"/app/documents/library/{did}/archive")
    assert c_efua.get(f"/app/me/library/{did}").status_code == 404
    assert _count(app, AuditLog, AuditLog.action == "documents.version_added") == 1


def test_library_validation_and_categories(app, dc):
    ca = dc["client_a"]
    r = ca.post("/app/documents/library/new", data={"title": "x", "category_id": "", "audience": "all"},
                content_type="multipart/form-data")
    assert r.status_code == 200
    ca.post("/app/documents/library/categories", data={"name": "Payroll"})
    r = ca.post("/app/documents/library/categories", data={"name": "payroll"}, follow_redirects=True)
    assert "already exists" in _page(r)
    r = ca.post("/app/documents/library/new", data={"title": "Exe", "category_id": "1", "audience": "departments",
                                                    "file": (io.BytesIO(b"MZ\x90\x00binary"), "evil.pdf")},
                content_type="multipart/form-data")
    assert r.status_code == 200 and _count(app, Document) == 0


# ---------------------------------------------------------------- templates & letters
def test_templates_standard_set_and_validation(app, dc):
    ca = dc["client_a"]
    r = ca.post("/app/documents/templates/standard", follow_redirects=True)
    assert "7 standard templates added" in _page(r)
    r = ca.post("/app/documents/templates/standard", follow_redirects=True)
    assert "already installed" in _page(r)
    assert _count(app, LetterTemplate) == 7
    r = ca.post("/app/documents/templates/new", data={"name": "Bad", "kind": "other", "subject": "Hi",
                                                      "body": "Dear {{ employee.nickname }}, {{ salary }}"})
    assert r.status_code == 200 and "Unknown merge fields" in _main(r)
    assert "employee.nickname" in _main(r)
    r = ca.post("/app/documents/templates/new", data={"name": "Appointment letter", "kind": "other", "subject": "x",
                                                      "body": "x"})
    assert "already exists" in _main(r)


def test_generate_issue_and_freeze_letter(app, dc):
    ca, c_efua, c_yaw = dc["client_a"], dc["c_efua"], dc["c_yaw"]
    ca.post("/app/documents/templates/standard")
    tid = _get(app, LetterTemplate, LetterTemplate.name == "Appointment letter").id
    url = f"/app/documents/letters/new?template_id={tid}&employee_id={dc['efua']}"
    page = _main(ca.get(url))
    # preview: merged values, missing probation date and custom value flagged
    assert "Dear Ms Mensah" in page and "GH₵4,500.00" in page and "Probation end date" in page
    assert "notice period" in page.lower()
    form = {"template_id": str(tid), "employee_id": str(dc["efua"]), "subject": "", "action": "issue",
            "signatory_name": "Ama Asante", "signatory_title": "Head of HR", "share": "y"}
    t = _get(app, LetterTemplate, LetterTemplate.id == tid)
    form["subject"], form["body"] = t.subject, t.body
    r = ca.post(url, data=form, follow_redirects=True)
    assert "Fill in: notice period" in _page(r) and _count(app, GeneratedLetter) == 0
    form["custom-notice_period"] = "one month's <b>"
    r = ca.post(url, data=form)
    assert r.status_code == 302
    letter = _get(app, GeneratedLetter, GeneratedLetter.employee_id == dc["efua"])
    assert letter.reference == f"LTR/{TODAY.year}/0001" and svc.letter_hash(letter.content) == letter.sha256
    assert "one month's <b> notice" in letter.content["body"]
    page = ca.get(f"/app/documents/letters/{letter.id}").get_data(as_text=True)
    assert "one month&#39;s &lt;b&gt; notice" in page  # custom text is escaped, never HTML
    assert "Content matches its fingerprint" in html.unescape(page)
    # the template changing later doesn't touch the issued letter
    _set(app, LetterTemplate, tid, body="Completely different")
    assert "Completely different" not in _main(c_efua.get(f"/app/me/letters/{letter.id}"))
    assert "PAYE income tax" in _main(c_efua.get(f"/app/me/letters/{letter.id}"))
    # other employees can't see it; employee notified
    assert c_yaw.get(f"/app/me/letters/{letter.id}").status_code == 404
    assert _count(app, Notification, Notification.user_id == dc["emp_a"], Notification.title.like("New letter:%")) == 1
    # tampering is detected
    with app.app_context():
        lt = db.session.get(GeneratedLetter, letter.id)
        lt.content = {**lt.content, "body": lt.content["body"].replace("4,500.00", "9,500.00")}
        db.session.commit()
    assert "no longer matches its fingerprint" in _main(ca.get(f"/app/documents/letters/{letter.id}"))
    # void
    ca.post(f"/app/documents/letters/{letter.id}/void", data={"reason": "Issued in error"})
    assert _get(app, GeneratedLetter, GeneratedLetter.id == letter.id).voided_at is not None
    assert "voided" in _main(c_efua.get(f"/app/me/letters/{letter.id}"))


def test_salary_field_needs_restricted_access(app, dc):
    ca, c_officer = dc["client_a"], dc["c_officer"]
    ca.post("/app/documents/templates/standard")
    tid = _get(app, LetterTemplate, LetterTemplate.name == "Appointment letter").id
    page = _main(c_officer.get(f"/app/documents/letters/new?template_id={tid}&employee_id={dc['efua']}"))
    assert "includes the employee's salary" in page and "4,500" not in page
    tid2 = _get(app, LetterTemplate, LetterTemplate.name == "Introduction / employment verification").id
    r = c_officer.post(f"/app/documents/letters/new?template_id={tid2}&employee_id={dc['efua']}", data={
        "template_id": str(tid2), "employee_id": str(dc["efua"]), "action": "issue", "custom-purpose": "a visa application",
        "signatory_name": "Officer", "signatory_title": "HR Officer", "share": "y"})
    assert r.status_code == 302
    letter = _get(app, GeneratedLetter, GeneratedLetter.employee_id == dc["efua"])
    assert "a visa application" in letter.content["body"] and "0302 810 455" in letter.content["body"]


def test_unshared_letter_hidden_from_employee(app, dc):
    ca, c_efua = dc["client_a"], dc["c_efua"]
    ca.post("/app/documents/templates/standard")
    tid = _get(app, LetterTemplate, LetterTemplate.name == "Confirmation of appointment").id
    ca.post(f"/app/documents/letters/new?template_id={tid}&employee_id={dc['efua']}", data={
        "template_id": str(tid), "employee_id": str(dc["efua"]), "action": "issue",
        "custom-effective_date": "1 December 2026", "signatory_name": "A", "signatory_title": "B"})
    letter = _get(app, GeneratedLetter, GeneratedLetter.employee_id == dc["efua"])
    assert not letter.shared_with_employee
    assert c_efua.get(f"/app/me/letters/{letter.id}").status_code == 404
    assert "Confirmation" not in _main(c_efua.get("/app/me/letters"))


# ---------------------------------------------------------------- e-signatures
def _issue(app, ca, dc, emp_key="efua", ask_sign=True):
    ca.post("/app/documents/templates/standard")
    tid = _get(app, LetterTemplate, LetterTemplate.name == "Confirmation of appointment").id
    data = {"template_id": str(tid), "employee_id": str(dc[emp_key]), "action": "issue", "share": "y",
            "custom-effective_date": "1 December 2026", "signatory_name": "Ama Asante", "signatory_title": "Head of HR"}
    if ask_sign:
        data["ask_sign"] = "y"
    r = ca.post(f"/app/documents/letters/new?template_id={tid}&employee_id={dc[emp_key]}", data=data,
                follow_redirects=True)
    return _get(app, GeneratedLetter, GeneratedLetter.employee_id == dc[emp_key]), r


def test_sign_letter_end_to_end(app, dc):
    ca, c_efua, c_yaw = dc["client_a"], dc["c_efua"], dc["c_yaw"]
    letter, _ = _issue(app, ca, dc)
    req = _get(app, SignatureRequest, SignatureRequest.letter_id == letter.id)
    assert req.status == "pending" and req.document_sha256 == letter.sha256 and req.provider == "internal"
    assert req.expires_on == TODAY + timedelta(days=14)
    assert _count(app, Notification, Notification.user_id == dc["emp_a"], Notification.title.like("Please sign:%")) == 1
    # a second request for the same letter is refused
    r = ca.post(f"/app/documents/letters/{letter.id}/request-signature", data={"provider": "internal", "days": "14"},
                follow_redirects=True)
    assert "already waiting for a signature" in _page(r)
    # only the employee can open it
    assert c_yaw.get(f"/app/me/sign/{req.id}").status_code == 404
    assert "Review and sign" in _main(c_efua.get("/app/me/letters"))
    c_efua.get(f"/app/me/sign/{req.id}")
    assert _get(app, SignatureRequest, SignatureRequest.id == req.id).viewed_at is not None
    sign_url = f"/app/me/sign/{req.id}"
    r = c_efua.post(sign_url, data={"typed_name": "Efua Mensah", "password": "Secret123!x"})
    assert "Confirm that you have read" in _main(r)
    r = c_efua.post(sign_url, data={"agree": "y", "typed_name": "Kofi Annan", "password": "Secret123!x"})
    assert "Type your full name" in _main(r)
    r = c_efua.post(sign_url, data={"agree": "y", "typed_name": "Efua Mensah", "password": "wrong-password"})
    assert "password isn't right" in _main(r)
    assert _count(app, AuditLog, AuditLog.action == "documents.signature_password_failed") == 1
    assert _get(app, SignatureRequest, SignatureRequest.id == req.id).status == "pending"
    with app.app_context():
        from app.models import User
        pw = "EfuaSigns2026!"
        u = db.session.get(User, dc["emp_a"])
        u.set_password(pw)
        db.session.commit()
    r = c_efua.post(sign_url, data={"agree": "y", "typed_name": "  efua   MENSAH ", "password": pw},
                    follow_redirects=True)
    assert "Signed. A certificate of completion" in _page(r)
    req = _get(app, SignatureRequest, SignatureRequest.id == req.id)
    assert req.status == "signed" and req.signer_user_id == dc["emp_a"]
    assert req.evidence["sha256_at_signing"] == letter.sha256 and len(req.evidence["ip_hash"]) == 64
    # the letter shows the e-signature; HR certificate verifies integrity; HR was notified
    page = _main(c_efua.get(f"/app/me/letters/{letter.id}"))
    assert "Signed electronically on" in page and "ACCEPTANCE" in page
    page = _main(ca.get(f"/app/documents/signatures/{req.id}?verify=1"))
    assert "Certificate of completion" in page and "Intact." in page and letter.sha256 in page
    assert _count(app, Notification, Notification.title == f"Signed: {req.title}") == 1
    # can't sign twice
    r = c_efua.post(sign_url, data={"agree": "y", "typed_name": "Efua Mensah", "password": pw})
    assert "already signed" in _main(r)


def test_signature_refusals_decline_cancel_expiry(app, dc):
    ca, c_efua = dc["client_a"], dc["c_efua"]
    # no login → can't be asked to sign
    letter_k, r = _issue(app, ca, dc, emp_key="kojo")
    assert "no active HRMaster+ login" in _page(r) and letter_k is not None
    assert _count(app, SignatureRequest) == 0
    # external provider isn't connected
    letter, _ = _issue(app, ca, dc, ask_sign=False)
    r = ca.post(f"/app/documents/letters/{letter.id}/request-signature", data={"provider": "external", "days": "7"},
                follow_redirects=True)
    assert "No external e-signature service is connected" in _page(r)
    ca.post(f"/app/documents/letters/{letter.id}/request-signature", data={"provider": "internal", "days": "7",
                                                                          "message": "Please sign by Friday"})
    req = _get(app, SignatureRequest, SignatureRequest.letter_id == letter.id)
    assert req.message == "Please sign by Friday" and req.expires_on == TODAY + timedelta(days=7)
    # decline needs a reason
    r = c_efua.post(f"/app/me/sign/{req.id}/decline", data={"reason": ""}, follow_redirects=True)
    assert "Tell HR why" in _page(r)
    c_efua.post(f"/app/me/sign/{req.id}/decline", data={"reason": "The effective date is wrong."})
    assert _get(app, SignatureRequest, SignatureRequest.id == req.id).status == "declined"
    # HR re-sends, then cancels
    ca.post(f"/app/documents/letters/{letter.id}/request-signature", data={"provider": "internal", "days": "7"})
    req2 = _get(app, SignatureRequest, SignatureRequest.letter_id == letter.id, SignatureRequest.status == "pending")
    ca.post(f"/app/documents/signatures/{req2.id}/cancel", data={"reason": "Re-issuing"})
    assert _get(app, SignatureRequest, SignatureRequest.id == req2.id).status == "cancelled"
    # an expired request can't be signed
    ca.post(f"/app/documents/letters/{letter.id}/request-signature", data={"provider": "internal", "days": "7"})
    req3 = _get(app, SignatureRequest, SignatureRequest.letter_id == letter.id, SignatureRequest.status == "pending")
    _set(app, SignatureRequest, req3.id, expires_on=TODAY - timedelta(days=1))
    r = c_efua.post(f"/app/me/sign/{req3.id}", data={"agree": "y", "typed_name": "Efua Mensah", "password": "x"})
    assert "expired" in _main(r)
    # voiding cancels a pending request
    _set(app, SignatureRequest, req3.id, expires_on=TODAY + timedelta(days=3))
    ca.post(f"/app/documents/letters/{letter.id}/void", data={"reason": "Wrong date"})
    assert _get(app, SignatureRequest, SignatureRequest.id == req3.id).status == "cancelled"


def test_sign_uploaded_document_and_tamper_detection(app, dc):
    ca, c_efua = dc["client_a"], dc["c_efua"]
    r = ca.post(f"/app/employees/{dc['efua']}/documents", data={
        "file": (io.BytesIO(PDF), "contract.pdf"), "title": "Fixed-term contract 2027", "category": "contract"},
        content_type="multipart/form-data")
    assert r.status_code == 302
    d = _get(app, EmployeeDocument, EmployeeDocument.title == "Fixed-term contract 2027")
    _set(app, EmployeeDocument, d.id, shared_with_employee=False)
    page = _main(ca.get(f"/app/employees/{dc['efua']}?tab=documents"))
    assert "Ask to sign" in page and "Letters" in page
    r = ca.post(f"/app/documents/employee-documents/{d.id}/request-signature", data={"provider": "internal",
                                                                                     "days": "14"})
    req = _get(app, SignatureRequest, SignatureRequest.employee_document_id == d.id)
    assert r.status_code == 302 and req is not None
    assert _get(app, EmployeeDocument, EmployeeDocument.id == d.id).shared_with_employee  # must be readable
    assert c_efua.get(f"/app/me/sign/{req.id}/document").status_code == 200
    # someone changes the stored file after the request
    with app.app_context():
        f = db.session.get(StoredFile, d.file_id)
        f.data = PDF2
        db.session.commit()
    with app.app_context():
        from app.models import User
        u = db.session.get(User, dc["emp_a"])
        u.set_password("EfuaSigns2026!")
        db.session.commit()
    r = c_efua.post(f"/app/me/sign/{req.id}", data={"agree": "y", "typed_name": "Efua Mensah",
                                                    "password": "EfuaSigns2026!"})
    assert "has changed since the request" in _main(r)
    assert _get(app, SignatureRequest, SignatureRequest.id == req.id).status == "pending"
    assert "Changed." in _main(ca.get(f"/app/documents/signatures/{req.id}?verify=1"))
    # restore, sign, and the signed document can't be deleted
    with app.app_context():
        f = db.session.get(StoredFile, d.file_id)
        f.data = PDF
        db.session.commit()
    c_efua.post(f"/app/me/sign/{req.id}", data={"agree": "y", "typed_name": "Efua Mensah",
                                               "password": "EfuaSigns2026!"})
    assert _get(app, SignatureRequest, SignatureRequest.id == req.id).status == "signed"
    r = ca.post(f"/app/employees/{dc['efua']}/documents/{d.id}/delete", follow_redirects=True)
    assert "signed electronically, so it can't be deleted" in _page(r)
    assert _get(app, EmployeeDocument, EmployeeDocument.id == d.id) is not None


# ---------------------------------------------------------------- expiry & reminders
def test_expiry_list_and_reminders(app, dc):
    ca = dc["client_a"]
    ca.post(f"/app/employees/{dc['efua']}/documents", data={
        "file": (io.BytesIO(PDF), "passport.pdf"), "title": "Passport", "category": "identification",
        "expiry_date": (TODAY + timedelta(days=10)).isoformat()}, content_type="multipart/form-data")
    with app.app_context():
        db.session.add(EmploymentContract(organization_id=dc["org_a"], employee_id=dc["yaw"],
                                          contract_type="fixed_term", start_date=TODAY - timedelta(days=300),
                                          end_date=TODAY - timedelta(days=2), status="active"))
        e = db.session.get(Employee, dc["kojo"])
        e.employment_status, e.probation_end_date = "probation", TODAY + timedelta(days=20)
        db.session.commit()
    did = publish(ca, review_date=(TODAY + timedelta(days=5)).isoformat(), requires_acknowledgement="")
    page = _main(ca.get("/app/documents/expiring"))
    for text in ("Passport", "Fixed-term contract", "Probation review", "Leave policy", "2 days overdue"):
        assert text in page, text
    r = ca.post("/app/documents/expiring/remind", follow_redirects=True)
    assert "Reminders sent for 4 items" in _page(r)
    assert _count(app, Notification, Notification.user_id == dc["emp_a"], Notification.title.like("Your Passport%")) == 1
    assert _count(app, Notification, Notification.title == "4 documents need attention") >= 1
    r = ca.post("/app/documents/expiring/remind", follow_redirects=True)
    assert "Nothing new to remind about" in _page(r)
    # the daily CLI picks up again once a week has passed
    with app.app_context():
        for row in db.session.scalars(db.select(ReminderLog).execution_options(skip_tenant_filter=True)):
            row.sent_at = row.sent_at - timedelta(days=8)
        db.session.commit()
    result = app.test_cli_runner().invoke(args=["documents", "send-reminders"])
    assert result.exit_code == 0 and "4 item(s) reminded" in result.output
    assert did


def test_tenant_isolation(app, dc):
    ca, cb = dc["client_a"], dc["client_b"]
    _set(app, Organization, dc["org_b"], plan="professional")
    did = publish(ca)
    letter, _ = _issue(app, ca, dc)
    req = _get(app, SignatureRequest, SignatureRequest.letter_id == letter.id)
    doc = _get(app, Document, Document.id == did)
    for url in (f"/app/documents/library/{did}", f"/app/documents/library/{did}/versions/{doc.current_version_id}/file",
                f"/app/documents/letters/{letter.id}", f"/app/documents/signatures/{req.id}",
                f"/app/me/letters/{letter.id}", f"/app/me/sign/{req.id}"):
        assert cb.get(url).status_code == 404, url
    assert cb.post(f"/app/documents/letters/{letter.id}/void", data={"reason": "x"}).status_code == 404
    assert "Leave policy" not in _main(cb.get("/app/documents/library"))
    # letter references are numbered per organization
    emp_b = add_employee(app, cb, first_name="Kwame", last_name="Beta", hire_date="2020-01-01")
    cb.post("/app/documents/templates/standard")
    tid = _get(app, LetterTemplate, LetterTemplate.organization_id == dc["org_b"],
               LetterTemplate.name == "Confirmation of appointment").id
    cb.post(f"/app/documents/letters/new?template_id={tid}&employee_id={emp_b}", data={
        "template_id": str(tid), "employee_id": str(emp_b), "action": "issue", "custom-effective_date": "x",
        "signatory_name": "K", "signatory_title": "HR"})
    assert _get(app, GeneratedLetter, GeneratedLetter.employee_id == emp_b).reference == f"LTR/{TODAY.year}/0001"


def test_name_matching_and_field_parsing():
    class E:
        title, first_name, middle_name, last_name, full_name = "Dr", "Ama", "Serwaa", "Owusu", "Ama Serwaa Owusu"
    assert svc.name_matches("ama owusu", E) and svc.name_matches("Dr. Ama Owusu", E)
    assert svc.name_matches("AMA SERWAA OWUSU", E) and not svc.name_matches("Ama", E)
    used, custom, unknown = svc.template_fields("Hi {{ employee.first_name }} {{custom.start_day}} {{ x }} {{ a.b }}")
    assert used == ["employee.first_name"] and custom == ["start_day"] and "a.b" in unknown and "{{x}}" in unknown


def test_forms_module_has_no_shadowed_classes():
    import collections
    import re
    from pathlib import Path
    for mod in ("app/forms.py", "app/services/documents.py", "app/models/documents.py"):
        names = re.findall(r"^class (\w+)", (Path(__file__).parent.parent / mod).read_text(), re.M)
        assert [n for n, c in collections.Counter(names).items() if c > 1] == [], mod
