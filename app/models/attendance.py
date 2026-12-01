"""Attendance & time management models (Stage 6).

All instants are stored as timezone-aware UTC. ``work_date`` is the local calendar
date in the organization's time zone. Schedule times are local wall-clock times.
"""
from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow

WEEKDAYS = [(0, "Mon"), (1, "Tue"), (2, "Wed"), (3, "Thu"), (4, "Fri"), (5, "Sat"), (6, "Sun")]

RECORD_SOURCES = ("web", "manual", "correction", "device", "import", "offline", "api")
PUNCH_DIRECTIONS = ("in", "out", "break_out", "break_in", "unknown")
DEVICE_VENDORS = [
    ("zkteco_adms", "ZKTeco / compatible (ADMS push protocol)"),
    ("api", "Generic REST API (any device or middleware)"),
    ("csv", "File import only (CSV export from device software)"),
]


class WorkSchedule(TenantScopedMixin, TimestampMixin, db.Model):
    """A shift pattern: working hours, working days, break and tolerance rules."""

    __tablename__ = "work_schedules"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    start_time = db.Column(db.Time, nullable=False)
    end_time = db.Column(db.Time, nullable=False)  # end <= start means the shift ends the next day
    break_minutes = db.Column(db.Integer, nullable=False, default=60)  # unpaid break
    working_days = db.Column(db.String(20), nullable=False, default="0,1,2,3,4")  # Mon=0 … Sun=6
    late_grace_minutes = db.Column(db.Integer, nullable=False, default=10)
    early_grace_minutes = db.Column(db.Integer, nullable=False, default=10)
    overtime_threshold_minutes = db.Column(db.Integer, nullable=False, default=30)
    is_default = db.Column(db.Boolean, nullable=False, default=False)
    status = db.Column(db.String(20), nullable=False, default="active")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "name", name="uq_work_schedules_org_name"),
        db.CheckConstraint("status IN ('active', 'archived')", name="status_valid"),
        db.CheckConstraint("break_minutes >= 0 AND late_grace_minutes >= 0 AND early_grace_minutes >= 0 "
                           "AND overtime_threshold_minutes >= 0", name="minutes_valid"),
    )

    @property
    def days(self):
        return {int(d) for d in self.working_days.split(",") if d.strip().isdigit()}

    @property
    def overnight(self):
        return self.end_time <= self.start_time

    @property
    def span_minutes(self):
        s = self.start_time.hour * 60 + self.start_time.minute
        e = self.end_time.hour * 60 + self.end_time.minute
        return (e - s) % (24 * 60) or 24 * 60

    @property
    def scheduled_minutes(self):
        return max(0, self.span_minutes - self.break_minutes)

    @property
    def days_label(self):
        names = dict(WEEKDAYS)
        d = sorted(self.days)
        if d == [0, 1, 2, 3, 4]:
            return "Mon–Fri"
        if d == [0, 1, 2, 3, 4, 5]:
            return "Mon–Sat"
        if d == list(range(7)):
            return "Every day"
        return ", ".join(names[i] for i in d)

    @property
    def hours_label(self):
        return f"{self.start_time:%H:%M}–{self.end_time:%H:%M}" + (" (+1 day)" if self.overnight else "")


class ScheduleAssignment(TenantScopedMixin, db.Model):
    """Effective-dated assignment of a schedule to an employee (shift scheduling)."""

    __tablename__ = "schedule_assignments"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    schedule_id = db.Column(db.Integer, db.ForeignKey("work_schedules.id", ondelete="RESTRICT"), nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    employee = db.relationship("Employee")
    schedule = db.relationship("WorkSchedule")

    __table_args__ = (db.CheckConstraint("end_date IS NULL OR end_date >= start_date", name="dates_valid"),)


class Holiday(TenantScopedMixin, db.Model):
    """A non-working day for the organization (statutory or organization-specific)."""

    __tablename__ = "holidays"

    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False)  # the day observed (non-working)
    name = db.Column(db.String(120), nullable=False)
    kind = db.Column(db.String(20), nullable=False, default="organization")  # statutory | organization
    statutory_date = db.Column(db.Date)  # actual date when observance was moved
    notes = db.Column(db.String(255))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        db.UniqueConstraint("organization_id", "date", "name", name="uq_holidays_org_date_name"),
        db.Index("ix_holidays_org_date", "organization_id", "date"),
        db.CheckConstraint("kind IN ('statutory', 'organization')", name="kind_valid"),
    )


class AttendanceRecord(TenantScopedMixin, TimestampMixin, db.Model):
    """One employee's attendance for one local work date, with computed results."""

    __tablename__ = "attendance_records"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False)
    work_date = db.Column(db.Date, nullable=False)
    clock_in_at = db.Column(db.DateTime(timezone=True))
    clock_out_at = db.Column(db.DateTime(timezone=True))
    source = db.Column(db.String(20), nullable=False, default="web")
    clock_in_ip = db.Column(db.String(45))
    clock_out_ip = db.Column(db.String(45))
    notes = db.Column(db.String(500))

    # Computed by app.services.attendance.recalculate()
    schedule_id = db.Column(db.Integer, db.ForeignKey("work_schedules.id", ondelete="SET NULL"))
    status = db.Column(db.String(20), nullable=False, default="present")
    is_workday = db.Column(db.Boolean, nullable=False, default=True)
    late_minutes = db.Column(db.Integer, nullable=False, default=0)
    early_minutes = db.Column(db.Integer, nullable=False, default=0)
    break_minutes = db.Column(db.Integer, nullable=False, default=0)
    worked_minutes = db.Column(db.Integer, nullable=False, default=0)
    overtime_minutes = db.Column(db.Integer, nullable=False, default=0)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    employee = db.relationship("Employee")
    schedule = db.relationship("WorkSchedule")
    breaks = db.relationship("AttendanceBreak", order_by="AttendanceBreak.start_at", cascade="all, delete-orphan",
                             back_populates="record")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "employee_id", "work_date", name="uq_attendance_org_emp_date"),
        db.Index("ix_attendance_org_date", "organization_id", "work_date"),
        db.CheckConstraint("clock_out_at IS NULL OR clock_in_at IS NULL OR clock_out_at >= clock_in_at",
                           name="times_valid"),
    )

    @property
    def open_break(self):
        return next((b for b in self.breaks if b.end_at is None), None)


class AttendanceBreak(TenantScopedMixin, db.Model):
    __tablename__ = "attendance_breaks"

    id = db.Column(db.Integer, primary_key=True)
    record_id = db.Column(db.Integer, db.ForeignKey("attendance_records.id", ondelete="CASCADE"), nullable=False,
                          index=True)
    start_at = db.Column(db.DateTime(timezone=True), nullable=False)
    end_at = db.Column(db.DateTime(timezone=True))

    record = db.relationship("AttendanceRecord", back_populates="breaks")


class AttendanceCorrection(TenantScopedMixin, TimestampMixin, db.Model):
    """Employee request to fix a missed or wrong clock-in/out; approved by supervisor/HR."""

    __tablename__ = "attendance_corrections"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    work_date = db.Column(db.Date, nullable=False)
    clock_in_at = db.Column(db.DateTime(timezone=True))
    clock_out_at = db.Column(db.DateTime(timezone=True))
    reason = db.Column(db.String(500), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pending")
    requested_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    reviewed_at = db.Column(db.DateTime(timezone=True))
    review_note = db.Column(db.String(500))

    employee = db.relationship("Employee")
    requested_by = db.relationship("User", foreign_keys=[requested_by_id])
    reviewed_by = db.relationship("User", foreign_keys=[reviewed_by_id])

    __table_args__ = (
        db.CheckConstraint("status IN ('pending', 'approved', 'rejected', 'cancelled')", name="status_valid"),
        db.CheckConstraint("clock_in_at IS NOT NULL OR clock_out_at IS NOT NULL", name="has_time"),
    )


class BiometricDevice(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "biometric_devices"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    vendor = db.Column(db.String(20), nullable=False)
    serial_number = db.Column(db.String(64), unique=True)  # globally unique: devices identify by SN
    location = db.Column(db.String(120))
    token_hash = db.Column(db.String(64), unique=True)  # for the REST API (sha256 of the token)
    allowed_ips = db.Column(db.String(255))  # optional comma-separated allow-list for push requests
    status = db.Column(db.String(20), nullable=False, default="active")
    last_seen_at = db.Column(db.DateTime(timezone=True))
    last_seen_ip = db.Column(db.String(45))

    __table_args__ = (db.CheckConstraint("status IN ('active', 'disabled')", name="status_valid"),)

    def ip_allowed(self, ip):
        if not self.allowed_ips:
            return True
        return ip in {x.strip() for x in self.allowed_ips.split(",") if x.strip()}


class AttendancePunch(TenantScopedMixin, db.Model):
    """Raw time-clock event from a device, API or file import (kept for traceability)."""

    __tablename__ = "attendance_punches"

    id = db.Column(db.Integer, primary_key=True)
    device_id = db.Column(db.Integer, db.ForeignKey("biometric_devices.id", ondelete="SET NULL"), index=True)
    biometric_id = db.Column(db.String(40), nullable=False)
    punched_at = db.Column(db.DateTime(timezone=True), nullable=False)
    direction = db.Column(db.String(12), nullable=False, default="unknown")
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="SET NULL"), index=True)
    source = db.Column(db.String(20), nullable=False, default="device")  # device | api | import
    batch = db.Column(db.String(40))
    raw = db.Column(db.String(255))
    processed_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    device = db.relationship("BiometricDevice")
    employee = db.relationship("Employee")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "biometric_id", "punched_at", name="uq_punches_org_bio_time"),
    )


OFFLINE_ACTIONS = ("in", "out", "break_start", "break_end")
OFFLINE_STATUSES = ("applied", "rejected")


class OfflinePunch(TenantScopedMixin, db.Model):
    """Stage 19: a clock action recorded on a phone without a connection and synced later.

    The client-generated ``uuid`` makes syncing idempotent (a retry never double-clocks), and the row keeps
    both the time on the phone and the time it reached the server, for supervisors to review."""

    __tablename__ = "offline_punches"

    id = db.Column(db.Integer, primary_key=True)
    uuid = db.Column(db.String(36), nullable=False, unique=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    action = db.Column(db.String(12), nullable=False)
    punched_at = db.Column(db.DateTime(timezone=True), nullable=False)   # time on the device
    received_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    status = db.Column(db.String(10), nullable=False)
    message = db.Column(db.String(300))
    record_id = db.Column(db.Integer, db.ForeignKey("attendance_records.id", ondelete="SET NULL"))

    employee = db.relationship("Employee")

    __table_args__ = (
        db.CheckConstraint("action IN ('in', 'out', 'break_start', 'break_end')", name="action_valid"),
        db.CheckConstraint("status IN ('applied', 'rejected')", name="status_valid"),
    )
