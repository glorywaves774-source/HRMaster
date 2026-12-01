"""Integrations (Stage 20): public API keys, outgoing webhooks and accounting export settings.

* ``ApiKey`` — a secret bearer token for the REST API (``/api/v1``). Only a SHA-256 hash is stored; the token
  is shown once when created. Each key has scopes, an optional expiry and IP allow-list, a per-minute rate
  limit window, and acts on behalf of the administrator who created it (used for the audit trail).
* ``ApiIdempotency`` — remembered responses for ``Idempotency-Key`` on POST requests (24 hours).
* ``WebhookEndpoint`` — an HTTPS URL that receives signed JSON events; the signing secret is encrypted.
* ``WebhookDelivery`` — one event sent (or to be sent) to one endpoint, with retries and the last response.
* ``AccountingSettings`` — general-ledger account codes/names for the payroll journal and the export format.
"""
from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow
from app.security.crypto import EncryptedJSON, EncryptedString

DELIVERY_STATUSES = ("queued", "delivered", "failed")
JOURNAL_FORMATS = ("generic", "xero", "quickbooks")


class ApiKey(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "api_keys"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    prefix = db.Column(db.String(24), nullable=False)          # "hrm_live_AbC123xy" — shown in lists and logs
    key_hash = db.Column(db.String(64), nullable=False, unique=True)
    scopes = db.Column(db.JSON, nullable=False, default=list)
    ip_allowlist = db.Column(db.String(500))                   # comma-separated IPs/CIDRs; empty = any
    expires_at = db.Column(db.DateTime(timezone=True))
    revoked_at = db.Column(db.DateTime(timezone=True))
    revoked_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), index=True)
    last_used_at = db.Column(db.DateTime(timezone=True))
    last_used_ip = db.Column(db.String(45))
    request_count = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    rl_window = db.Column(db.Integer, nullable=False, default=0, server_default="0")   # minute number
    rl_count = db.Column(db.Integer, nullable=False, default=0, server_default="0")

    created_by = db.relationship("User", foreign_keys=[created_by_id])

    @property
    def is_active(self):
        if self.revoked_at is not None:
            return False
        if self.expires_at is not None:
            exp = self.expires_at if self.expires_at.tzinfo else self.expires_at.replace(tzinfo=utcnow().tzinfo)
            return exp > utcnow()
        return True

    @property
    def state(self):
        if self.revoked_at is not None:
            return "revoked"
        return "active" if self.is_active else "expired"


class ApiIdempotency(TenantScopedMixin, db.Model):
    __tablename__ = "api_idempotency"

    id = db.Column(db.Integer, primary_key=True)
    api_key_id = db.Column(db.Integer, db.ForeignKey("api_keys.id", ondelete="CASCADE"), nullable=False)
    idem_key = db.Column(db.String(100), nullable=False)
    request_hash = db.Column(db.String(64), nullable=False)
    status_code = db.Column(db.Integer, nullable=False)
    response = db.Column(EncryptedJSON, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)

    __table_args__ = (db.UniqueConstraint("api_key_id", "idem_key", name="uq_api_idempotency_key"),)


class WebhookEndpoint(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "webhook_endpoints"

    id = db.Column(db.Integer, primary_key=True)
    url = db.Column(db.String(500), nullable=False)
    description = db.Column(db.String(200))
    secret = db.Column(EncryptedString, nullable=False)
    events = db.Column(db.JSON, nullable=False, default=list)
    active = db.Column(db.Boolean, nullable=False, default=True)
    disabled_reason = db.Column(db.String(200))
    consecutive_failures = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    last_delivery_at = db.Column(db.DateTime(timezone=True))
    last_success_at = db.Column(db.DateTime(timezone=True))
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    deliveries = db.relationship("WebhookDelivery", back_populates="endpoint", lazy="dynamic",
                                 cascade="all, delete-orphan")


class WebhookDelivery(TenantScopedMixin, db.Model):
    __tablename__ = "webhook_deliveries"

    id = db.Column(db.Integer, primary_key=True)
    endpoint_id = db.Column(db.Integer, db.ForeignKey("webhook_endpoints.id", ondelete="CASCADE"), nullable=False,
                            index=True)
    event_id = db.Column(db.String(40), nullable=False, index=True)
    event = db.Column(db.String(40), nullable=False)
    payload = db.Column(EncryptedJSON, nullable=False)
    status = db.Column(db.String(10), nullable=False, default="queued")
    attempts = db.Column(db.Integer, nullable=False, default=0)
    next_attempt_at = db.Column(db.DateTime(timezone=True), index=True)
    last_status_code = db.Column(db.Integer)
    last_error = db.Column(db.String(300))
    last_response = db.Column(db.String(500))
    duration_ms = db.Column(db.Integer)
    delivered_at = db.Column(db.DateTime(timezone=True))
    redelivery_of_id = db.Column(db.Integer, db.ForeignKey("webhook_deliveries.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)

    endpoint = db.relationship("WebhookEndpoint", back_populates="deliveries")

    __table_args__ = (
        db.CheckConstraint("status IN ('queued', 'delivered', 'failed')", name="status_valid"),
    )


class AccountingSettings(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "accounting_settings"

    id = db.Column(db.Integer, primary_key=True)
    journal_format = db.Column(db.String(20), nullable=False, default="generic")
    accounts = db.Column(db.JSON, nullable=False, default=dict)   # {line_key: {"code": "6000", "name": "Salaries"}}
    split_by_department = db.Column(db.Boolean, nullable=False, default=False)
    tracking_name = db.Column(db.String(40), nullable=False, default="Department")
    xero_tax_rate = db.Column(db.String(40), nullable=False, default="Tax Exempt")
    narration = db.Column(db.String(120), nullable=False, default="Payroll {period}")

    __table_args__ = (
        db.UniqueConstraint("organization_id", name="uq_accounting_settings_org"),
        db.CheckConstraint("journal_format IN ('generic', 'xero', 'quickbooks')", name="format_valid"),
    )
