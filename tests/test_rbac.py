import pytest

from app.extensions import db
from app.models import Role
from app.security.permissions import PERMISSIONS, ROLES, validate_matrix
from tests.conftest import add_member, member_client


def test_matrix_is_valid_and_seeded(app):
    validate_matrix()
    with app.app_context():
        roles = {r.key: r for r in db.session.scalars(db.select(Role))}
        assert set(roles) == set(ROLES)
        for key, (*_, perms) in ROLES.items():
            assert roles[key].permission_keys == perms
    assert len(PERMISSIONS) >= 40


def test_least_privilege_defaults():
    emp = ROLES["employee"][4]
    assert "users.invite" not in emp and "payroll.process" not in emp and "employees.sensitive" not in emp
    assert "relations.manage" not in ROLES["supervisor"][4]
    auditor = ROLES["auditor"][4]
    assert not any(p.endswith(("manage", "process", "approve", "invite")) for p in auditor)
    assert not any(p.startswith("platform.") for p in ROLES["org_admin"][4])
    assert all(p.startswith("platform.") for p in ROLES["super_admin"][4])


ROUTES = [
    ("get", "/app/team/", "users.view"),
    ("get", "/app/team/invite", "users.invite"),
    ("get", "/app/settings", "org.settings"),
    ("get", "/app/settings/branding", "org.branding"),
    ("get", "/app/audit", "audit.view"),
    ("get", "/platform/", "platform.dashboard"),
]


@pytest.mark.parametrize("role_key", [k for k, v in ROLES.items() if v[1] == "organization"])
def test_routes_enforce_permission_matrix(app, two_tenants, role_key):
    email = f"{role_key}@alpha.example.com"
    add_member(app, two_tenants["org_a"], email, role_key)
    c = member_client(app, email)
    perms = ROLES[role_key][4]
    for method, path, perm in ROUTES:
        r = getattr(c, method)(path)
        expected = 200 if perm in perms else 403
        assert r.status_code == expected, f"{role_key} {path} -> {r.status_code}, expected {expected}"
    assert c.get("/app/").status_code == 200  # everyone has the dashboard


def test_employee_cannot_invite_via_direct_post(app, two_tenants):
    c = member_client(app, "efua@alpha.example.com")
    r = c.post("/app/team/invite", data={"email": "x@alpha.example.com", "role": "org_admin"})
    assert r.status_code == 403


def test_hidden_controls_for_employee(app, two_tenants):
    html = member_client(app, "efua@alpha.example.com").get("/app/").get_data(as_text=True)
    assert "Invite user" not in html and "/app/team/" not in html and "/app/settings" not in html
