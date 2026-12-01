"""Payroll models (Stage 8).

Amounts that reveal what a person earns (pay items, one-off inputs, payslip figures, run
totals) are encrypted at rest like the basic salary, so a database dump does not expose pay.
"""
from decimal import Decimal

from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow
from app.security.crypto import EncryptedJSON, EncryptedString

COMPONENT_KINDS = [
    ("earning", "Earning / allowance"),
    ("deduction", "Deduction (after tax)"),
    ("pension_employee", "Tier 3 / provident fund — employee"),
    ("pension_employer", "Tier 3 / provident fund — employer"),
]
SPECIALS = [("", "None"), ("overtime", "Overtime (special tax rules)"), ("bonus", "Bonus (special tax rules)")]
CALC_METHODS = [("fixed", "Fixed amount"), ("percent_basic", "% of basic salary")]
RUN_STATUSES = ("draft", "submitted", "approved", "reversed")
PAYMENT_METHODS = [("bank", "Bank transfer"), ("mobile_money", "Mobile money"), ("cash", "Cash / cheque")]
MOMO_NETWORKS = [("mtn", "MTN MoMo"), ("telecel", "Telecel Cash"), ("at", "AT Money")]
PRORATION = [("working_days", "Working days (employee's schedule)"), ("calendar_days", "Calendar days")]


def _in(values):
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


class PayrollSettings(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "payroll_settings"

    id = db.Column(db.Integer, primary_key=True)
    pay_day = db.Column(db.Integer, nullable=False, default=28)
    proration_basis = db.Column(db.String(20), nullable=False, default="working_days")
    overtime_multiplier = db.Column(db.Numeric(4, 2), nullable=False, default=Decimal("1.5"))
    hours_per_month = db.Column(db.Numeric(6, 2), nullable=False, default=Decimal("173.33"))
    deduct_absence = db.Column(db.Boolean, nullable=False, default=False)
    payslip_note = db.Column(db.String(300))
    email_payslips = db.Column(db.Boolean, nullable=False, default=False)          # Stage 19: PDF by e-mail
    payslip_password = db.Column(db.String(20), nullable=False, default="dob")     # none | dob | staff_number

    __table_args__ = (
        db.UniqueConstraint("organization_id", name="uq_payroll_settings_org"),
        db.CheckConstraint("pay_day BETWEEN 1 AND 31", name="pay_day_valid"),
        db.CheckConstraint(f"proration_basis IN {_in(dict(PRORATION))}", name="proration_valid"),
        db.CheckConstraint("overtime_multiplier > 0 AND hours_per_month > 0", name="overtime_valid"),
    )


class PayComponent(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "pay_components"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(20), nullable=False)
    name = db.Column(db.String(80), nullable=False)
    kind = db.Column(db.String(20), nullable=False, default="earning")
    special = db.Column(db.String(20))
    taxable = db.Column(db.Boolean, nullable=False, default=True)
    calc = db.Column(db.String(20), nullable=False, default="fixed")
    default_value = db.Column(db.Numeric(14, 2))
    description = db.Column(db.String(300))
    status = db.Column(db.String(20), nullable=False, default="active")
    sort_order = db.Column(db.Integer, nullable=False, default=100)

    __table_args__ = (
        db.UniqueConstraint("organization_id", "code", name="uq_pay_components_org_code"),
        db.CheckConstraint(f"kind IN {_in(dict(COMPONENT_KINDS))}", name="kind_valid"),
        db.CheckConstraint("special IS NULL OR special IN ('overtime', 'bonus')", name="special_valid"),
        db.CheckConstraint(f"calc IN {_in(dict(CALC_METHODS))}", name="calc_valid"),
        db.CheckConstraint("status IN ('active', 'archived')", name="status_valid"),
    )

    @property
    def kind_label(self):
        return dict(COMPONENT_KINDS).get(self.kind, self.kind)

    @property
    def is_earning(self):
        return self.kind == "earning"


class EmployeePayItem(TenantScopedMixin, TimestampMixin, db.Model):
    """A recurring allowance or deduction for one employee, effective-dated."""
    __tablename__ = "employee_pay_items"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    component_id = db.Column(db.Integer, db.ForeignKey("pay_components.id", ondelete="RESTRICT"), nullable=False)
    value = db.Column(EncryptedString, nullable=False)  # amount, or percent of basic for percent_basic
    effective_from = db.Column(db.Date, nullable=False)
    effective_to = db.Column(db.Date)
    note = db.Column(db.String(255))
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    employee = db.relationship("Employee")
    component = db.relationship("PayComponent")

    __table_args__ = (
        db.CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="dates_valid"),
    )

    @property
    def value_d(self):
        return Decimal(self.value)


class PayrollRun(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "payroll_runs"

    id = db.Column(db.Integer, primary_key=True)
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)
    period_start = db.Column(db.Date, nullable=False)
    period_end = db.Column(db.Date, nullable=False)
    pay_date = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="draft")
    active_key = db.Column(db.String(7))  # "YYYY-MM" while not reversed: one live run per month
    rule_set_code = db.Column(db.String(20))
    needs_recalc = db.Column(db.Boolean, nullable=False, default=True)
    employee_count = db.Column(db.Integer, nullable=False, default=0)
    totals = db.Column(EncryptedJSON)
    notes = db.Column(db.String(500))
    return_note = db.Column(db.String(500))
    reverse_reason = db.Column(db.String(500))

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    calculated_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    calculated_at = db.Column(db.DateTime(timezone=True))
    submitted_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    submitted_at = db.Column(db.DateTime(timezone=True))
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    approved_at = db.Column(db.DateTime(timezone=True))
    reversed_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    reversed_at = db.Column(db.DateTime(timezone=True))

    calculated_by = db.relationship("User", foreign_keys=[calculated_by_id])
    submitted_by = db.relationship("User", foreign_keys=[submitted_by_id])
    approved_by = db.relationship("User", foreign_keys=[approved_by_id])
    reversed_by = db.relationship("User", foreign_keys=[reversed_by_id])
    lines = db.relationship("PayrollLine", back_populates="run", cascade="all, delete-orphan",
                            order_by="PayrollLine.employee_name")
    inputs = db.relationship("PayrollInput", back_populates="run", cascade="all, delete-orphan",
                             order_by="PayrollInput.id")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "active_key", name="uq_payroll_runs_org_active"),
        db.CheckConstraint(f"status IN {_in(RUN_STATUSES)}", name="status_valid"),
        db.CheckConstraint("month BETWEEN 1 AND 12", name="month_valid"),
        db.CheckConstraint("period_end >= period_start", name="period_valid"),
        db.Index("ix_payroll_runs_org_period", "organization_id", "year", "month"),
    )

    @property
    def label(self):
        return self.period_start.strftime("%B %Y")

    @property
    def is_locked(self):
        return self.status in ("submitted", "approved", "reversed")

    @property
    def is_calculated(self):
        return self.calculated_at is not None

    def total(self, key):
        return Decimal((self.totals or {}).get(key, "0"))


class PayrollInput(TenantScopedMixin, TimestampMixin, db.Model):
    """A one-off amount for one employee in one run (overtime, bonus, arrears, deductions)."""
    __tablename__ = "payroll_inputs"

    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(db.Integer, db.ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    component_id = db.Column(db.Integer, db.ForeignKey("pay_components.id", ondelete="RESTRICT"), nullable=False)
    amount = db.Column(EncryptedString, nullable=False)
    hours = db.Column(db.Numeric(7, 2))
    source = db.Column(db.String(20), nullable=False, default="manual")
    note = db.Column(db.String(255))
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    run = db.relationship("PayrollRun", back_populates="inputs")
    employee = db.relationship("Employee")
    component = db.relationship("PayComponent")

    __table_args__ = (
        db.CheckConstraint("source IN ('manual', 'attendance', 'import')", name="source_valid"),
    )

    @property
    def amount_d(self):
        return Decimal(self.amount)


class PayrollLine(TenantScopedMixin, db.Model):
    """One employee's payslip in a run. Identity and bank details are snapshotted."""
    __tablename__ = "payroll_lines"

    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(db.Integer, db.ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="RESTRICT"), nullable=False, index=True)
    employee_number = db.Column(db.String(30), nullable=False)
    employee_name = db.Column(db.String(250), nullable=False)
    department_name = db.Column(db.String(160))
    position_title = db.Column(db.String(120))
    employment_type = db.Column(db.String(30))
    hire_date = db.Column(db.Date)
    payment_method = db.Column(db.String(20))
    bank_name = db.Column(db.String(120))
    bank_branch = db.Column(db.String(120))
    account_number = db.Column(EncryptedString)  # bank account or mobile money number
    ssnit_number = db.Column(EncryptedString)
    tin = db.Column(EncryptedString)
    ghana_card_number = db.Column(EncryptedString)
    figures = db.Column(EncryptedJSON, nullable=False)
    status = db.Column(db.String(10), nullable=False, default="ok")  # ok | warning | error
    warnings = db.Column(db.JSON)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    run = db.relationship("PayrollRun", back_populates="lines")
    employee = db.relationship("Employee")

    __table_args__ = (
        db.UniqueConstraint("run_id", "employee_id", name="uq_payroll_lines_run_employee"),
        db.CheckConstraint("status IN ('ok', 'warning', 'error')", name="status_valid"),
    )

    def d(self, key):
        return Decimal(self.figures.get(key) or "0")

    @property
    def net_pay(self):
        return self.d("net_pay")

    @property
    def total_tax(self):
        return self.d("paye") + self.d("overtime_tax") + self.d("bonus_tax")
