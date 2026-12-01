import hashlib
import secrets
from datetime import timedelta, timezone

from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Invitation(TenantScopedMixin, TimestampMixin, db.Model):
    """Invitation for a person to join an organization with a given role.
    Only a SHA-256 hash of the token is stored."""

    __tablename__ = "invitations"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), nullable=False, index=True)
    full_name = db.Column(db.String(160))
    role_id = db.Column(db.Integer, db.ForeignKey("roles.id", ondelete="RESTRICT"), nullable=False)
    token_hash = db.Column(db.String(64), nullable=False, unique=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="SET NULL"))
    invited_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    accepted_at = db.Column(db.DateTime(timezone=True))
    revoked_at = db.Column(db.DateTime(timezone=True))

    role = db.relationship("Role")
    invited_by = db.relationship("User", foreign_keys=[invited_by_id])
    organization = db.relationship("Organization")
    employee = db.relationship("Employee")

    @classmethod
    def issue(cls, ttl_days: int, **kwargs):
        token = secrets.token_urlsafe(32)
        inv = cls(token_hash=hash_token(token), expires_at=utcnow() + timedelta(days=ttl_days), **kwargs)
        return inv, token

    @property
    def status(self):
        if self.accepted_at:
            return "accepted"
        if self.revoked_at:
            return "revoked"
        exp = self.expires_at if self.expires_at.tzinfo else self.expires_at.replace(tzinfo=timezone.utc)
        if exp < utcnow():
            return "expired"
        return "pending"

    @property
    def is_usable(self):
        return self.status == "pending"
