"""Tenant isolation — the most important guarantee of the platform.

Covers the HTTP layer (URL tampering, listing pages, search, files) and the ORM layer
(automatic read filter, write guard, platform context, explicit bypass).
"""
import io

import pytest
from PIL import Image
from flask import g

from app.extensions import db
from app.models import AuditLog, Invitation, Notification, StoredFile, User
from app.tenancy import (TenantViolation, set_platform_context, set_tenant, tenant_bypass)


def _png(color="red"):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, "PNG")
    return buf.getvalue()


# ---------------------------------------------------------------- HTTP layer
def test_team_list_shows_only_own_tenant(two_tenants):
    html = two_tenants["client_a"].get("/app/team/").get_data(as_text=True)
    assert "ama@alpha.example.com" in html and "efua@alpha.example.com" in html
    assert "kofi@beta.example.com" not in html and "yaw@beta.example.com" not in html


def test_search_never_returns_other_tenant_users(two_tenants):
    html = two_tenants["client_a"].get("/app/search?q=beta").get_data(as_text=True)
    assert "kofi@beta.example.com" not in html and "yaw@beta.example.com" not in html
    html = two_tenants["client_a"].get("/app/search?q=yaw").get_data(as_text=True)
    assert "yaw@beta.example.com" not in html


@pytest.mark.parametrize("path", ["/app/team/{id}/deactivate", "/app/team/{id}/reactivate", "/app/team/{id}/role"])
def test_cannot_modify_other_tenant_users_by_url_tampering(app, two_tenants, path):
    ca, emp_b = two_tenants["client_a"], two_tenants["emp_b"]
    r = ca.post(path.format(id=emp_b), data={f"u{emp_b}-role": "org_admin"})
    assert r.status_code == 404
    with app.app_context():
        u = db.session.get(User, emp_b)
        assert u.active is True and u.role.key == "employee"


def test_cannot_revoke_other_tenant_invitation(app, two_tenants):
    cb = two_tenants["client_b"]
    cb.post("/app/team/invite", data={"email": "new@beta.example.com", "role": "employee"})
    with app.app_context():
        inv_id = db.session.scalars(db.select(Invitation.id)).one()
    r = two_tenants["client_a"].post(f"/app/team/invitations/{inv_id}/revoke")
    assert r.status_code == 404
    with app.app_context():
        assert db.session.get(Invitation, inv_id).revoked_at is None


def test_audit_log_page_is_tenant_scoped(two_tenants):
    html_a = two_tenants["client_a"].get("/app/audit").get_data(as_text=True)
    assert "Alpha School" in html_a
    assert "Beta Hospital" not in html_a and "kofi@beta.example.com" not in html_a


def test_invitations_list_is_tenant_scoped(two_tenants):
    two_tenants["client_b"].post("/app/team/invite", data={"email": "secret@beta.example.com", "role": "employee"})
    html = two_tenants["client_a"].get("/app/team/").get_data(as_text=True)
    assert "secret@beta.example.com" not in html


def test_logo_endpoint_serves_only_own_tenant_logo(app, two_tenants):
    cb = two_tenants["client_b"]
    r = cb.post("/app/settings/branding", data={"logo": (io.BytesIO(_png("blue")), "beta.png")},
                content_type="multipart/form-data")
    assert r.status_code == 302
    # Tenant A has no logo; the endpoint takes no id, so B's logo is unreachable for A.
    assert two_tenants["client_a"].get("/app/logo").status_code == 404
    assert cb.get("/app/logo").status_code == 200


def test_notifications_are_private(app, two_tenants):
    html = two_tenants["client_a"].get("/app/notifications").get_data(as_text=True)
    assert "Kofi" not in html  # B's welcome notification


# ---------------------------------------------------------------- ORM layer
def test_orm_reads_are_automatically_filtered(app, two_tenants):
    with app.test_request_context():
        set_tenant(two_tenants["org_a"])
        emails = set(db.session.scalars(db.select(User.email)))
        assert emails == {"ama@alpha.example.com", "efua@alpha.example.com"}
        assert db.session.get(User, two_tenants["emp_b"]) is None  # primary-key lookup too
        assert all(a.organization_id == two_tenants["org_a"] for a in db.session.scalars(db.select(AuditLog)))
        # Joins / relationship loads are filtered as well
        n = db.session.scalars(db.select(Notification).join(User, Notification.user_id == User.id)).all()
        assert all(x.organization_id == two_tenants["org_a"] for x in n)


def test_orm_bulk_update_cannot_touch_other_tenant(app, two_tenants):
    with app.test_request_context():
        set_tenant(two_tenants["org_a"])
        db.session.execute(db.update(User).values(job_title="Hacked"))
        db.session.commit()
    with app.app_context():
        assert db.session.get(User, two_tenants["emp_b"]).job_title is None
        assert db.session.get(User, two_tenants["emp_a"]).job_title == "Hacked"


def test_write_guard_blocks_cross_tenant_inserts(app, two_tenants):
    with app.test_request_context():
        set_tenant(two_tenants["org_a"])
        db.session.add(AuditLog(organization_id=two_tenants["org_b"], action="evil"))
        with pytest.raises(TenantViolation):
            db.session.flush()
        db.session.rollback()


def test_write_guard_blocks_moving_rows_between_tenants(app, two_tenants):
    with app.test_request_context():
        set_tenant(two_tenants["org_a"])
        u = db.session.get(User, two_tenants["emp_a"])
        u.organization_id = two_tenants["org_b"]
        with pytest.raises(TenantViolation):
            db.session.flush()
        db.session.rollback()


def test_new_rows_are_auto_assigned_to_current_tenant(app, two_tenants):
    with app.test_request_context():
        set_tenant(two_tenants["org_a"])
        n = Notification(user_id=two_tenants["emp_a"], title="Hello")
        db.session.add(n)
        db.session.commit()
        assert n.organization_id == two_tenants["org_a"]


def test_platform_context_sees_no_tenant_rows(app, two_tenants):
    with app.test_request_context():
        set_platform_context()
        assert db.session.scalars(db.select(User)).all() == []
        assert db.session.scalars(db.select(StoredFile)).all() == []
        assert all(a.organization_id is None for a in db.session.scalars(db.select(AuditLog)))


def test_explicit_bypass_is_required_and_scoped(app, two_tenants):
    with app.test_request_context():
        set_platform_context()
        with tenant_bypass("test aggregate"):
            assert db.session.scalar(db.select(db.func.count(User.id))) == 4
        assert db.session.scalar(db.select(db.func.count(User.id))) == 0
        assert "test aggregate" in g._tenant_bypass_reasons
        with pytest.raises(ValueError):
            with tenant_bypass(""):
                pass


def test_every_tenant_owned_table_has_non_null_organization_fk(app):
    """Schema-level guard: tenant tables must carry an indexed organization_id FK."""
    from app.models.base import TenantScopedMixin
    nullable_allowed = {"users", "audit_logs", "outbound_messages"}  # platform staff, platform events and e-mails
    for mapper in db.Model.registry.mappers:
        cls = mapper.class_
        if not issubclass(cls, TenantScopedMixin):
            continue
        col = cls.__table__.c.organization_id
        assert col.index, cls
        assert any(fk.column.table.name == "organizations" for fk in col.foreign_keys), cls
        if cls.__tablename__ not in nullable_allowed:
            assert col.nullable is False, cls
