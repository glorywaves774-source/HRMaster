import io
from datetime import date, timedelta

import pytest
from PIL import Image
from sqlalchemy import Text, cast

from app.extensions import db
from app.models import (AuditLog, Department, Employee, EmployeeDocument, EmployeeMovement, EmploymentContract,
                        Organization, Position, StoredFile, User)
from tests.conftest import (add_employee, add_member, employee_payload, invite_link_from, login, make_department,
                            make_position, member_client)

GHANA_CARD = "GHA-123456789-0"


@pytest.fixture
def org(app, two_tenants):
    """Alpha School with departments, positions and a few employees."""
    ca = two_tenants["client_a"]
    make_department(ca, "Academics", "ACAD")
    make_department(ca, "Finance", "FIN")
    with app.app_context():
        acad = db.session.scalar(db.select(Department.id).where(Department.code == "ACAD"))
        fin = db.session.scalar(db.select(Department.id).where(Department.code == "FIN"))
    make_position(ca, "Teacher", acad)
    make_position(ca, "Accountant", fin)
    make_position(ca, "Head Teacher", acad)
    with app.app_context():
        pos = {p.title: p.id for p in db.session.scalars(db.select(Position))}
    return {**two_tenants, "acad": acad, "fin": fin, "pos": pos}


def _png(color="navy", size=(300, 400)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


# ---------------------------------------------------------------- registration & numbering
def test_register_employee_generates_sequential_numbers(app, org):
    ca = org["client_a"]
    e1 = add_employee(app, ca, department_id=org["acad"], position_id=org["pos"]["Teacher"])
    e2 = add_employee(app, ca, first_name="Kojo", last_name="Mensah")
    with app.app_context():
        a, b = db.session.get(Employee, e1), db.session.get(Employee, e2)
        assert (a.employee_number, b.employee_number) == ("AS-0001", "AS-0002")  # "Alpha School" → AS
        assert a.department.name == "Academics" and a.position.title == "Teacher"
        assert a.employment_status == "active" and a.salary_currency == "GHS"
        hire = db.session.scalars(db.select(EmployeeMovement).where(EmployeeMovement.employee_id == e1)).one()
        assert hire.movement_type == "hire" and hire.to_department_id == org["acad"]
        assert db.session.scalar(db.select(db.func.count(AuditLog.id)).where(AuditLog.action == "employee.created")) == 2


def test_numbers_are_per_tenant_and_prefix_configurable(app, org):
    ca, cb = org["client_a"], org["client_b"]
    ca.post("/app/settings/numbering", data={"num-employee_number_prefix": "gak"})
    a = add_employee(app, ca)
    b = add_employee(app, cb, first_name="Yaw")
    with app.app_context():
        assert db.session.get(Employee, a).employee_number == "GAK-0001"
        assert db.session.get(Employee, b).employee_number == "BH-0001"  # independent sequence


def test_custom_number_for_migrated_records_and_skip(app, org):
    ca = org["client_a"]
    a = add_employee(app, ca, employee_number="as-0002")  # legacy number, normalised to upper case
    b = add_employee(app, ca, first_name="Ama")             # auto: AS-0001
    c = add_employee(app, ca, first_name="Abena")           # auto skips taken AS-0002 → AS-0003
    with app.app_context():
        assert [db.session.get(Employee, i).employee_number for i in (a, b, c)] == ["AS-0002", "AS-0001", "AS-0003"]
    r = ca.post("/app/employees/new", data=employee_payload(employee_number="AS-0003"))
    assert r.status_code == 200 and b"already in use" in r.data


def test_validation_errors(app, org):
    ca = org["client_a"]
    r = ca.post("/app/employees/new", data=employee_payload(first_name="", hire_date=""))
    assert r.status_code == 200 and b"This field is required" in r.data
    r = ca.post("/app/employees/new", data=employee_payload(ghana_card_number="12345"))
    assert b"GHA-123456789-0" in r.data
    r = ca.post("/app/employees/new", data=employee_payload(digital_address="nowhere"))
    assert b"AK-039-5028" in r.data
    r = ca.post("/app/employees/new", data=employee_payload(date_of_birth=(date.today() - timedelta(days=365 * 5)).isoformat()))
    assert b"at least 14" in r.data
    r = ca.post("/app/employees/new", data=employee_payload(hire_date="2024-05-01", probation_end_date="2024-01-01"))
    assert b"after the hire date" in r.data
    # position from a different department
    r = ca.post("/app/employees/new", data=employee_payload(department_id=org["fin"], position_id=org["pos"]["Teacher"]))
    assert b"different department" in r.data
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(Employee.id))) == 0


def test_probation_status(app, org):
    e = add_employee(app, org["client_a"], probation_end_date="2024-07-15")
    with app.app_context():
        assert db.session.get(Employee, e).employment_status == "probation"


# ---------------------------------------------------------------- restricted data
def test_sensitive_fields_encrypted_at_rest(app, org):
    e = add_employee(app, org["client_a"], ghana_card_number="gha 123456789 0", ssnit_number="C123456789012",
                     tin="P0012345678", bank_name="GCB Bank", bank_account_number="1021130012345",
                     basic_salary="4500", salary_currency="GHS")
    with app.app_context():
        emp = db.session.get(Employee, e)
        assert emp.ghana_card_number == GHANA_CARD and emp.basic_salary == "4500.00"  # normalised + decrypted
        raw = db.session.execute(db.select(cast(Employee.ghana_card_number, Text), cast(Employee.basic_salary, Text),
                                           cast(Employee.bank_account_number, Text)).where(Employee.id == e)).one()
        for value in raw:
            assert value and value.startswith("gAAAAA")  # Fernet token, not plaintext
        assert GHANA_CARD not in "".join(raw) and "4500" not in "".join(raw)
        assert emp.ghana_card_hash and GHANA_CARD not in emp.ghana_card_hash
        log = db.session.scalars(db.select(AuditLog).where(AuditLog.action == "employee.created")).one()
        assert "ghana_card_number" in log.details["sensitive_fields_set"]
        assert GHANA_CARD not in str(log.details)


def test_duplicate_ghana_card_rejected_within_tenant_only(app, org):
    add_employee(app, org["client_a"], ghana_card_number=GHANA_CARD)
    r = org["client_a"].post("/app/employees/new", data=employee_payload(ghana_card_number="GHA1234567890"))
    assert b"already has this Ghana Card" in r.data
    add_employee(app, org["client_b"], ghana_card_number=GHANA_CARD)  # other tenant: allowed


def test_restricted_fields_masked_and_not_editable_without_permission(app, org):
    e = add_employee(app, org["client_a"], ghana_card_number=GHANA_CARD, basic_salary="9999", bank_account_number="1021130012345")
    add_member(app, org["org_a"], "hro@alpha.example.com", "hr_officer")
    hro = member_client(app, "hro@alpha.example.com")
    html = hro.get(f"/app/employees/{e}").get_data(as_text=True)
    assert GHANA_CARD not in html and "9999" not in html and "1021130012345" not in html
    assert "Restricted" in html and "•••" in html
    form = hro.get(f"/app/employees/{e}/edit").get_data(as_text=True)
    assert "ghana_card_number" not in form and "basic_salary" not in form
    # Posting restricted fields anyway is ignored
    hro.post(f"/app/employees/{e}/edit", data=employee_payload(ghana_card_number="GHA-999999999-9", basic_salary="1"))
    with app.app_context():
        emp = db.session.get(Employee, e)
        assert emp.ghana_card_number == GHANA_CARD and emp.basic_salary == "9999.00"
    # Finance officer sees them
    add_member(app, org["org_a"], "fin@alpha.example.com", "finance_officer")
    html = member_client(app, "fin@alpha.example.com").get(f"/app/employees/{e}").get_data(as_text=True)
    assert GHANA_CARD in html and "9,999.00" in html


def test_update_audits_sensitive_field_names_only(app, org):
    ca = org["client_a"]
    e = add_employee(app, ca)
    r = ca.post(f"/app/employees/{e}/edit", data=employee_payload(phone="+233 20 999 8888", basic_salary="5200"))
    assert r.status_code == 302
    with app.app_context():
        log = db.session.scalars(db.select(AuditLog).where(AuditLog.action == "employee.updated")).one()
        assert log.details["changes"]["phone"]["to"] == "+233 20 999 8888"
        assert log.details["sensitive_fields_changed"] == ["basic_salary"] and "5200" not in str(log.details)


# ---------------------------------------------------------------- scope (dept head / supervisor)
def test_department_head_and_supervisor_scope(app, org):
    ca = org["client_a"]
    head = add_employee(app, ca, first_name="Kofi", last_name="Head", department_id=org["acad"])
    teacher = add_employee(app, ca, first_name="Teach", last_name="Er", department_id=org["acad"])
    acct = add_employee(app, ca, first_name="Acc", last_name="Ount", department_id=org["fin"])
    report = add_employee(app, ca, first_name="Direct", last_name="Report", department_id=org["fin"], supervisor_id=teacher)
    # make Kofi the head of Academics, give both a login
    ca.post(f"/app/departments/{org['acad']}/edit", data={"name": "Academics", "code": "ACAD", "parent_id": "",
                                                          "head_employee_id": str(head), "description": ""})
    with app.app_context():
        for emp_id, email, role in ((head, "head@alpha.example.com", "department_head"),
                                    (teacher, "teach@alpha.example.com", "supervisor")):
            uid = add_member(app, org["org_a"], email, role)
            db.session.get(Employee, emp_id).user_id = uid
        db.session.commit()
    h = member_client(app, "head@alpha.example.com")
    html = h.get("/app/employees/").get_data(as_text=True)
    assert "Teach Er" in html and "Kofi Head" in html and "Acc Ount" not in html
    assert h.get(f"/app/employees/{acct}").status_code == 404
    assert h.get(f"/app/employees/{teacher}").status_code == 200
    assert h.get(f"/app/employees/{teacher}/edit").status_code == 403  # view-only
    s = member_client(app, "teach@alpha.example.com")
    html = s.get("/app/employees/").get_data(as_text=True)
    assert "Direct Report" in html and "Acc Ount" not in html and "Kofi Head" not in html
    # Search respects scope
    assert "Acc Ount" not in s.get("/app/search?q=acc").get_data(as_text=True)
    # Departments/positions admin pages need view_all
    assert s.get("/app/departments").status_code == 403


def test_employee_role_has_no_directory_access(app, org):
    e = add_employee(app, org["client_a"])
    c = member_client(app, "efua@alpha.example.com")
    assert c.get("/app/employees/").status_code == 403
    assert c.get(f"/app/employees/{e}").status_code == 403


def test_supervisor_cycle_rejected(app, org):
    ca = org["client_a"]
    a = add_employee(app, ca, first_name="Ama")
    b = add_employee(app, ca, first_name="Bena", supervisor_id=a)
    r = ca.post(f"/app/employees/{a}/edit", data=employee_payload(first_name="Ama", supervisor_id=b))
    assert b"reports to them" in r.data


# ---------------------------------------------------------------- movements
def test_promotion_transfer_and_history(app, org):
    ca = org["client_a"]
    e = add_employee(app, ca, department_id=org["acad"], position_id=org["pos"]["Teacher"], basic_salary="3000")
    sup = add_employee(app, ca, first_name="Super", last_name="Visor", department_id=org["fin"])
    r = ca.post(f"/app/employees/{e}/promote", data={"position_id": org["pos"]["Head Teacher"], "department_id": "",
                                                     "effective_date": "2025-09-01", "new_salary": "4200", "notes": "Merit"})
    assert r.status_code == 302
    ca.post(f"/app/employees/{e}/transfer", data={"department_id": org["fin"], "position_id": org["pos"]["Accountant"],
                                                  "supervisor_id": sup, "effective_date": "2026-01-05", "notes": ""})
    with app.app_context():
        emp = db.session.get(Employee, e)
        assert emp.position.title == "Accountant" and emp.department_id == org["fin"] and emp.supervisor_id == sup
        assert emp.basic_salary == "4200.00"
        types = [m.movement_type for m in emp.movements]
        assert types == ["transfer", "promotion", "hire"]
        promo = emp.movements.filter(EmployeeMovement.movement_type == "promotion").one()
        assert (promo.from_salary, promo.to_salary) == ("3000.00", "4200.00")
    html = ca.get(f"/app/employees/{e}?tab=history").get_data(as_text=True)
    assert "Promotion" in html and "Teacher → " in html and "4,200.00" in html


def test_exit_deactivates_login_and_ends_contracts(app, org):
    ca = org["client_a"]
    e = add_employee(app, ca, email="kwesi@alpha.example.com")
    # self-service invitation linked to the employee
    r = ca.post(f"/app/employees/{e}/invite", data={"email": "kwesi@alpha.example.com", "role": "employee"})
    link = invite_link_from(r.get_data(as_text=True))
    new = app.test_client()
    new.post(link, data={"full_name": "Kwesi Asante", "password": "Kwes1Password", "confirm": "Kwes1Password"})
    ca.post(f"/app/employees/{e}/contracts", data={"contract_type": "fixed_term", "start_date": "2024-01-15",
                                                   "end_date": "2027-01-14", "reference": "C-1", "document_id": "", "notes": ""})
    with app.app_context():
        emp = db.session.get(Employee, e)
        assert emp.user is not None and emp.user.email == "kwesi@alpha.example.com"
    assert new.get("/app/").status_code == 200
    r = ca.post(f"/app/employees/{e}/status", data={"action": "resignation", "effective_date": "2026-11-30",
                                                    "reason": "Relocating"})
    assert r.status_code == 302
    with app.app_context():
        emp = db.session.get(Employee, e)
        assert emp.employment_status == "resigned" and emp.exit_date == date(2026, 11, 30)
        assert emp.user.active is False
        c = emp.contracts.one()
        assert c.status == "terminated" and c.end_date == date(2026, 11, 30)
    assert new.get("/app/").status_code == 302  # signed out
    # Cannot promote a former employee; can reinstate
    r = ca.post(f"/app/employees/{e}/promote", data={"position_id": org["pos"]["Teacher"], "department_id": "",
                                                     "effective_date": "2026-12-01", "notes": ""}, follow_redirects=True)
    assert b"has left the organization" in r.data
    ca.post(f"/app/employees/{e}/status", data={"action": "reinstatement", "effective_date": "2026-12-10", "reason": ""})
    with app.app_context():
        emp = db.session.get(Employee, e)
        assert emp.employment_status == "active" and emp.exit_date is None


def test_invalid_status_transition(app, org):
    ca = org["client_a"]
    e = add_employee(app, ca)
    r = ca.post(f"/app/employees/{e}/status", data={"action": "confirmation", "effective_date": "2026-01-01"},
                follow_redirects=True)
    assert b"Cannot apply" in r.data


def test_contracts_supersede_and_expiry(app, org):
    ca = org["client_a"]
    e = add_employee(app, ca)
    soon = (date.today() + timedelta(days=10)).isoformat()
    ca.post(f"/app/employees/{e}/contracts", data={"contract_type": "probation", "start_date": "2024-01-15",
                                                   "end_date": "2024-07-14", "reference": "", "document_id": "", "notes": ""})
    ca.post(f"/app/employees/{e}/contracts", data={"contract_type": "fixed_term", "start_date": "2024-07-15",
                                                   "end_date": soon, "reference": "", "document_id": "", "notes": ""})
    r = ca.post(f"/app/employees/{e}/contracts", data={"contract_type": "fixed_term", "start_date": "2025-01-01",
                                                       "end_date": "2024-01-01", "reference": "", "document_id": "", "notes": ""},
                follow_redirects=True)
    assert b"after the start date" in r.data
    with app.app_context():
        cs = db.session.scalars(db.select(EmploymentContract).order_by(EmploymentContract.start_date)).all()
        assert [c.status for c in cs] == ["superseded", "active"] and cs[1].expiring_soon
    assert b"Expiring soon" in ca.get(f"/app/employees/{e}?tab=contracts").data
    assert b"<div class=\"stat-value\">1</div><div class=\"stat-meta\">In the next 30 days" in ca.get("/app/").data


# ---------------------------------------------------------------- files
def test_photo_upload_and_serving(app, org):
    ca = org["client_a"]
    e = add_employee(app, ca)
    r = ca.post(f"/app/employees/{e}/photo", data={"photo": (io.BytesIO(_png()), "me.png")},
                content_type="multipart/form-data")
    assert r.status_code == 302
    r = ca.get(f"/app/employees/{e}/photo")
    assert r.status_code == 200 and r.mimetype == "image/png"
    with Image.open(io.BytesIO(r.data)) as img:
        assert max(img.size) <= 600  # normalised
    bad = ca.post(f"/app/employees/{e}/photo", data={"photo": (io.BytesIO(b"GIF89a fake"), "x.png")},
                  content_type="multipart/form-data", follow_redirects=True)
    assert b"not a valid" in bad.data


def test_documents_upload_validation_download_and_delete(app, org):
    ca = org["client_a"]
    e = add_employee(app, ca)
    up = lambda data, name, **kw: ca.post(f"/app/employees/{e}/documents", content_type="multipart/form-data",
                                          data={"file": (io.BytesIO(data), name), "title": kw.get("title", "Doc"),
                                                "category": "certificate", "expiry_date": "",
                                                **({"confidential": "y"} if kw.get("confidential") else {})},
                                          follow_redirects=True)
    assert b"Document uploaded" in up(PDF, "degree.pdf", title="BSc Certificate").data
    assert b"does not match" in up(b"MZ\x90\x00 evil exe", "invoice.pdf").data          # disguised executable
    assert b"Allowed file types" in up(b"#!/bin/sh", "run.sh").data
    assert b"does not match" in up(b"PK\x03\x04garbage", "cv.docx").data
    with app.app_context():
        doc = db.session.scalars(db.select(EmployeeDocument)).one()
        assert doc.file.content_type == "application/pdf" and doc.file.backend == "database"
    r = ca.get(f"/app/employees/{e}/documents/{doc.id}")
    assert r.status_code == 200 and r.data == PDF
    assert r.headers["Content-Disposition"].startswith("attachment") and "sandbox" in r.headers["Content-Security-Policy"]
    ca.post(f"/app/employees/{e}/documents/{doc.id}/delete")
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(EmployeeDocument.id))) == 0
        assert db.session.scalar(db.select(db.func.count(StoredFile.id))) == 0
        actions = db.session.scalars(db.select(AuditLog.action)).all()
        assert {"employee.document_uploaded", "employee.document_downloaded", "employee.document_deleted"} <= set(actions)


def test_confidential_documents_require_sensitive_permission(app, org):
    ca = org["client_a"]
    e = add_employee(app, ca)
    ca.post(f"/app/employees/{e}/documents", content_type="multipart/form-data",
            data={"file": (io.BytesIO(PDF), "medical.pdf"), "title": "Medical report", "category": "medical",
                  "expiry_date": "", "confidential": "y"})
    with app.app_context():
        doc = db.session.scalars(db.select(EmployeeDocument)).one()
        assert doc.confidential
    add_member(app, org["org_a"], "hro@alpha.example.com", "hr_officer")  # documents but not sensitive
    hro = member_client(app, "hro@alpha.example.com")
    html = hro.get(f"/app/employees/{e}?tab=documents").get_data(as_text=True)
    assert "Medical report" not in html and "1 confidential document(s) hidden" in html
    assert hro.get(f"/app/employees/{e}/documents/{doc.id}").status_code == 404


def test_s3_backend(app, org, monkeypatch):
    moto = pytest.importorskip("moto")
    import boto3
    with moto.mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="hrm-test")
        app.config.update(STORAGE_BACKEND="s3", S3_BUCKET="hrm-test", S3_REGION="us-east-1",
                          S3_ACCESS_KEY_ID="x", S3_SECRET_ACCESS_KEY="y")
        ca = org["client_a"]
        e = add_employee(app, ca)
        ca.post(f"/app/employees/{e}/documents", content_type="multipart/form-data",
                data={"file": (io.BytesIO(PDF), "c.pdf"), "title": "Contract", "category": "contract", "expiry_date": ""})
        with app.app_context():
            doc = db.session.scalars(db.select(EmployeeDocument)).one()
            f = doc.file
            assert f.backend == "s3" and f.data is None and f.storage_key.startswith(f"org/{org['org_a']}/")
        assert ca.get(f"/app/employees/{e}/documents/{doc.id}").data == PDF
        ca.post(f"/app/employees/{e}/documents/{doc.id}/delete")
        objs = boto3.client("s3", region_name="us-east-1").list_objects_v2(Bucket="hrm-test")
        assert objs.get("KeyCount", 0) == 0


# ---------------------------------------------------------------- list, export, id card
def test_list_search_filter_sort(app, org):
    ca = org["client_a"]
    add_employee(app, ca, first_name="Yaa", last_name="Boateng", department_id=org["acad"], hire_date="2020-01-01")
    add_employee(app, ca, first_name="Kwame", last_name="Owusu", department_id=org["fin"], employment_type="contract",
                 hire_date="2025-03-01")
    left = add_employee(app, ca, first_name="Gone", last_name="Away")
    ca.post(f"/app/employees/{left}/status", data={"action": "termination", "effective_date": "2026-01-31", "reason": ""})
    rows = lambda qs: ca.get("/app/employees/" + qs).get_data(as_text=True).count('class="cell-primary"')
    assert rows("") == 2                      # current staff by default
    assert rows("?status=former") == 1
    assert rows("?status=all") == 3
    assert rows(f"?department={org['acad']}") == 1
    assert rows("?type=contract") == 1
    assert rows("?q=owusu") == 1 and rows("?q=AS-0001") == 1 and rows("?q=kwame%20owusu") == 1
    html = ca.get("/app/employees/?sort=hired").get_data(as_text=True)
    assert html.index("Kwame Owusu") < html.index("Yaa Boateng")


def test_export_csv_respects_permissions_and_prevents_formula_injection(app, org):
    ca = org["client_a"]
    add_employee(app, ca, first_name="=HYPERLINK(\"http://evil\")", last_name="Ɛkua", ghana_card_number=GHANA_CARD)
    r = ca.get("/app/employees/?format=csv")
    text = r.data.decode("utf-8-sig")
    assert r.mimetype == "text/csv" and "attachment" in r.headers["Content-Disposition"]
    assert "'=HYPERLINK" in text and "Ɛkua" in text and GHANA_CARD in text  # admin has sensitive access
    add_member(app, org["org_a"], "hro@alpha.example.com", "hr_officer")
    assert member_client(app, "hro@alpha.example.com").get("/app/employees/?format=csv").status_code == 403
    add_member(app, org["org_a"], "hrm@alpha.example.com", "hr_manager")  # export but also sensitive
    add_member(app, org["org_a"], "aud@alpha.example.com", "auditor")
    assert member_client(app, "aud@alpha.example.com").get("/app/employees/?format=csv").status_code == 403
    with app.app_context():
        log = db.session.scalars(db.select(AuditLog).where(AuditLog.action == "employee.exported")).one()
        assert log.details == {"rows": 1, "sensitive": True}


def test_id_card(app, org):
    ca = org["client_a"]
    e = add_employee(app, ca, department_id=org["acad"], position_id=org["pos"]["Teacher"])
    html = ca.get(f"/app/employees/{e}/id-card").get_data(as_text=True)
    assert "Staff Identity Card" in html and "AS-0001" in html and "Teacher" in html and "data-print" in html


# ---------------------------------------------------------------- structure
def test_departments_and_positions_management(app, org):
    ca = org["client_a"]
    r = ca.post("/app/departments/new", data={"name": "academics", "code": "x", "parent_id": "",
                                              "head_employee_id": "", "description": ""})
    # name uniqueness is case-sensitive in the DB; exact duplicate is rejected
    r = ca.post("/app/departments/new", data={"name": "Academics", "code": "", "parent_id": "",
                                              "head_employee_id": "", "description": ""})
    assert r.status_code == 200 and b"already exists" in r.data
    e = add_employee(app, ca, department_id=org["acad"])
    r = ca.post(f"/app/departments/{org['acad']}/close", follow_redirects=True)
    assert b"before closing it" in r.data
    r = ca.post(f"/app/departments/{org['fin']}/close", follow_redirects=True)
    assert b"closed" in r.data
    # closed departments are not offered for new employees
    form = ca.get("/app/employees/new").get_data(as_text=True)
    assert ">Finance<" not in form and ">Academics<" in form
    # parent cycle prevention
    make_department(ca, "Science", "SCI")
    with app.app_context():
        sci = db.session.scalar(db.select(Department.id).where(Department.code == "SCI"))
    ca.post(f"/app/departments/{sci}/edit", data={"name": "Science", "code": "SCI", "parent_id": org["acad"],
                                                  "head_employee_id": "", "description": ""})
    r = ca.post(f"/app/departments/{org['acad']}/edit", data={"name": "Academics", "code": "ACAD", "parent_id": sci,
                                                              "head_employee_id": "", "description": ""})
    assert b"cannot sit under itself" in r.data
    # position archive
    ca.post(f"/app/positions/{org['pos']['Accountant']}/archive")
    with app.app_context():
        assert db.session.get(Position, org["pos"]["Accountant"]).status == "archived"
    html = ca.get("/app/employees/new").get_data(as_text=True)
    assert ">Accountant — Finance<" not in html and ">Teacher — Academics<" in html


def test_structure_requires_permission(app, org):
    add_member(app, org["org_a"], "hro@alpha.example.com", "hr_officer")
    hro = member_client(app, "hro@alpha.example.com")
    assert hro.get("/app/departments").status_code == 200  # view_all
    assert hro.get("/app/departments/new").status_code == 403  # no structure.manage
    assert hro.post(f"/app/departments/{org['acad']}/close").status_code == 403


def test_dashboard_people_stats(app, org):
    ca = org["client_a"]
    add_employee(app, ca, department_id=org["acad"], hire_date=date.today().replace(day=1).isoformat())
    add_employee(app, ca, first_name="Kojo", gender="male", department_id=org["acad"])
    html = ca.get("/app/").get_data(as_text=True)
    assert "Staff by department" in html and "Academics" in html
    assert "1 female · 1 male" in html


def test_key_rotation_cli(app, org):
    from cryptography.fernet import Fernet
    from app.security import crypto
    e = add_employee(app, org["client_a"], ghana_card_number=GHANA_CARD, basic_salary="3100")
    old = app.config["FIELD_ENCRYPTION_KEYS"]
    new = Fernet.generate_key().decode()
    app.config["FIELD_ENCRYPTION_KEYS"] = f"{new},{old}"
    r = app.test_cli_runner().invoke(args=["crypto", "rotate"])
    assert r.exit_code == 0 and "Re-encrypted" in r.output, r.output
    app.config["FIELD_ENCRYPTION_KEYS"] = new  # old key retired
    with app.app_context():
        db.session.expire_all()
        emp = db.session.get(Employee, e)
        assert emp.ghana_card_number == GHANA_CARD and emp.basic_salary == "3100.00"
    app.config["FIELD_ENCRYPTION_KEYS"] = Fernet.generate_key().decode()  # wrong key → loud failure
    with app.app_context():
        with pytest.raises(crypto.DecryptionError):
            db.session.get(Employee, e).ghana_card_number
