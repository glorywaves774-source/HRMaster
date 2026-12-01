"""Reports & analytics (Stage 16).

* ``ReportSchedule`` — a standard report with saved filters that runs on a schedule (weekly, monthly or
  quarterly) for a list of recipients.
* ``ReportRecipient`` — who receives a schedule. Each recipient's copy is computed with **their own**
  permissions and department scope at run time, so a schedule can never show anyone more than they could
  see by opening the report themselves.
* ``ReportRun`` — one delivered copy (a frozen, encrypted snapshot of the figures) for one recipient.
"""
from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow
from app.security.crypto import EncryptedJSON

FREQUENCIES = [("weekly", "Weekly (Mondays)"), ("monthly", "Monthly (1st of the month)"),
               ("quarterly", "Quarterly (1 Jan, Apr, Jul, Oct)")]
RANGES = [("last_week", "Last week (Mon–Sun)"), ("last_month", "Last month"), ("last_quarter", "Last quarter"),
          ("ytd", "Year to date"), ("last_12_months", "Last 12 months"), ("last_year", "Last calendar year")]
RUN_STATUSES = ("ok", "skipped")


def _in(values):
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


class ReportSchedule(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "report_schedules"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    report_key = db.Column(db.String(40), nullable=False)
    range_key = db.Column(db.String(20), nullable=False, default="last_month")
    department_id = db.Column(db.Integer, db.ForeignKey("departments.id", ondelete="SET NULL"))
    employment_type = db.Column(db.String(30))
    frequency = db.Column(db.String(20), nullable=False, default="monthly")
    next_run_on = db.Column(db.Date, nullable=False)
    last_run_at = db.Column(db.DateTime(timezone=True))
    active = db.Column(db.Boolean, nullable=False, default=True)
    email_copy = db.Column(db.Boolean, nullable=False, default=True)     # Stage 17: e-mail each recipient
    attach_excel = db.Column(db.Boolean, nullable=False, default=False)  # ...with the figures attached
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    department = db.relationship("Department")
    created_by = db.relationship("User", foreign_keys=[created_by_id])
    recipients = db.relationship("ReportRecipient", cascade="all, delete-orphan", back_populates="schedule")

    __table_args__ = (
        db.CheckConstraint(f"frequency IN {_in(dict(FREQUENCIES))}", name="frequency_valid"),
        db.CheckConstraint(f"range_key IN {_in(dict(RANGES))}", name="range_valid"),
    )

    @property
    def frequency_label(self):
        return dict(FREQUENCIES)[self.frequency]

    @property
    def range_label(self):
        return dict(RANGES)[self.range_key]


class ReportRecipient(TenantScopedMixin, db.Model):
    __tablename__ = "report_recipients"

    id = db.Column(db.Integer, primary_key=True)
    schedule_id = db.Column(db.Integer, db.ForeignKey("report_schedules.id", ondelete="CASCADE"), nullable=False,
                            index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)

    schedule = db.relationship("ReportSchedule", back_populates="recipients")
    user = db.relationship("User")

    __table_args__ = (db.UniqueConstraint("schedule_id", "user_id", name="uq_report_recipient"),)


class ReportRun(TenantScopedMixin, db.Model):
    __tablename__ = "report_runs"

    id = db.Column(db.Integer, primary_key=True)
    schedule_id = db.Column(db.Integer, db.ForeignKey("report_schedules.id", ondelete="SET NULL"), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    report_key = db.Column(db.String(40), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    period_from = db.Column(db.Date, nullable=False)
    period_to = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(10), nullable=False, default="ok")
    note = db.Column(db.String(300))
    result = db.Column(EncryptedJSON)  # frozen figures as the recipient was allowed to see them
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    read_at = db.Column(db.DateTime(timezone=True))

    schedule = db.relationship("ReportSchedule")
    user = db.relationship("User")

    __table_args__ = (db.CheckConstraint(f"status IN {_in(RUN_STATUSES)}", name="status_valid"),)
