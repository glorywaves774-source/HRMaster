from app.extensions import db
from app.models.base import TenantScopedMixin, utcnow


class AuditLog(TenantScopedMixin, db.Model):
    """Append-only audit trail. organization_id is NULL for platform-level events."""

    __tablename__ = "audit_logs"
    __tenant_nullable__ = True

    id = db.Column(db.BigInteger().with_variant(db.Integer, "sqlite"), primary_key=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), index=True)
    actor_email = db.Column(db.String(255))  # preserved even if the user is later removed
    action = db.Column(db.String(80), nullable=False, index=True)
    target_type = db.Column(db.String(60))
    target_id = db.Column(db.String(64))
    target_label = db.Column(db.String(255))
    ip_address = db.Column(db.String(45))
    user_agent = db.Column(db.String(255))
    details = db.Column(db.JSON)

    actor = db.relationship("User", foreign_keys=[actor_user_id])

    __table_args__ = (db.Index("ix_audit_logs_org_created", "organization_id", "created_at"),)
