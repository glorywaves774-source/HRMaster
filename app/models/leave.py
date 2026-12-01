"""Leave management models (Stage 7)."""
from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow

LEAVE_UNITS = [("working_days", "Working days"), ("calendar_days", "Calendar days")]
ACCRUALS = [
    ("upfront", "Full year at start (pro-rated for new joiners)"),
    ("monthly", "Accrues monthly"),
    ("per_request", "No yearly balance (limit per request)"),
]
GENDER_RULES = [("any", "Everyone"), ("female", "Female employees"), ("male", "Male employees")]
REQUEST_STATUSES = ("pending", "approved", "rejected", "cancelled")


class LeaveType(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "leave_types"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    code = db.Column(db.String(20), nullable=False)
    color = db.Column(db.String(7), nullable=False, default="#2563eb")
    unit = db.Column(db.String(20), nullable=False, default="working_days")
    paid = db.Column(db.Boolean, nullable=False, default=True)
    accrual = db.Column(db.String(20), nullable=False, default="upfront")
    annual_entitlement = db.Column(db.Numeric(6, 1))           # days per year (upfront / monthly)
    max_days_per_request = db.Column(db.Numeric(6, 1))         # cap per request (any accrual)
    max_carry_over = db.Column(db.Numeric(6, 1), nullable=False, default=0)
    eligible_after_months = db.Column(db.Integer, nullable=False, default=0)
    gender = db.Column(db.String(10), nullable=False, default="any")
    requires_attachment = db.Column(db.Boolean, nullable=False, default=False)
    requires_hr_approval = db.Column(db.Boolean, nullable=False, default=False)
    min_notice_days = db.Column(db.Integer, nullable=False, default=0)
    allow_negative = db.Column(db.Boolean, nullable=False, default=False)
    description = db.Column(db.String(500))
    legal_note = db.Column(db.String(255))
    status = db.Column(db.String(20), nullable=False, default="active")
    sort_order = db.Column(db.Integer, nullable=False, default=100)

    __table_args__ = (
        db.UniqueConstraint("organization_id", "code", name="uq_leave_types_org_code"),
        db.CheckConstraint("status IN ('active', 'archived')", name="status_valid"),
        db.CheckConstraint("unit IN ('working_days', 'calendar_days')", name="unit_valid"),
        db.CheckConstraint("accrual IN ('upfront', 'monthly', 'per_request')", name="accrual_valid"),
        db.CheckConstraint("gender IN ('any', 'female', 'male')", name="gender_valid"),
    )

    @property
    def tracks_balance(self):
        return self.accrual in ("upfront", "monthly") and self.annual_entitlement is not None

    @property
    def unit_label(self):
        return "working days" if self.unit == "working_days" else "calendar days"


class LeaveAdjustment(TenantScopedMixin, db.Model):
    """Manual change to a balance (opening balance, carry-over, correction, encashment)."""

    __tablename__ = "leave_adjustments"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    leave_type_id = db.Column(db.Integer, db.ForeignKey("leave_types.id", ondelete="RESTRICT"), nullable=False)
    year = db.Column(db.Integer, nullable=False)
    days = db.Column(db.Numeric(6, 1), nullable=False)  # positive adds, negative deducts
    kind = db.Column(db.String(20), nullable=False, default="adjustment")  # adjustment | carry_over | opening
    reason = db.Column(db.String(255), nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    employee = db.relationship("Employee")
    leave_type = db.relationship("LeaveType")
    created_by = db.relationship("User")

    __table_args__ = (
        db.Index("ix_leave_adj_lookup", "organization_id", "employee_id", "leave_type_id", "year"),
        db.CheckConstraint("kind IN ('adjustment', 'carry_over', 'opening')", name="kind_valid"),
    )


class LeaveRequest(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "leave_requests"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    leave_type_id = db.Column(db.Integer, db.ForeignKey("leave_types.id", ondelete="RESTRICT"), nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    days = db.Column(db.Numeric(6, 1), nullable=False)
    reason = db.Column(db.String(500))
    relief_employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="SET NULL"))
    contact_during_leave = db.Column(db.String(120))
    attachment_file_id = db.Column(db.Integer, db.ForeignKey("stored_files.id", ondelete="SET NULL"))
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    current_step = db.Column(db.Integer, nullable=False, default=1)
    total_steps = db.Column(db.Integer, nullable=False, default=1)
    submitted_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    decided_at = db.Column(db.DateTime(timezone=True))
    cancelled_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    cancel_reason = db.Column(db.String(255))

    employee = db.relationship("Employee", foreign_keys=[employee_id])
    relief_employee = db.relationship("Employee", foreign_keys=[relief_employee_id])
    leave_type = db.relationship("LeaveType")
    attachment = db.relationship("StoredFile")
    submitted_by = db.relationship("User", foreign_keys=[submitted_by_id])
    approvals = db.relationship("LeaveApproval", order_by="LeaveApproval.step", cascade="all, delete-orphan",
                                back_populates="request")

    __table_args__ = (
        db.Index("ix_leave_req_org_dates", "organization_id", "start_date", "end_date"),
        db.CheckConstraint("end_date >= start_date", name="dates_valid"),
        db.CheckConstraint(f"status IN {REQUEST_STATUSES}", name="status_valid"),
        db.CheckConstraint("days > 0", name="days_positive"),
    )

    def covers(self, d):
        return self.start_date <= d <= self.end_date


class LeaveApproval(TenantScopedMixin, db.Model):
    """One step of the approval chain (line manager, then HR when required)."""

    __tablename__ = "leave_approvals"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("leave_requests.id", ondelete="CASCADE"), nullable=False, index=True)
    step = db.Column(db.Integer, nullable=False)
    role = db.Column(db.String(20), nullable=False)  # manager | hr
    approver_employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="SET NULL"))
    decision = db.Column(db.String(20))  # approved | rejected | None (pending)
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    decided_at = db.Column(db.DateTime(timezone=True))
    note = db.Column(db.String(500))

    request = db.relationship("LeaveRequest", back_populates="approvals")
    approver_employee = db.relationship("Employee")
    decided_by = db.relationship("User")

    __table_args__ = (db.UniqueConstraint("request_id", "step", name="uq_leave_approvals_request_step"),)
