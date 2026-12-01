"""Tenant isolation for Stage 4 data: employees, structure, files and history."""
import io

import pytest

from app.extensions import db
from app.models import Department, Employee, EmployeeDocument, EmploymentContract, Position
from tests.conftest import add_employee, make_department, make_position

PDF = b"%PDF-1.4\n%%EOF"


@pytest.fixture
def b_data(app, two_tenants):
    """Beta Hospital data that Alpha School must never reach."""
    cb = two_tenants["client_b"]
    make_department(cb, "Surgery", "SUR")
    with app.app_context():
        dept = db.session.scalar(db.select(Department.id).where(Department.code == "SUR"))
    make_position(cb, "Surgeon", dept)
    with app.app_context():
        pos = db.session.scalar(db.select(Position.id).where(Position.title == "Surgeon"))
    emp = add_employee(app, cb, first_name="Yaw", last_name="Surgeon", department_id=dept, position_id=pos,
                       ghana_card_number="GHA-987654321-0", basic_salary="25000")
    cb.post(f"/app/employees/{emp}/photo", content_type="multipart/form-data",
            data={"photo": (io.BytesIO(__import__("tests.test_employees", fromlist=["_png"])._png()), "p.png")})
    cb.post(f"/app/employees/{emp}/documents", content_type="multipart/form-data",
            data={"file": (io.BytesIO(PDF), "x.pdf"), "title": "Licence", "category": "certificate", "expiry_date": ""})
    cb.post(f"/app/employees/{emp}/contracts", data={"contract_type": "permanent", "start_date": "2024-01-15",
                                                     "end_date": "", "reference": "", "document_id": "", "notes": ""})
    with app.app_context():
        doc = db.session.scalar(db.select(EmployeeDocument.id))
        contract = db.session.scalar(db.select(EmploymentContract.id))
    return {"emp": emp, "dept": dept, "pos": pos, "doc": doc, "contract": contract}


def test_cannot_read_other_tenant_employee_by_url(two_tenants, b_data):
    ca, e = two_tenants["client_a"], b_data["emp"]
    for path in (f"/app/employees/{e}", f"/app/employees/{e}?tab=documents", f"/app/employees/{e}/edit",
                 f"/app/employees/{e}/photo", f"/app/employees/{e}/id-card",
                 f"/app/employees/{e}/documents/{b_data['doc']}",
                 f"/app/departments/{b_data['dept']}/edit", f"/app/positions/{b_data['pos']}/edit"):
        assert ca.get(path).status_code == 404, path


def test_cannot_modify_other_tenant_employee(app, two_tenants, b_data):
    ca, e = two_tenants["client_a"], b_data["emp"]
    posts = {
        f"/app/employees/{e}/edit": {"first_name": "Hacked", "last_name": "X", "hire_date": "2024-01-01", "employment_type": "permanent"},
        f"/app/employees/{e}/status": {"action": "termination", "effective_date": "2026-01-01"},
        f"/app/employees/{e}/promote": {"position_id": b_data["pos"], "effective_date": "2026-01-01"},
        f"/app/employees/{e}/transfer": {"department_id": b_data["dept"], "effective_date": "2026-01-01"},
        f"/app/employees/{e}/contracts": {"contract_type": "permanent", "start_date": "2026-01-01"},
        f"/app/employees/{e}/contracts/{b_data['contract']}/end": {},
        f"/app/employees/{e}/documents/{b_data['doc']}/delete": {},
        f"/app/employees/{e}/invite": {"email": "x@alpha.example.com", "role": "employee"},
        f"/app/departments/{b_data['dept']}/close": {},
        f"/app/positions/{b_data['pos']}/archive": {},
    }
    for path, data in posts.items():
        assert ca.post(path, data=data).status_code == 404, path
    with app.app_context():
        emp = db.session.get(Employee, e)
        assert emp.first_name == "Yaw" and emp.employment_status == "active"
        assert db.session.get(EmploymentContract, b_data["contract"]).status == "active"
        assert db.session.get(EmployeeDocument, b_data["doc"]) is not None
        assert db.session.get(Department, b_data["dept"]).status == "active"
        assert db.session.get(Position, b_data["pos"]).status == "active"


def test_cannot_reference_other_tenant_structure(app, two_tenants, b_data):
    """Foreign department/position/supervisor ids are rejected on create and move."""
    ca = two_tenants["client_a"]
    from tests.conftest import employee_payload
    for over in ({"department_id": b_data["dept"]}, {"position_id": b_data["pos"]}, {"supervisor_id": b_data["emp"]}):
        r = ca.post("/app/employees/new", data=employee_payload(**over))
        assert r.status_code == 200, over  # form re-rendered with error, nothing created
    mine = add_employee(app, ca)
    ca.post(f"/app/employees/{mine}/transfer", data={"department_id": b_data["dept"], "effective_date": "2026-01-01"})
    with app.app_context():
        assert db.session.get(Employee, mine).department_id is None
        assert db.session.scalar(db.select(db.func.count(Employee.id))
                                 .where(Employee.organization_id == two_tenants["org_a"])) == 1


def test_lists_search_export_and_dashboard_are_tenant_scoped(two_tenants, b_data):
    ca = two_tenants["client_a"]
    for path in ("/app/employees/?status=all", "/app/search?q=surgeon", "/app/departments", "/app/positions",
                 "/app/employees/?format=csv", "/app/", "/app/employees/new"):
        body = ca.get(path).get_data(as_text=True)
        assert "Surgeon" not in body and "Surgery" not in body and "GHA-987654321-0" not in body, path


def test_new_tenant_rows_get_current_org(app, two_tenants, b_data):
    ca = two_tenants["client_a"]
    e = add_employee(app, ca)
    with app.app_context():
        assert db.session.get(Employee, e).organization_id == two_tenants["org_a"]
