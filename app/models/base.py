from datetime import datetime, timezone

from sqlalchemy.orm import declared_attr

from app.extensions import db


def utcnow():
    return datetime.now(timezone.utc)


class TimestampMixin:
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class TenantScopedMixin:
    """Marks a model as organization-owned.

    * adds an indexed ``organization_id`` foreign key (NOT NULL unless the model sets
      ``__tenant_nullable__ = True`` for platform-level rows),
    * every ORM query is automatically filtered to the current tenant (app.tenancy),
    * flushes that would write another tenant's rows are rejected.
    """

    __tenant_nullable__ = False

    @declared_attr
    def organization_id(cls):
        return db.Column(
            db.Integer,
            db.ForeignKey("organizations.id", ondelete="RESTRICT"),
            nullable=cls.__tenant_nullable__,
            index=True,
        )
