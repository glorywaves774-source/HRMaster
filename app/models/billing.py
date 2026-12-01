"""Billing & subscriptions (Stage 18).

* ``Subscription`` — one per organization: plan, billing interval, period, renewal settings, the saved card
  authorization (encrypted) and the customer's invoice details (name, address, TIN).
* ``Invoice`` — a tax invoice in GH₵ with VAT, NHIL and GETFund lines (VAT Act, 2025, Act 1151). Numbered
  ``HRM-YYYY-NNNNNN`` across the platform.
* ``Payment`` — one payment attempt (Paystack checkout, saved-card charge, or a manual payment recorded by
  platform staff). Its ``reference`` is what Paystack sends back in redirects and webhooks.
* ``BillingEvent`` — every webhook received, kept for idempotency and support.

Organizations and invoices are platform-level facts, so these tables carry ``organization_id`` but the
workspace UI only ever shows the signed-in organization's own rows (tenant-scoped).
"""
from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow
from app.security.crypto import EncryptedJSON, EncryptedString

INTERVALS = (("monthly", "Monthly"), ("annual", "Yearly (2 months free)"))
SUB_STATUSES = ("trialing", "active", "past_due", "cancelled")
INVOICE_STATUSES = ("open", "paid", "void")
INVOICE_KINDS = ("subscription", "upgrade", "manual")
PAYMENT_STATUSES = ("pending", "success", "failed", "abandoned")
PAYMENT_METHODS = ("checkout", "saved_card", "manual")


def _in(values):
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


class Subscription(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "subscriptions"

    id = db.Column(db.Integer, primary_key=True)
    plan = db.Column(db.String(20), nullable=False, default="starter")
    interval = db.Column(db.String(10), nullable=False, default="monthly")
    status = db.Column(db.String(12), nullable=False, default="trialing")
    current_period_start = db.Column(db.Date)
    current_period_end = db.Column(db.Date)          # last day covered
    grace_until = db.Column(db.Date)                 # unpaid: access continues until this date
    pending_plan = db.Column(db.String(20))          # downgrade that starts at the next renewal
    pending_interval = db.Column(db.String(10))
    cancel_at_period_end = db.Column(db.Boolean, nullable=False, default=False)
    auto_renew = db.Column(db.Boolean, nullable=False, default=True)
    custom_monthly_price = db.Column(db.Numeric(12, 2))  # Enterprise: agreed price, set by platform staff
    card = db.Column(EncryptedJSON)                  # {"authorization_code", "last4", "brand", "exp", "email", "bank"}
    billing_email = db.Column(db.String(255))
    billing_name = db.Column(db.String(200))
    billing_address = db.Column(db.String(500))
    customer_tin = db.Column(db.String(20))           # the customer's Ghana TIN / Ghana Card PIN, printed on invoices

    __table_args__ = (
        db.UniqueConstraint("organization_id", name="uq_subscription_org"),
        db.CheckConstraint(f"status IN {_in(SUB_STATUSES)}", name="status_valid"),
        db.CheckConstraint(f"interval IN {_in(dict(INTERVALS))}", name="interval_valid"),
    )

    @property
    def interval_label(self):
        return dict(INTERVALS)[self.interval]


class Invoice(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "invoices"

    id = db.Column(db.Integer, primary_key=True)
    number = db.Column(db.String(20), nullable=False, unique=True)
    kind = db.Column(db.String(12), nullable=False, default="subscription")
    status = db.Column(db.String(8), nullable=False, default="open", index=True)
    plan = db.Column(db.String(20), nullable=False)
    interval = db.Column(db.String(10), nullable=False)
    period_start = db.Column(db.Date, nullable=False)
    period_end = db.Column(db.Date, nullable=False)
    issue_date = db.Column(db.Date, nullable=False)
    due_date = db.Column(db.Date, nullable=False)
    currency = db.Column(db.String(3), nullable=False, default="GHS")
    lines = db.Column(db.JSON, nullable=False)        # [{"description", "quantity", "unit_price", "amount"}]
    subtotal = db.Column(db.Numeric(12, 2), nullable=False)
    vat = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    nhil = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    getfund = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    total = db.Column(db.Numeric(12, 2), nullable=False)
    paid_at = db.Column(db.DateTime(timezone=True))
    voided_at = db.Column(db.DateTime(timezone=True))
    void_reason = db.Column(db.String(300))
    # Snapshot of who was billed (the invoice must not change if the organization edits its details later)
    bill_to = db.Column(db.JSON, nullable=False)
    seller = db.Column(db.JSON, nullable=False)
    upgrade_to = db.Column(db.String(20))             # upgrade invoices: plan switched to on payment
    applies_period = db.Column(db.Boolean, nullable=False, default=True)  # paying it starts/extends the period

    payments = db.relationship("Payment", back_populates="invoice", order_by="Payment.id")

    __table_args__ = (
        db.CheckConstraint(f"status IN {_in(INVOICE_STATUSES)}", name="status_valid"),
        db.CheckConstraint(f"kind IN {_in(INVOICE_KINDS)}", name="kind_valid"),
        db.CheckConstraint("total >= 0", name="total_positive"),
    )


class Payment(TenantScopedMixin, db.Model):
    __tablename__ = "payments"

    id = db.Column(db.Integer, primary_key=True)
    invoice_id = db.Column(db.Integer, db.ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False, index=True)
    reference = db.Column(db.String(64), nullable=False, unique=True)
    provider = db.Column(db.String(20), nullable=False)
    method = db.Column(db.String(12), nullable=False, default="checkout")
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    currency = db.Column(db.String(3), nullable=False, default="GHS")
    status = db.Column(db.String(10), nullable=False, default="pending", index=True)
    channel = db.Column(db.String(20))               # card, mobile_money, bank_transfer, cheque, …
    channel_detail = db.Column(EncryptedString)       # "Visa •••• 4081" / "MTN •••• 1222"
    failure_reason = db.Column(db.String(300))
    authorization_url = db.Column(db.String(500))
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    paid_at = db.Column(db.DateTime(timezone=True))

    invoice = db.relationship("Invoice", back_populates="payments")

    __table_args__ = (
        db.CheckConstraint(f"status IN {_in(PAYMENT_STATUSES)}", name="status_valid"),
        db.CheckConstraint(f"method IN {_in(PAYMENT_METHODS)}", name="method_valid"),
    )


class BillingEvent(db.Model):
    """Webhook deliveries (platform-level, not tenant-scoped)."""

    __tablename__ = "billing_events"

    id = db.Column(db.Integer, primary_key=True)
    provider = db.Column(db.String(20), nullable=False)
    event = db.Column(db.String(60), nullable=False)
    reference = db.Column(db.String(64), index=True)
    signature_valid = db.Column(db.Boolean, nullable=False, default=False)
    outcome = db.Column(db.String(200))
    received_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
