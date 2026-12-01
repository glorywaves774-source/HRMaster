from app.extensions import db
from app.models import AuditLog, Organization, User
from tests.conftest import create_workspace, onboard, register


def test_full_signup_journey_reaches_protected_dashboard(app, client):
    """Stage 3 acceptance: register → log in → create organization → protected dashboard."""
    register(client, "owner@alpha.example.com", name="Ama Owner")
    r = onboard(client, "Alpha Academy", org_type="school")
    assert r.status_code == 302 and r.headers["Location"].endswith("/app/")
    r = client.get("/app/")
    assert r.status_code == 200
    assert b"Alpha Academy" in r.data and b"Organization Administrator" in r.data
    with app.app_context():
        org = db.session.scalars(db.select(Organization)).one()
        assert org.slug == "alpha-academy" and org.org_type == "school"
        assert org.status == "trialing" and org.trial_days_left in (13, 14)
        assert org.currency == "GHS" and org.timezone == "Africa/Accra"
        user = db.session.scalars(db.select(User)).one()
        assert user.organization_id == org.id and user.role.key == "org_admin"
        logs = db.session.scalars(db.select(AuditLog.action).where(AuditLog.organization_id == org.id)).all()
        assert "org.created" in logs


def test_slugs_are_unique(app):
    create_workspace(app, app.test_client(), "a@x.example.com", "Same Name Ltd")
    create_workspace(app, app.test_client(), "b@x.example.com", "Same Name Ltd")
    with app.app_context():
        assert sorted(db.session.scalars(db.select(Organization.slug))) == ["same-name-ltd", "same-name-ltd-2"]


def test_cannot_onboard_twice(app, client):
    create_workspace(app, client, "once@x.example.com", "Once Org")
    r = client.get("/onboarding/")
    assert r.status_code == 302 and r.headers["Location"].endswith("/app/")
    onboard(client, "Second Org")
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(Organization.id))) == 1


def test_onboarding_validates_input(app, client):
    register(client, "v@x.example.com")
    r = client.post("/onboarding/", data={"name": "", "org_type": "spaceship", "country_code": "GH",
                                          "currency": "GHS", "timezone": "Not/AZone"})
    assert r.status_code == 200
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(Organization.id))) == 0


def test_onboarding_requires_login(client):
    assert "/login" in client.get("/onboarding/").headers["Location"]
