"""Training & development (Stage 12): providers, programmes, sessions, nominations, certificates, skills."""
from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin

PROVIDER_KINDS = [("internal", "Internal"), ("training_firm", "Training firm"), ("institution", "University / institute"),
                  ("professional_body", "Professional body"), ("online", "Online platform")]
CATEGORIES = [("technical", "Technical / job skills"), ("compliance", "Compliance and policy"),
              ("health_safety", "Health and safety"), ("leadership", "Leadership and management"),
              ("soft_skills", "Personal effectiveness"), ("induction", "Induction"), ("digital", "Digital skills"),
              ("other", "Other")]
DELIVERY = [("classroom", "Classroom"), ("online", "Online"), ("blended", "Blended"), ("on_the_job", "On the job")]
SESSION_STATUSES = [("planned", "Planned"), ("completed", "Completed"), ("cancelled", "Cancelled")]
NOMINATION_STATUSES = [("pending", "Awaiting approval"), ("approved", "Confirmed"), ("waitlisted", "Waitlisted"),
                       ("rejected", "Not approved"), ("withdrawn", "Withdrawn"), ("completed", "Completed"),
                       ("did_not_attend", "Did not attend")]
NOMINATION_SOURCES = [("self", "Self-nominated"), ("manager", "Nominated by manager"), ("hr", "Nominated by HR"),
                      ("development_plan", "From development plan")]
RESULTS = [("passed", "Passed"), ("failed", "Not passed"), ("attended", "Attended (no assessment)")]
SKILL_LEVELS = [(1, "Basic"), (2, "Intermediate"), (3, "Advanced"), (4, "Expert")]
SKILL_SOURCES = [("training", "Training"), ("manager", "Assessed by manager / HR"), ("self", "Self-declared")]


def _in(values):
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


class TrainingProvider(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "training_providers"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    kind = db.Column(db.String(20), nullable=False, default="training_firm")
    contact_name = db.Column(db.String(120))
    email = db.Column(db.String(255))
    phone = db.Column(db.String(40))
    website = db.Column(db.String(255))
    accreditation = db.Column(db.String(200))
    notes = db.Column(db.String(500))
    status = db.Column(db.String(20), nullable=False, default="active")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "name", name="uq_training_providers_org_name"),
        db.CheckConstraint(f"kind IN {_in(dict(PROVIDER_KINDS))}", name="kind_valid"),
        db.CheckConstraint("status IN ('active', 'archived')", name="status_valid"),
    )

    @property
    def kind_label(self):
        return dict(PROVIDER_KINDS)[self.kind]


class TrainingProgramme(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "training_programmes"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(20), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    category = db.Column(db.String(20), nullable=False, default="technical")
    provider_id = db.Column(db.Integer, db.ForeignKey("training_providers.id", ondelete="SET NULL"))
    delivery = db.Column(db.String(20), nullable=False, default="classroom")
    description = db.Column(db.Text)
    duration_hours = db.Column(db.Numeric(6, 1))
    cost_per_participant = db.Column(db.Numeric(12, 2))
    issues_certificate = db.Column(db.Boolean, nullable=False, default=False)
    certificate_valid_months = db.Column(db.Integer)  # NULL = does not expire
    skills = db.Column(db.JSON, nullable=False, default=list)  # skill names developed
    mandatory = db.Column(db.Boolean, nullable=False, default=False)
    status = db.Column(db.String(20), nullable=False, default="active")

    provider = db.relationship("TrainingProvider")
    sessions = db.relationship("TrainingSession", back_populates="programme", lazy="dynamic")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "code", name="uq_training_programmes_org_code"),
        db.CheckConstraint(f"category IN {_in(dict(CATEGORIES))}", name="category_valid"),
        db.CheckConstraint(f"delivery IN {_in(dict(DELIVERY))}", name="delivery_valid"),
        db.CheckConstraint("status IN ('active', 'archived')", name="status_valid"),
        db.CheckConstraint("certificate_valid_months IS NULL OR certificate_valid_months BETWEEN 1 AND 120",
                           name="validity_valid"),
    )

    @property
    def category_label(self):
        return dict(CATEGORIES)[self.category]

    @property
    def delivery_label(self):
        return dict(DELIVERY)[self.delivery]


class TrainingSession(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "training_sessions"

    id = db.Column(db.Integer, primary_key=True)
    programme_id = db.Column(db.Integer, db.ForeignKey("training_programmes.id", ondelete="CASCADE"), nullable=False,
                             index=True)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    venue = db.Column(db.String(300))
    trainer = db.Column(db.String(160))
    capacity = db.Column(db.Integer)  # NULL = unlimited
    fixed_cost = db.Column(db.Numeric(12, 2))  # venue, facilitator fee… shared by the session
    open_for_requests = db.Column(db.Boolean, nullable=False, default=True)
    status = db.Column(db.String(20), nullable=False, default="planned")
    notes = db.Column(db.String(500))
    completed_at = db.Column(db.DateTime(timezone=True))

    programme = db.relationship("TrainingProgramme", back_populates="sessions")
    nominations = db.relationship("Nomination", back_populates="session", lazy="dynamic")

    __table_args__ = (
        db.CheckConstraint("end_date >= start_date", name="dates_valid"),
        db.CheckConstraint("capacity IS NULL OR capacity >= 1", name="capacity_valid"),
        db.CheckConstraint(f"status IN {_in(dict(SESSION_STATUSES))}", name="status_valid"),
        db.Index("ix_training_sessions_org_start", "organization_id", "start_date"),
    )

    @property
    def status_label(self):
        return dict(SESSION_STATUSES)[self.status]

    @property
    def label(self):
        return f"{self.programme.title} · {self.start_date:%d %b %Y}"


class Nomination(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "training_nominations"

    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey("training_sessions.id", ondelete="CASCADE"), nullable=False,
                           index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    source = db.Column(db.String(20), nullable=False, default="self")
    development_action_id = db.Column(db.Integer, db.ForeignKey("development_actions.id", ondelete="SET NULL"))
    reason = db.Column(db.String(500))
    status = db.Column(db.String(20), nullable=False, default="pending")
    approver_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="SET NULL"))  # line manager
    requested_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    decided_at = db.Column(db.DateTime(timezone=True))
    decision_note = db.Column(db.String(500))
    cost = db.Column(db.Numeric(12, 2))  # per-participant cost snapshot at confirmation
    attendance = db.Column(db.String(20))  # attended | absent
    result = db.Column(db.String(20))
    score = db.Column(db.Numeric(5, 1))
    completed_at = db.Column(db.DateTime(timezone=True))
    evaluation_rating = db.Column(db.Integer)
    evaluation_comment = db.Column(db.Text)
    evaluated_at = db.Column(db.DateTime(timezone=True))

    session = db.relationship("TrainingSession", back_populates="nominations")
    employee = db.relationship("Employee", foreign_keys=[employee_id])
    approver = db.relationship("Employee", foreign_keys=[approver_id])
    development_action = db.relationship("DevelopmentAction")
    decided_by = db.relationship("User", foreign_keys=[decided_by_id])

    __table_args__ = (
        db.UniqueConstraint("session_id", "employee_id", name="uq_training_nominations_session_employee"),
        db.CheckConstraint(f"status IN {_in(dict(NOMINATION_STATUSES))}", name="status_valid"),
        db.CheckConstraint(f"source IN {_in(dict(NOMINATION_SOURCES))}", name="source_valid"),
        db.CheckConstraint("attendance IS NULL OR attendance IN ('attended', 'absent')", name="attendance_valid"),
        db.CheckConstraint(f"result IS NULL OR result IN {_in(dict(RESULTS))}", name="result_valid"),
        db.CheckConstraint("evaluation_rating IS NULL OR evaluation_rating BETWEEN 1 AND 5", name="evaluation_valid"),
        db.Index("ix_training_nominations_org_status", "organization_id", "status"),
    )

    @property
    def status_label(self):
        return dict(NOMINATION_STATUSES)[self.status]

    @property
    def source_label(self):
        return dict(NOMINATION_SOURCES)[self.source]


class Certificate(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "certificates"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    issuer = db.Column(db.String(160))
    number = db.Column(db.String(80))
    issued_on = db.Column(db.Date, nullable=False)
    expires_on = db.Column(db.Date)
    nomination_id = db.Column(db.Integer, db.ForeignKey("training_nominations.id", ondelete="SET NULL"))
    file_id = db.Column(db.Integer, db.ForeignKey("stored_files.id", ondelete="SET NULL"))
    verified = db.Column(db.Boolean, nullable=False, default=False)
    verified_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    added_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    employee = db.relationship("Employee")
    file = db.relationship("StoredFile")
    nomination = db.relationship("Nomination")

    __table_args__ = (
        db.CheckConstraint("expires_on IS NULL OR expires_on >= issued_on", name="dates_valid"),
        db.Index("ix_certificates_org_expires", "organization_id", "expires_on"),
    )


class EmployeeSkill(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "employee_skills"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    skill = db.Column(db.String(80), nullable=False)
    level = db.Column(db.Integer, nullable=False, default=1)
    source = db.Column(db.String(20), nullable=False, default="manager")
    note = db.Column(db.String(200))

    employee = db.relationship("Employee")

    __table_args__ = (
        db.UniqueConstraint("employee_id", "skill", name="uq_employee_skills_employee_skill"),
        db.CheckConstraint("level BETWEEN 1 AND 4", name="level_valid"),
        db.CheckConstraint(f"source IN {_in(dict(SKILL_SOURCES))}", name="source_valid"),
    )

    @property
    def level_label(self):
        return dict(SKILL_LEVELS)[self.level]
