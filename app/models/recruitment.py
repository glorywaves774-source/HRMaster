"""Recruitment models (Stage 10): vacancies, candidates, applications, interviews, scores, offers."""
from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow
from app.security.crypto import EncryptedJSON, EncryptedString

VACANCY_STATUSES = [("draft", "Draft"), ("open", "Open"), ("closed", "Closed"), ("filled", "Filled"),
                    ("cancelled", "Cancelled")]
STAGES = [("applied", "Applied"), ("screening", "Screening"), ("interview", "Interview"), ("offer", "Offer"),
          ("hired", "Hired"), ("rejected", "Not successful"), ("withdrawn", "Withdrawn")]
ACTIVE_STAGES = ("applied", "screening", "interview", "offer")
STAGE_LABELS = dict(STAGES)
SOURCES = [("careers_page", "Careers page"), ("referral", "Employee referral"), ("linkedin", "LinkedIn"),
           ("job_board", "Job board / newspaper"), ("walk_in", "Walk-in / unsolicited"), ("agency", "Agency"),
           ("internal", "Internal applicant"), ("other", "Other")]
INTERVIEW_MODES = [("in_person", "In person"), ("phone", "Phone"), ("video", "Video call")]
RECOMMENDATIONS = [("strong_yes", "Strong hire"), ("yes", "Hire"), ("no", "No hire"), ("strong_no", "Strong no")]
DEFAULT_CRITERIA = ["Technical skills", "Relevant experience", "Communication", "Problem solving",
                    "Motivation and fit"]
REJECTION_REASONS = [("not_qualified", "Does not meet requirements"), ("experience", "Not enough experience"),
                     ("interview", "Interview performance"), ("better_candidate", "Stronger candidate selected"),
                     ("salary", "Salary expectations"), ("no_show", "Did not attend"), ("other", "Other")]
OFFER_STATUSES = ("draft", "issued", "accepted", "declined", "withdrawn", "expired")


def _in(values):
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


class Vacancy(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "vacancies"

    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(30), nullable=False)
    slug = db.Column(db.String(120), nullable=False)
    title = db.Column(db.String(160), nullable=False)
    position_id = db.Column(db.Integer, db.ForeignKey("positions.id", ondelete="SET NULL"))
    department_id = db.Column(db.Integer, db.ForeignKey("departments.id", ondelete="SET NULL"))
    employment_type = db.Column(db.String(30), nullable=False, default="permanent")
    location = db.Column(db.String(160))
    openings = db.Column(db.Integer, nullable=False, default=1)
    description = db.Column(db.Text, nullable=False)
    requirements = db.Column(db.Text)
    salary_min = db.Column(db.Numeric(14, 2))
    salary_max = db.Column(db.Numeric(14, 2))
    show_salary = db.Column(db.Boolean, nullable=False, default=False)
    closing_date = db.Column(db.Date)
    is_public = db.Column(db.Boolean, nullable=False, default=True)
    criteria = db.Column(db.JSON, nullable=False, default=lambda: list(DEFAULT_CRITERIA))
    status = db.Column(db.String(20), nullable=False, default="draft")
    published_at = db.Column(db.DateTime(timezone=True))
    hiring_manager_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    position = db.relationship("Position")
    department = db.relationship("Department")
    hiring_manager = db.relationship("User", foreign_keys=[hiring_manager_id])
    applications = db.relationship("Application", back_populates="vacancy", lazy="dynamic")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "reference", name="uq_vacancies_org_reference"),
        db.UniqueConstraint("organization_id", "slug", name="uq_vacancies_org_slug"),
        db.CheckConstraint(f"status IN {_in(dict(VACANCY_STATUSES))}", name="status_valid"),
        db.CheckConstraint("openings >= 1", name="openings_valid"),
        db.CheckConstraint("salary_min IS NULL OR salary_max IS NULL OR salary_min <= salary_max",
                           name="salary_valid"),
        db.Index("ix_vacancies_org_status", "organization_id", "status"),
    )

    @property
    def status_label(self):
        return dict(VACANCY_STATUSES)[self.status]

    def accepting_applications(self, today):
        return self.status == "open" and (self.closing_date is None or self.closing_date >= today)


class Candidate(TenantScopedMixin, TimestampMixin, db.Model):
    """A person in the organization's talent pool; may apply to several vacancies."""
    __tablename__ = "candidates"

    id = db.Column(db.Integer, primary_key=True)
    first_name = db.Column(db.String(80), nullable=False)
    last_name = db.Column(db.String(80), nullable=False)
    email = db.Column(db.String(255), nullable=False)
    phone = db.Column(db.String(40))
    location = db.Column(db.String(160))
    cv_file_id = db.Column(db.Integer, db.ForeignKey("stored_files.id", ondelete="SET NULL"))
    consent_at = db.Column(db.DateTime(timezone=True))  # Data Protection Act, 2012 (Act 843)
    anonymized_at = db.Column(db.DateTime(timezone=True))
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="SET NULL"))

    cv_file = db.relationship("StoredFile")
    employee = db.relationship("Employee")
    applications = db.relationship("Application", back_populates="candidate", lazy="dynamic")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "email", name="uq_candidates_org_email"),
    )

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}"

    @property
    def initials(self):
        return (self.first_name[:1] + self.last_name[:1]).upper()


class Application(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "applications"

    id = db.Column(db.Integer, primary_key=True)
    vacancy_id = db.Column(db.Integer, db.ForeignKey("vacancies.id", ondelete="CASCADE"), nullable=False, index=True)
    candidate_id = db.Column(db.Integer, db.ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False,
                             index=True)
    stage = db.Column(db.String(20), nullable=False, default="applied")
    source = db.Column(db.String(20), nullable=False, default="careers_page")
    cover_letter = db.Column(db.Text)
    cv_file_id = db.Column(db.Integer, db.ForeignKey("stored_files.id", ondelete="SET NULL"))
    expected_salary = db.Column(db.String(60))
    notice_period = db.Column(db.String(60))
    rejection_reason = db.Column(db.String(30))
    stage_changed_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    ip_hash = db.Column(db.String(64))
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    vacancy = db.relationship("Vacancy", back_populates="applications")
    candidate = db.relationship("Candidate", back_populates="applications")
    cv_file = db.relationship("StoredFile")
    events = db.relationship("ApplicationEvent", back_populates="application", cascade="all, delete-orphan",
                             order_by="desc(ApplicationEvent.created_at)")
    interviews = db.relationship("Interview", back_populates="application", cascade="all, delete-orphan",
                                 order_by="Interview.scheduled_at")
    offer = db.relationship("Offer", back_populates="application", uselist=False, cascade="all, delete-orphan")

    __table_args__ = (
        db.UniqueConstraint("vacancy_id", "candidate_id", name="uq_applications_vacancy_candidate"),
        db.CheckConstraint(f"stage IN {_in(STAGE_LABELS)}", name="stage_valid"),
        db.CheckConstraint(f"source IN {_in(dict(SOURCES))}", name="source_valid"),
        db.Index("ix_applications_org_stage", "organization_id", "stage"),
    )

    @property
    def stage_label(self):
        return STAGE_LABELS[self.stage]

    @property
    def is_active(self):
        return self.stage in ACTIVE_STAGES


class ApplicationEvent(TenantScopedMixin, db.Model):
    """Timeline: stage changes, notes, interviews, offers."""
    __tablename__ = "application_events"

    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("applications.id", ondelete="CASCADE"), nullable=False,
                               index=True)
    kind = db.Column(db.String(20), nullable=False)
    from_stage = db.Column(db.String(20))
    to_stage = db.Column(db.String(20))
    note = db.Column(db.Text)
    actor_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    application = db.relationship("Application", back_populates="events")
    actor = db.relationship("User")


interview_panelists = db.Table(
    "interview_panelists",
    db.Column("interview_id", db.Integer, db.ForeignKey("interviews.id", ondelete="CASCADE"), primary_key=True),
    db.Column("user_id", db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
)


class Interview(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "interviews"

    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("applications.id", ondelete="CASCADE"), nullable=False,
                               index=True)
    title = db.Column(db.String(120), nullable=False, default="Interview")
    scheduled_at = db.Column(db.DateTime(timezone=True), nullable=False)
    duration_minutes = db.Column(db.Integer, nullable=False, default=45)
    mode = db.Column(db.String(20), nullable=False, default="in_person")
    location = db.Column(db.String(300))
    status = db.Column(db.String(20), nullable=False, default="scheduled")
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    application = db.relationship("Application", back_populates="interviews")
    panel = db.relationship("User", secondary=interview_panelists, order_by="User.full_name")
    scores = db.relationship("InterviewScore", back_populates="interview", cascade="all, delete-orphan")

    __table_args__ = (
        db.CheckConstraint(f"mode IN {_in(dict(INTERVIEW_MODES))}", name="mode_valid"),
        db.CheckConstraint("status IN ('scheduled', 'completed', 'cancelled')", name="status_valid"),
        db.CheckConstraint("duration_minutes BETWEEN 5 AND 600", name="duration_valid"),
    )

    @property
    def mode_label(self):
        return dict(INTERVIEW_MODES)[self.mode]


class InterviewScore(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "interview_scores"

    id = db.Column(db.Integer, primary_key=True)
    interview_id = db.Column(db.Integer, db.ForeignKey("interviews.id", ondelete="CASCADE"), nullable=False,
                             index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    ratings = db.Column(db.JSON, nullable=False)  # {criterion: 1..5}
    overall = db.Column(db.Numeric(3, 2), nullable=False)
    recommendation = db.Column(db.String(20), nullable=False)
    comments = db.Column(db.Text)

    interview = db.relationship("Interview", back_populates="scores")
    user = db.relationship("User")

    __table_args__ = (
        db.UniqueConstraint("interview_id", "user_id", name="uq_interview_scores_interview_user"),
        db.CheckConstraint(f"recommendation IN {_in(dict(RECOMMENDATIONS))}", name="recommendation_valid"),
        db.CheckConstraint("overall BETWEEN 1 AND 5", name="overall_valid"),
    )

    @property
    def recommendation_label(self):
        return dict(RECOMMENDATIONS)[self.recommendation]


class Offer(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "offers"

    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("applications.id", ondelete="CASCADE"), nullable=False,
                               unique=True)
    position_id = db.Column(db.Integer, db.ForeignKey("positions.id", ondelete="SET NULL"))
    department_id = db.Column(db.Integer, db.ForeignKey("departments.id", ondelete="SET NULL"))
    employment_type = db.Column(db.String(30), nullable=False, default="permanent")
    start_date = db.Column(db.Date, nullable=False)
    basic_salary = db.Column(EncryptedString, nullable=False)
    currency = db.Column(db.String(3), nullable=False, default="GHS")
    probation_months = db.Column(db.Integer, nullable=False, default=6)
    expires_on = db.Column(db.Date, nullable=False)
    extra_terms = db.Column(db.Text)
    signatory_name = db.Column(db.String(120))
    signatory_title = db.Column(db.String(120))
    status = db.Column(db.String(20), nullable=False, default="draft")
    reference = db.Column(db.String(30))
    letter = db.Column(EncryptedJSON)
    token_hash = db.Column(db.String(64), index=True)
    issued_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    issued_at = db.Column(db.DateTime(timezone=True))
    responded_at = db.Column(db.DateTime(timezone=True))
    response_note = db.Column(db.String(500))
    response_channel = db.Column(db.String(20))  # link | recorded
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="SET NULL"))

    application = db.relationship("Application", back_populates="offer")
    position = db.relationship("Position")
    department = db.relationship("Department")
    issued_by = db.relationship("User")
    employee = db.relationship("Employee")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "reference", name="uq_offers_org_reference"),
        db.CheckConstraint(f"status IN {_in(OFFER_STATUSES)}", name="status_valid"),
        db.CheckConstraint("probation_months BETWEEN 0 AND 24", name="probation_valid"),
    )
