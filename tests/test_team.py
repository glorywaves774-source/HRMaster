from app.extensions import db
from app.models import AuditLog, Invitation, Notification, User
from tests.conftest import add_member, invite_link_from, login, member_client, user_by_email


def _invite(client, email, role="employee", name="New Person"):
    return client.post("/app/team/invite", data={"email": email, "role": role, "full_name": name})


def test_invite_and_accept_flow(app, two_tenants):
    ca = two_tenants["client_a"]
    r = _invite(ca, "kwame@alpha.example.com", role="finance_officer", name="Kwame Boateng")
    assert r.status_code == 200
    link = invite_link_from(r.get_data(as_text=True))
    assert link and "/invite/" in link
    with app.app_context():
        inv = db.session.scalars(db.select(Invitation)).one()
        token = link.rsplit("/", 1)[1]
        assert inv.token_hash != token and len(inv.token_hash) == 64  # only the hash is stored

    new = app.test_client()
    page = new.get(link)
    assert page.status_code == 200 and b"Alpha School" in page.data and b"Kwame Boateng" in page.data
    r = new.post(link, data={"full_name": "Kwame Boateng", "password": "Kw4mePassword1", "confirm": "Kw4mePassword1"})
    assert r.status_code == 302
    assert new.get("/app/").status_code == 200
    with app.app_context():
        u = user_by_email("kwame@alpha.example.com")
        assert u.organization_id == two_tenants["org_a"] and u.role.key == "finance_officer"
        assert db.session.scalars(db.select(Invitation)).one().accepted_at is not None
        # Inviter is notified
        assert db.session.scalar(db.select(db.func.count(Notification.id))
                                 .where(Notification.user_id == two_tenants["admin_a"],
                                        Notification.title.like("%joined%"))) == 1
    # Token cannot be reused
    assert app.test_client().get(link).status_code == 410


def test_revoked_invitation_cannot_be_used(app, two_tenants):
    ca = two_tenants["client_a"]
    link = invite_link_from(_invite(ca, "rev@alpha.example.com").get_data(as_text=True))
    with app.app_context():
        inv_id = db.session.scalars(db.select(Invitation.id)).one()
    ca.post(f"/app/team/invitations/{inv_id}/revoke")
    assert app.test_client().get(link).status_code == 410


def test_invalid_token_404(client):
    assert client.get("/invite/not-a-real-token").status_code == 404


def test_cannot_invite_existing_user_or_duplicate(app, two_tenants):
    ca = two_tenants["client_a"]
    r = _invite(ca, "kofi@beta.example.com")  # exists in another tenant
    assert b"already exists" in r.data
    _invite(ca, "dup@alpha.example.com")
    r = _invite(ca, "dup@alpha.example.com")
    assert b"pending invitation" in r.data


def test_cannot_grant_more_senior_role(app, two_tenants):
    add_member(app, two_tenants["org_a"], "hro@alpha.example.com", "hr_manager")
    c = member_client(app, "hro@alpha.example.com")
    r = _invite(c, "boss@alpha.example.com", role="org_admin")
    assert r.status_code == 200 and b"Not a valid choice" in r.data
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(Invitation.id))) == 0


def test_change_role_and_audit(app, two_tenants):
    ca, emp = two_tenants["client_a"], two_tenants["emp_a"]
    r = ca.post(f"/app/team/{emp}/role", data={f"u{emp}-role": "supervisor"})
    assert r.status_code == 302
    with app.app_context():
        assert db.session.get(User, emp).role.key == "supervisor"
        log = db.session.scalars(db.select(AuditLog).where(AuditLog.action == "user.role_changed")).one()
        assert log.details == {"from": "employee", "to": "supervisor"}
        assert log.organization_id == two_tenants["org_a"]


def test_cannot_demote_last_admin_or_self(app, two_tenants):
    ca, admin = two_tenants["client_a"], two_tenants["admin_a"]
    assert ca.post(f"/app/team/{admin}/role", data={f"u{admin}-role": "employee"}).status_code == 403
    assert ca.post(f"/app/team/{admin}/deactivate").status_code == 403
    with app.app_context():
        assert db.session.get(User, admin).role.key == "org_admin"


def test_last_admin_protection_with_two_admins(app, two_tenants):
    other = add_member(app, two_tenants["org_a"], "admin2@alpha.example.com", "org_admin")
    ca = two_tenants["client_a"]
    assert ca.post(f"/app/team/{other}/deactivate").status_code == 302
    with app.app_context():
        assert db.session.get(User, other).active is False
    # admin2 deactivated → admin_a is the last active admin; admin2 reactivated can't remove them either
    ca.post(f"/app/team/{other}/reactivate")
    c2 = member_client(app, "admin2@alpha.example.com")
    c2.post(f"/app/team/{other}/role", data={f"u{other}-role": "employee"})  # self → 403
    with app.app_context():
        assert db.session.get(User, other).role.key == "org_admin"


def test_deactivated_user_is_signed_out(app, two_tenants):
    c = member_client(app, "efua@alpha.example.com")
    assert c.get("/app/").status_code == 200
    two_tenants["client_a"].post(f"/app/team/{two_tenants['emp_a']}/deactivate")
    r = c.get("/app/")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    assert b"deactivated" in login(app.test_client(), "efua@alpha.example.com").data


def test_team_filters_and_search(two_tenants):
    ca = two_tenants["client_a"]
    for query in ("?role=employee", "?q=efua", "?status=active&q=EFUA"):
        html = ca.get(f"/app/team/{query}").get_data(as_text=True)
        assert html.count('<div class="cell-user">') == 1 and "efua@alpha.example.com" in html, query
    html = ca.get("/app/team/?status=inactive").get_data(as_text=True)
    assert html.count('<div class="cell-user">') == 0
