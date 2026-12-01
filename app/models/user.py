from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow


class User(UserMixin, TenantScopedMixin, TimestampMixin, db.Model):
    """A login identity.

    Organization users always have ``organization_id``. Platform staff (super admin,
    support, finance) have ``organization_id = NULL`` and a platform-scope role.
    Users without an organization *and* without a role have registered but not yet
    created their workspace (onboarding pending).
    """

    __tablename__ = "users"
    __tenant_nullable__ = True

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), nullable=False, unique=True, index=True)
    full_name = db.Column(db.String(160), nullable=False)
    job_title = db.Column(db.String(120))
    phone = db.Column(db.String(40))
    password_hash = db.Column(db.String(255), nullable=False)
    role_id = db.Column(db.Integer, db.ForeignKey("roles.id", ondelete="RESTRICT"), index=True)
    active = db.Column("is_active", db.Boolean, nullable=False, default=True)

    last_login_at = db.Column(db.DateTime(timezone=True))
    failed_login_count = db.Column(db.Integer, nullable=False, default=0)
    locked_until = db.Column(db.DateTime(timezone=True))
    password_changed_at = db.Column(db.DateTime(timezone=True))

    role = db.relationship("Role", lazy="joined")
    organization = db.relationship("Organization", lazy="joined", foreign_keys="User.organization_id")

    # ---- Flask-Login -------------------------------------------------------
    @property
    def is_active(self):  # deactivated users cannot log in or keep sessions
        return bool(self.active)

    # ---- Passwords ---------------------------------------------------------
    def set_password(self, password: str):
        self.password_hash = generate_password_hash(password)  # scrypt by default
        self.password_changed_at = utcnow()

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

    # ---- Lockout -----------------------------------------------------------
    @property
    def is_locked(self):
        if not self.locked_until:
            return False
        until = self.locked_until
        if until.tzinfo is None:
            from datetime import timezone
            until = until.replace(tzinfo=timezone.utc)
        return until > utcnow()

    # ---- Authorization -----------------------------------------------------
    @property
    def is_platform_user(self):
        return self.organization_id is None and self.role is not None and self.role.scope == "platform"

    @property
    def needs_onboarding(self):
        return self.organization_id is None and self.role is None

    @property
    def permission_keys(self):
        cached = getattr(self, "_perm_cache", None)
        if cached is None:
            cached = self.role.permission_keys if self.role else set()
            self._perm_cache = cached
        return cached

    def has_permission(self, *keys) -> bool:
        """True if the user holds ALL of the given permission keys."""
        return all(k in self.permission_keys for k in keys)

    def has_any_permission(self, *keys) -> bool:
        return any(k in self.permission_keys for k in keys)

    @property
    def initials(self):
        parts = [p for p in (self.full_name or "").split() if p]
        return ("".join(p[0] for p in parts[:2]) or "?").upper()

    @property
    def first_name(self):
        return (self.full_name or "").split(" ")[0]

    def __repr__(self):
        return f"<User {self.email}>"
