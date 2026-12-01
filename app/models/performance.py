"""Performance management (Stage 11): templates, cycles, appraisals, objectives, development plans."""
from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin

RATING_SCALE = [(5, "Outstanding"), (4, "Exceeds expectations"), (3, "Meets expectations"),
                (2, "Needs improvement"), (1, "Unsatisfactory")]
RATING_LABELS = dict(RATING_SCALE)
STAGES = [("objectives", "Objectives"), ("self_assessment", "Self-assessment"),
          ("manager_review", "Manager review"), ("second_review", "Department head review"),
          ("hr_review", "HR review"), ("completed", "Completed")]
STAGE_LABELS = dict(STAGES)
CYCLE_STATUSES = [("draft", "Draft"), ("active", "Active"), ("closed", "Closed")]
RECOMMENDATIONS = [("", "No specific recommendation"), ("confirm", "Confirm appointment (end probation)"),
                   ("extend_probation", "Extend probation"), ("promotion", "Consider for promotion"),
                   ("increment", "Salary increment"), ("training", "Training and development"),
                   ("pip", "Performance improvement plan"), ("other", "Other")]
DEV_TYPES = [("training", "Training course"), ("coaching", "Coaching"), ("mentoring", "Mentoring"),
             ("on_the_job", "On-the-job assignment"), ("certification", "Certification / study"),
             ("other", "Other")]
DEV_STATUSES = [("planned", "Planned"), ("in_progress", "In progress"), ("done", "Done")]
DEFAULT_COMPETENCIES = [
    {"name": "Job knowledge", "description": "Understands the role, procedures and tools."},
    {"name": "Quality of work", "description": "Accurate, thorough and dependable output."},
    {"name": "Productivity", "description": "Delivers the expected volume of work on time."},
    {"name": "Communication", "description": "Clear and respectful spoken and written communication."},
    {"name": "Teamwork", "description": "Cooperates, shares information and supports colleagues."},
    {"name": "Initiative", "description": "Identifies problems and acts without being asked."},
    {"name": "Attendance and punctuality", "description": "Reliable attendance and time-keeping."},
    {"name": "Integrity", "description": "Honest, ethical and follows policies."},
]


def _in(values):
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


class AppraisalTemplate(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "appraisal_templates"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    description = db.Column(db.String(500))
    competencies = db.Column(db.JSON, nullable=False)  # [{"name", "description"}]
    objectives_weight = db.Column(db.Integer, nullable=False, default=60)  # % of overall score
    self_assessment = db.Column(db.Boolean, nullable=False, default=True)
    second_review = db.Column(db.Boolean, nullable=False, default=True)  # department head step
    min_objectives = db.Column(db.Integer, nullable=False, default=3)
    max_objectives = db.Column(db.Integer, nullable=False, default=8)
    status = db.Column(db.String(20), nullable=False, default="active")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "name", name="uq_appraisal_templates_org_name"),
        db.CheckConstraint("objectives_weight BETWEEN 0 AND 100", name="weight_valid"),
        db.CheckConstraint("min_objectives >= 0 AND max_objectives >= min_objectives AND max_objectives <= 20",
                           name="objective_limits_valid"),
        db.CheckConstraint("status IN ('active', 'archived')", name="status_valid"),
    )

    @property
    def competencies_weight(self):
        return 100 - self.objectives_weight


class AppraisalCycle(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "appraisal_cycles"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    template_id = db.Column(db.Integer, db.ForeignKey("appraisal_templates.id", ondelete="RESTRICT"), nullable=False)
    period_start = db.Column(db.Date, nullable=False)
    period_end = db.Column(db.Date, nullable=False)
    objectives_due = db.Column(db.Date)
    self_due = db.Column(db.Date)
    review_due = db.Column(db.Date)
    min_service_months = db.Column(db.Integer, nullable=False, default=3)
    department_id = db.Column(db.Integer, db.ForeignKey("departments.id", ondelete="SET NULL"))  # NULL = everyone
    status = db.Column(db.String(20), nullable=False, default="draft")
    launched_at = db.Column(db.DateTime(timezone=True))
    closed_at = db.Column(db.DateTime(timezone=True))
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    template = db.relationship("AppraisalTemplate")
    department = db.relationship("Department")
    appraisals = db.relationship("Appraisal", back_populates="cycle", lazy="dynamic")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "name", name="uq_appraisal_cycles_org_name"),
        db.CheckConstraint(f"status IN {_in(dict(CYCLE_STATUSES))}", name="status_valid"),
        db.CheckConstraint("period_end >= period_start", name="period_valid"),
        db.CheckConstraint("min_service_months BETWEEN 0 AND 24", name="service_valid"),
    )

    @property
    def status_label(self):
        return dict(CYCLE_STATUSES)[self.status]


class Appraisal(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "appraisals"

    id = db.Column(db.Integer, primary_key=True)
    cycle_id = db.Column(db.Integer, db.ForeignKey("appraisal_cycles.id", ondelete="CASCADE"), nullable=False,
                         index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    reviewer_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="SET NULL"), index=True)
    second_reviewer_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="SET NULL"), index=True)
    stage = db.Column(db.String(20), nullable=False, default="objectives")
    # snapshot of the employee's job at launch
    position_title = db.Column(db.String(120))
    department_name = db.Column(db.String(160))
    # competency ratings: {name: rating}
    self_competencies = db.Column(db.JSON, nullable=False, default=dict)
    manager_competencies = db.Column(db.JSON, nullable=False, default=dict)
    self_summary = db.Column(db.Text)
    manager_summary = db.Column(db.Text)
    strengths = db.Column(db.Text)
    improvements = db.Column(db.Text)
    recommendation = db.Column(db.String(30))
    second_comment = db.Column(db.Text)
    hr_comment = db.Column(db.Text)
    objective_score = db.Column(db.Numeric(4, 2))
    competency_score = db.Column(db.Numeric(4, 2))
    overall_score = db.Column(db.Numeric(4, 2))
    final_rating = db.Column(db.Integer)
    calibration_reason = db.Column(db.String(500))
    return_note = db.Column(db.String(500))
    self_skipped_reason = db.Column(db.String(300))
    employee_comment = db.Column(db.Text)
    objectives_agreed_at = db.Column(db.DateTime(timezone=True))
    self_submitted_at = db.Column(db.DateTime(timezone=True))
    manager_submitted_at = db.Column(db.DateTime(timezone=True))
    second_submitted_at = db.Column(db.DateTime(timezone=True))
    completed_at = db.Column(db.DateTime(timezone=True))
    completed_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    acknowledged_at = db.Column(db.DateTime(timezone=True))

    cycle = db.relationship("AppraisalCycle", back_populates="appraisals")
    employee = db.relationship("Employee", foreign_keys=[employee_id])
    reviewer = db.relationship("Employee", foreign_keys=[reviewer_id])
    second_reviewer = db.relationship("Employee", foreign_keys=[second_reviewer_id])
    completed_by = db.relationship("User")
    objectives = db.relationship("Objective", back_populates="appraisal", cascade="all, delete-orphan",
                                 order_by="Objective.sort_order, Objective.id")
    development = db.relationship("DevelopmentAction", back_populates="appraisal", cascade="all, delete-orphan",
                                  order_by="DevelopmentAction.id")

    __table_args__ = (
        db.UniqueConstraint("cycle_id", "employee_id", name="uq_appraisals_cycle_employee"),
        db.CheckConstraint(f"stage IN {_in(STAGE_LABELS)}", name="stage_valid"),
        db.CheckConstraint("final_rating IS NULL OR final_rating BETWEEN 1 AND 5", name="final_rating_valid"),
        db.Index("ix_appraisals_org_stage", "organization_id", "stage"),
    )

    @property
    def stage_label(self):
        return STAGE_LABELS[self.stage]

    @property
    def rating_label(self):
        return RATING_LABELS.get(self.final_rating)

    @property
    def weight_total(self):
        return sum(o.weight or 0 for o in self.objectives)


class Objective(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "objectives"

    id = db.Column(db.Integer, primary_key=True)
    appraisal_id = db.Column(db.Integer, db.ForeignKey("appraisals.id", ondelete="CASCADE"), nullable=False,
                             index=True)
    title = db.Column(db.String(200), nullable=False)
    measure = db.Column(db.String(300))  # KPI / how success is measured
    target = db.Column(db.String(200))
    weight = db.Column(db.Integer, nullable=False, default=0)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    self_rating = db.Column(db.Integer)
    self_comment = db.Column(db.Text)
    manager_rating = db.Column(db.Integer)
    manager_comment = db.Column(db.Text)

    appraisal = db.relationship("Appraisal", back_populates="objectives")

    __table_args__ = (
        db.CheckConstraint("weight BETWEEN 0 AND 100", name="weight_valid"),
        db.CheckConstraint("self_rating IS NULL OR self_rating BETWEEN 1 AND 5", name="self_rating_valid"),
        db.CheckConstraint("manager_rating IS NULL OR manager_rating BETWEEN 1 AND 5", name="manager_rating_valid"),
    )


class DevelopmentAction(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "development_actions"

    id = db.Column(db.Integer, primary_key=True)
    appraisal_id = db.Column(db.Integer, db.ForeignKey("appraisals.id", ondelete="CASCADE"), nullable=False,
                             index=True)
    need = db.Column(db.String(200), nullable=False)
    action_type = db.Column(db.String(20), nullable=False, default="training")
    action = db.Column(db.String(300))
    due_date = db.Column(db.Date)
    status = db.Column(db.String(20), nullable=False, default="planned")

    appraisal = db.relationship("Appraisal", back_populates="development")

    __table_args__ = (
        db.CheckConstraint(f"action_type IN {_in(dict(DEV_TYPES))}", name="type_valid"),
        db.CheckConstraint(f"status IN {_in(dict(DEV_STATUSES))}", name="status_valid"),
    )

    @property
    def type_label(self):
        return dict(DEV_TYPES)[self.action_type]
