"""Notifications delivery (Stage 17): e-mail and SMS channels, preferences, outbox and approval delegation.

* ``MessagingSettings`` — per organization: sender name, reply-to address, SMS on/off, SMS sender ID and a
  monthly SMS cap (SMS costs money, so it is off until an administrator turns it on).
* ``NotificationPreference`` — per user and category: in-app, e-mail, SMS. Missing rows mean the defaults
  in ``app.services.notifications.CATEGORIES``.
* ``OutboundMessage`` — the outbox. Every e-mail and SMS is queued here first, then delivered by
  ``flask notifications deliver`` (cron) with retries; addresses, bodies and attachments are encrypted.
* ``ApprovalDelegation`` — "I'm away: let this colleague approve for me" between two dates.
"""
from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow
from app.security.crypto import EncryptedJSON, EncryptedString

CHANNELS = ("email", "sms", "push")
MESSAGE_STATUSES = ("queued", "sent", "failed", "cancelled", "skipped")


def _in(values):
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


class MessagingSettings(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "messaging_settings"

    id = db.Column(db.Integer, primary_key=True)
    email_enabled = db.Column(db.Boolean, nullable=False, default=True)
    sender_name = db.Column(db.String(80))           # "Kente Logistics HR" (address comes from EMAIL_FROM)
    reply_to = db.Column(db.String(255))
    sms_enabled = db.Column(db.Boolean, nullable=False, default=False)
    sms_sender_id = db.Column(db.String(11))          # alphanumeric, registered with the SMS provider
    sms_monthly_limit = db.Column(db.Integer, nullable=False, default=500)

    __table_args__ = (
        db.UniqueConstraint("organization_id", name="uq_messaging_settings_org"),
        db.CheckConstraint("sms_monthly_limit >= 0", name="sms_limit_positive"),
    )


class NotificationPreference(TenantScopedMixin, db.Model):
    __tablename__ = "notification_preferences"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    category = db.Column(db.String(30), nullable=False)
    in_app = db.Column(db.Boolean, nullable=False, default=True)
    email = db.Column(db.Boolean, nullable=False, default=True)
    sms = db.Column(db.Boolean, nullable=False, default=False)

    __table_args__ = (db.UniqueConstraint("user_id", "category", name="uq_notification_pref_user_category"),)


class OutboundMessage(TenantScopedMixin, db.Model):
    __tablename__ = "outbound_messages"
    __tenant_nullable__ = True  # platform e-mails (e.g. password reset for platform staff)

    id = db.Column(db.Integer, primary_key=True)
    channel = db.Column(db.String(10), nullable=False)
    category = db.Column(db.String(30), nullable=False, default="general")
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), index=True)
    to_address = db.Column(EncryptedString, nullable=False)
    to_hint = db.Column(db.String(60))                # masked address for the delivery log, e.g. "am***@kente.com"
    subject = db.Column(db.String(200))
    body_text = db.Column(EncryptedString, nullable=False)
    body_html = db.Column(EncryptedString)
    attachments = db.Column(EncryptedJSON)            # [{"filename", "mimetype", "content_b64"}]
    status = db.Column(db.String(10), nullable=False, default="queued", index=True)
    priority = db.Column(db.Integer, nullable=False, default=5)  # 1 = urgent (password reset, invitations)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    next_attempt_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    last_error = db.Column(db.String(500))
    provider = db.Column(db.String(20))
    provider_message_id = db.Column(db.String(120))
    dedupe_key = db.Column(db.String(120), index=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    sent_at = db.Column(db.DateTime(timezone=True))

    user = db.relationship("User")

    __table_args__ = (
        db.CheckConstraint(f"channel IN {_in(CHANNELS)}", name="channel_valid"),
        db.CheckConstraint(f"status IN {_in(MESSAGE_STATUSES)}", name="status_valid"),
    )


class ApprovalDelegation(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "approval_delegations"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    delegate_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    note = db.Column(db.String(300))
    cancelled_at = db.Column(db.DateTime(timezone=True))
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    user = db.relationship("User", foreign_keys=[user_id])
    delegate = db.relationship("User", foreign_keys=[delegate_id])

    __table_args__ = (
        db.CheckConstraint("end_date >= start_date", name="dates_valid"),
        db.CheckConstraint("user_id <> delegate_id", name="not_self"),
    )

    def covers(self, d):
        return self.cancelled_at is None and self.start_date <= d <= self.end_date


class PushSubscription(TenantScopedMixin, db.Model):
    """Stage 19: a browser/phone that accepted web push for a user (one row per device)."""

    __tablename__ = "push_subscriptions"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    endpoint_hash = db.Column(db.String(64), nullable=False, unique=True)  # sha256 of the endpoint, for upserts
    endpoint = db.Column(EncryptedString, nullable=False)
    p256dh = db.Column(EncryptedString, nullable=False)
    auth = db.Column(EncryptedString, nullable=False)
    device_label = db.Column(db.String(80))          # "Chrome on Android"
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    last_success_at = db.Column(db.DateTime(timezone=True))
    failures = db.Column(db.Integer, nullable=False, default=0)

    user = db.relationship("User")
