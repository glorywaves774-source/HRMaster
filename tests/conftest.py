"""Test fixtures.

Important: the test body does NOT keep an application context pushed while making
requests. If it did, Flask would reuse that context (and its SQLAlchemy session and
``g``) for every test-client request, hiding real-world bugs such as stale identity
maps or leaked tenant context. Assertions open their own short-lived context with
``with app.app_context():``.
"""
import re

import pytest

from app import create_app
from app.extensions import db
from app.models import User
from app.services.rbac import role_by_key, sync_rbac

PASSWORD = "Str0ngPassw0rd!"


@pytest.fixture
def app():
    app = create_app("testing")
    with app.app_context():
        db.drop_all()
        db.create_all()
        sync_rbac()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


def register(client, email, name="Test User", password=PASSWORD):
    return client.post("/register", data={
        "full_name": name, "email": email, "password": password, "confirm": password, "accept_terms": "y",
    })


def onboard(client, org_name, org_type="company"):
    return client.post("/onboarding/", data={
        "name": org_name, "org_type": org_type, "country_code": "GH", "currency": "GHS",
        "timezone": "Africa/Accra", "size_band": "26-100", "industry": "Education", "phone": "+233 24 000 0000",
    })


def login(client, email, password=PASSWORD):
    return client.post("/login", data={"email": email, "password": password})


def logout(client):
    return client.post("/logout")


def user_by_email(email):
    return db.session.execute(db.select(User).where(User.email == email)
                              .execution_options(skip_tenant_filter=True)).scalar_one_or_none()


def create_workspace(app, client, email, org_name):
    """Register + onboard through the real UI. Returns (user_id, org_id)."""
    register(client, email, name=email.split("@")[0].title() + " Admin")
    onboard(client, org_name)
    with app.app_context():
        u = user_by_email(email)
        return u.id, u.organization_id


def add_member(app, org_id, email, role_key, name=None):
    """Create an org member directly (bypassing the invitation UI). Returns user id."""
    with app.app_context():
        u = User(organization_id=org_id, email=email, full_name=name or email.split("@")[0].title(),
                 role=role_by_key(role_key))
        u.set_password(PASSWORD)
        db.session.add(u)
        db.session.commit()
        return u.id


def member_client(app, email):
    c = app.test_client()
    assert login(c, email).status_code == 302
    return c


def invite_link_from(html):
    m = re.search(r'value="(https?://[^"]+/invite/[^"]+)"', html)
    return m.group(1) if m else None


@pytest.fixture
def two_tenants(app):
    """Two organizations, each with an admin and an employee, created via the real UI flow."""
    ca, cb = app.test_client(), app.test_client()
    admin_a, org_a = create_workspace(app, ca, "ama@alpha.example.com", "Alpha School")
    admin_b, org_b = create_workspace(app, cb, "kofi@beta.example.com", "Beta Hospital")
    emp_a = add_member(app, org_a, "efua@alpha.example.com", "employee")
    emp_b = add_member(app, org_b, "yaw@beta.example.com", "employee")
    return {"client_a": ca, "client_b": cb, "admin_a": admin_a, "admin_b": admin_b,
            "org_a": org_a, "org_b": org_b, "emp_a": emp_a, "emp_b": emp_b}


# ---------------------------------------------------------------- Stage 4 helpers
def make_department(client, name, code=None, head=""):
    r = client.post("/app/departments/new", data={"name": name, "code": code or "", "parent_id": "",
                                                  "head_employee_id": str(head), "description": ""})
    assert r.status_code == 302, r.data[:500]


def make_position(client, title, department_id="", grade_id="", establishment=""):
    r = client.post("/app/positions/new", data={"title": title, "department_id": str(department_id),
                                                "grade_id": str(grade_id), "establishment": str(establishment),
                                                "description": ""})
    assert r.status_code == 302, r.data[:500]


def employee_payload(**over):
    data = {"first_name": "Efua", "last_name": "Asante", "middle_name": "", "title": "", "gender": "female",
            "date_of_birth": "1990-05-14", "marital_status": "", "nationality": "Ghanaian", "email": "",
            "phone": "+233 24 111 2222", "alt_phone": "", "residential_address": "", "digital_address": "",
            "emergency_contact_name": "", "emergency_contact_relationship": "", "emergency_contact_phone": "",
            "department_id": "", "position_id": "", "supervisor_id": "", "employment_type": "permanent",
            "hire_date": "2024-01-15", "probation_end_date": "", "employee_number": ""}
    data.update({k: (str(v) if v is not None else "") for k, v in over.items()})
    return data


def add_employee(app, client, **over):
    r = client.post("/app/employees/new", data=employee_payload(**over))
    assert r.status_code == 302, r.get_data(as_text=True)[:3000]
    emp_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
    return emp_id
