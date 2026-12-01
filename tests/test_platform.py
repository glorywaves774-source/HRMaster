from click.testing import CliRunner

from app.extensions import db
from app.models import AuditLog, Organization
from tests.conftest import PASSWORD, login, user_by_email


def make_superadmin(app, email="root@hrmaster.example.com"):
    runner = app.test_cli_runner()
    r = runner.invoke(args=["create-superadmin", "--email", email, "--name", "Platform Root",
                            "--password", PASSWORD])
    assert r.exit_code == 0, r.output
    c = app.test_client()
    assert login(c, email).status_code == 302
    return c


def test_superadmin_cli_and_dashboard(app, two_tenants):
    c = make_superadmin(app)
    r = c.get("/platform/")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "Alpha School" in html and "Beta Hospital" in html
    with app.app_context():
        u = user_by_email("root@hrmaster.example.com")
        assert u.organization_id is None and u.is_platform_user


def test_superadmin_cannot_reach_tenant_pages(app, two_tenants):
    c = make_superadmin(app)
    for path in ("/app/", "/app/team/", "/app/audit", "/app/settings"):
        assert c.get(path).status_code == 403, path
    # Org detail page shows workspace metadata and an aggregate count — never member records
    html = c.get(f"/platform/organizations/{two_tenants['org_a']}").get_data(as_text=True)
    assert "efua@alpha.example.com" not in html and "Efua" not in html
    assert "<dt>User accounts</dt><dd>2</dd>" in html


def test_tenant_users_cannot_reach_platform(two_tenants):
    for path in ("/platform/", "/platform/organizations", "/platform/audit"):
        assert two_tenants["client_a"].get(path).status_code == 403


def test_suspend_and_reactivate(app, two_tenants):
    c = make_superadmin(app)
    org_a = two_tenants["org_a"]
    r = c.post(f"/platform/organizations/{org_a}/suspend", data={"reason": "Unpaid subscription"})
    assert r.status_code == 302
    r = two_tenants["client_a"].get("/app/team/")
    assert r.status_code == 302 and r.headers["Location"].endswith("/app/suspended")
    assert two_tenants["client_a"].get("/app/suspended").status_code == 403
    assert two_tenants["client_b"].get("/app/").status_code == 200  # other tenant unaffected
    with app.app_context():
        log = db.session.scalars(db.select(AuditLog).where(AuditLog.action == "org.suspended")).one()
        assert log.organization_id is None and log.details["reason"] == "Unpaid subscription"
    c.post(f"/platform/organizations/{org_a}/reactivate")
    assert two_tenants["client_a"].get("/app/").status_code == 200
    with app.app_context():
        assert db.session.get(Organization, org_a).status == "trialing"


def test_suspend_requires_reason(app, two_tenants):
    c = make_superadmin(app)
    c.post(f"/platform/organizations/{two_tenants['org_a']}/suspend", data={"reason": ""})
    with app.app_context():
        assert db.session.get(Organization, two_tenants["org_a"]).status == "trialing"


def test_support_admin_cannot_suspend(app, two_tenants):
    from app.models import User
    from app.services.rbac import role_by_key
    with app.app_context():
        u = User(email="support@hrmaster.example.com", full_name="Support Agent", role=role_by_key("platform_support"))
        u.set_password(PASSWORD)
        db.session.add(u)
        db.session.commit()
    c = app.test_client()
    login(c, "support@hrmaster.example.com")
    assert c.get("/platform/organizations").status_code == 200
    assert c.post(f"/platform/organizations/{two_tenants['org_a']}/suspend", data={"reason": "testing"}).status_code == 403


def test_platform_audit_shows_only_platform_events(app, two_tenants):
    c = make_superadmin(app)
    html = c.get("/platform/audit").get_data(as_text=True)
    assert "Created a platform administrator" in html
    # Events inside tenant workspaces are not platform events
    assert "Created the workspace" not in html and "efua@alpha.example.com" not in html
