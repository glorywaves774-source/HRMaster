from datetime import timedelta, timezone

from app.extensions import db
from app.models.base import TimestampMixin, utcnow

ORG_TYPES = [
    ("company", "Private company", "building-2"),
    ("ngo", "NGO / Non-profit", "heart-handshake"),
    ("school", "School / Education", "school"),
    ("hospital", "Hospital / Health", "hospital"),
    ("government", "Government institution", "landmark"),
    ("other", "Other organization", "layers"),
]
ORG_TYPE_LABELS = {k: v for k, v, _ in ORG_TYPES}

SIZE_BANDS = [
    ("1-25", "1 – 25 employees"),
    ("26-100", "26 – 100 employees"),
    ("101-300", "101 – 300 employees"),
    ("301-1000", "301 – 1,000 employees"),
    ("1000+", "More than 1,000"),
]

PLANS = {
    "starter": {"name": "Starter", "price_ghs": 150, "max_employees": 25},
    "professional": {"name": "Professional", "price_ghs": 350, "max_employees": 100},
    "business": {"name": "Business", "price_ghs": 750, "max_employees": 300},
    "enterprise": {"name": "Enterprise", "price_ghs": None, "max_employees": None},
}

STATUS_TRIALING = "trialing"
STATUS_ACTIVE = "active"
STATUS_SUSPENDED = "suspended"
STATUS_CANCELLED = "cancelled"
ORG_STATUSES = (STATUS_TRIALING, STATUS_ACTIVE, STATUS_SUSPENDED, STATUS_CANCELLED)


class Organization(TimestampMixin, db.Model):
    """A tenant workspace. Not itself tenant-scoped: it *is* the tenant."""

    __tablename__ = "organizations"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    slug = db.Column(db.String(80), nullable=False, unique=True, index=True)
    org_type = db.Column(db.String(30), nullable=False, default="company")
    industry = db.Column(db.String(120))
    size_band = db.Column(db.String(20))

    country_code = db.Column(db.String(2), nullable=False, default="GH")
    currency = db.Column(db.String(3), nullable=False, default="GHS")
    timezone = db.Column(db.String(64), nullable=False, default="Africa/Accra")

    email = db.Column(db.String(255))
    phone = db.Column(db.String(40))
    address = db.Column(db.String(500))
    website = db.Column(db.String(255))

    employee_number_prefix = db.Column(db.String(8))
    employee_number_seq = db.Column(db.Integer, nullable=False, default=0, server_default="0")

    logo_file_id = db.Column(db.Integer, db.ForeignKey("stored_files.id", use_alter=True, ondelete="SET NULL"))
    brand_color = db.Column(db.String(7))

    status = db.Column(db.String(20), nullable=False, default=STATUS_TRIALING, index=True)
    plan = db.Column(db.String(20), nullable=False, default="starter")
    trial_ends_at = db.Column(db.DateTime(timezone=True))
    suspended_at = db.Column(db.DateTime(timezone=True))
    suspended_reason = db.Column(db.String(500))
    suspension_kind = db.Column(db.String(10))  # Stage 18: "platform" (staff) or "billing" (unpaid)

    __table_args__ = (
        db.CheckConstraint(f"status IN {ORG_STATUSES}", name="status_valid"),
    )

    @property
    def type_label(self):
        return ORG_TYPE_LABELS.get(self.org_type, self.org_type)

    @property
    def plan_info(self):
        return PLANS.get(self.plan, PLANS["starter"])

    @property
    def billing_locked(self):
        """Suspended only for non-payment: administrators can still reach billing to pay."""
        return self.status == STATUS_SUSPENDED and self.suspension_kind == "billing"

    @property
    def is_suspended(self):
        return self.status in (STATUS_SUSPENDED, STATUS_CANCELLED)

    def _trial_end(self):
        end = self.trial_ends_at
        if end is not None and end.tzinfo is None:  # SQLite returns naive datetimes
            end = end.replace(tzinfo=timezone.utc)
        return end

    @property
    def trial_period_open(self):
        end = self._trial_end()
        return end is not None and end > utcnow()

    @property
    def trial_days_left(self):
        if self.status != STATUS_TRIALING or not self.trial_ends_at:
            return None
        return max(0, (self._trial_end() - utcnow()).days)

    @property
    def number_prefix(self):
        if self.employee_number_prefix:
            return self.employee_number_prefix
        words = [w for w in "".join(c if c.isalnum() else " " for c in self.name).split() if w]
        return ("".join(w[0] for w in words[:4]) or "EMP").upper()

    def start_trial(self, days: int):
        self.status = STATUS_TRIALING
        self.trial_ends_at = utcnow() + timedelta(days=days)

    def __repr__(self):
        return f"<Organization {self.slug}>"
