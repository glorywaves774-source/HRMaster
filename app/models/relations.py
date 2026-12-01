"""Employee relations (Stage 13): confidential disciplinary and grievance cases.

A case has a subject employee (the employee answering a disciplinary case, or the complainant
of a grievance), an append-only timeline of events, and a per-case access list. Free text —
allegations, notes, responses, reasons — is encrypted at rest. Issued letters are frozen as
JSON on the event that issued them, so a letter never changes after it is sent.
"""
from datetime import date

from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin
from app.security.crypto import EncryptedJSON, EncryptedString

KINDS = [("disciplinary", "Disciplinary"), ("grievance", "Grievance")]

DISCIPLINARY_CATEGORIES = [
    ("absenteeism", "Absenteeism / lateness"), ("insubordination", "Insubordination"),
    ("negligence", "Negligence / poor workmanship"), ("dishonesty", "Theft, fraud or dishonesty"),
    ("harassment", "Harassment or bullying"), ("safety", "Health and safety breach"),
    ("conduct", "Abusive or disorderly conduct"), ("substance", "Alcohol or drugs at work"),
    ("confidentiality", "Breach of confidentiality / IT policy"), ("conflict_of_interest", "Conflict of interest"),
    ("other", "Other misconduct"),
]
GRIEVANCE_CATEGORIES = [
    ("pay", "Pay and benefits"), ("conditions", "Working conditions"), ("workload", "Workload or hours"),
    ("harassment", "Harassment or bullying"), ("discrimination", "Discrimination"),
    ("management", "Treatment by a manager"), ("colleague", "Conflict with a colleague"),
    ("policy", "Unfair application of a policy"), ("safety", "Health and safety concern"), ("other", "Other"),
]
SEVERITIES = [("minor", "Minor"), ("serious", "Serious"), ("gross", "Gross misconduct")]

STATUSES = [("open", "Reported"), ("investigation", "Under investigation"), ("query", "Query issued"),
            ("hearing", "Hearing scheduled"), ("decided", "Decided"), ("appeal", "Under appeal"),
            ("closed", "Closed"), ("withdrawn", "Withdrawn")]
ACTIVE_STATUSES = ("open", "investigation", "query", "hearing", "decided", "appeal")

DISCIPLINARY_OUTCOMES = [
    ("no_case", "No case to answer"), ("counselling", "Counselling (no formal sanction)"),
    ("verbal_warning", "Verbal warning"), ("written_warning", "Written warning"),
    ("final_warning", "Final written warning"), ("suspension", "Suspension without pay"),
    ("demotion", "Demotion"), ("dismissal", "Dismissal with notice"), ("summary_dismissal", "Summary dismissal"),
]
GRIEVANCE_OUTCOMES = [("upheld", "Upheld"), ("partly_upheld", "Partly upheld"), ("not_upheld", "Not upheld"),
                      ("resolved", "Resolved informally")]
OUTCOMES = DISCIPLINARY_OUTCOMES + GRIEVANCE_OUTCOMES
WARNING_OUTCOMES = ("verbal_warning", "written_warning", "final_warning")
# Months a warning stays live on the record unless the decision sets another expiry.
WARNING_MONTHS = {"verbal_warning": 6, "written_warning": 12, "final_warning": 12}
APPEAL_OUTCOMES = [("upheld", "Original decision upheld"), ("varied", "Decision varied"),
                   ("overturned", "Decision overturned")]

ACCESS_ROLES = [("handler", "Case handler"), ("investigator", "Investigator"), ("panel", "Hearing panel"),
                ("viewer", "View only")]

EVENT_KINDS = [
    ("opened", "Case opened"), ("note", "Note"), ("evidence", "Evidence added"),
    ("investigation", "Investigation started"), ("suspended", "Suspended pending investigation"),
    ("suspension_lifted", "Suspension lifted"), ("query", "Query issued"), ("response", "Response received"),
    ("hearing", "Hearing scheduled"), ("hearing_held", "Hearing held"), ("decision", "Decision"),
    ("appeal", "Appeal lodged"), ("appeal_decision", "Appeal decision"), ("closed", "Case closed"),
    ("withdrawn", "Case withdrawn"), ("access", "Access changed"), ("acknowledged", "Acknowledged by employee"),
]
# Letters are frozen on these events.
LETTER_EVENTS = {"query": "Query letter", "hearing": "Invitation to a hearing", "decision": "Outcome letter",
                 "appeal_decision": "Appeal outcome letter"}


def _in(values):
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _keys(pairs):
    return [k for k, _ in pairs]


class ERCase(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "er_cases"

    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(20), nullable=False)
    kind = db.Column(db.String(20), nullable=False)
    # Disciplinary: the employee answering the case. Grievance: the employee who raised it.
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    # Grievance only: the person complained about, if any.
    respondent_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="SET NULL"))
    category = db.Column(db.String(30), nullable=False)
    severity = db.Column(db.String(10))
    title = db.Column(EncryptedString, nullable=False)
    summary = db.Column(EncryptedString, nullable=False)
    desired_outcome = db.Column(EncryptedString)  # grievance: what the employee is asking for
    incident_date = db.Column(db.Date)
    source = db.Column(db.String(10), nullable=False, default="hr")  # hr | manager | employee
    restricted = db.Column(db.Boolean, nullable=False, default=False)
    status = db.Column(db.String(20), nullable=False, default="open")
    reported_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    handler_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    # Interim suspension while the matter is investigated (normally on full pay)
    suspended_from = db.Column(db.Date)
    suspended_until = db.Column(db.Date)
    suspension_paid = db.Column(db.Boolean)

    query_due = db.Column(db.Date)
    query_responded_at = db.Column(db.DateTime(timezone=True))
    hearing_at = db.Column(db.DateTime(timezone=True))
    hearing_location = db.Column(db.String(200))

    outcome = db.Column(db.String(30))
    final_outcome = db.Column(db.String(30))  # after any appeal
    outcome_reasons = db.Column(EncryptedString)
    sanction_effective = db.Column(db.Date)
    sanction_until = db.Column(db.Date)  # end of an unpaid suspension
    warning_expires_on = db.Column(db.Date)
    decided_at = db.Column(db.DateTime(timezone=True))
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    appeal_deadline = db.Column(db.Date)
    appealed_at = db.Column(db.DateTime(timezone=True))
    appeal_grounds = db.Column(EncryptedString)
    appeal_outcome = db.Column(db.String(20))
    appeal_reasons = db.Column(EncryptedString)
    appeal_decided_at = db.Column(db.DateTime(timezone=True))
    appeal_decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    acknowledged_at = db.Column(db.DateTime(timezone=True))
    closed_at = db.Column(db.DateTime(timezone=True))

    employee = db.relationship("Employee", foreign_keys=[employee_id])
    respondent = db.relationship("Employee", foreign_keys=[respondent_id])
    handler = db.relationship("User", foreign_keys=[handler_id])
    reported_by = db.relationship("User", foreign_keys=[reported_by_id])
    decided_by = db.relationship("User", foreign_keys=[decided_by_id])
    appeal_decided_by = db.relationship("User", foreign_keys=[appeal_decided_by_id])
    events = db.relationship("CaseEvent", back_populates="case", order_by="CaseEvent.id",
                             cascade="all, delete-orphan", lazy="dynamic")
    access = db.relationship("CaseAccess", back_populates="case", cascade="all, delete-orphan", lazy="dynamic")

    __table_args__ = (
        db.CheckConstraint(f"kind IN {_in(_keys(KINDS))}", name="kind_valid"),
        db.CheckConstraint(f"status IN {_in(_keys(STATUSES))}", name="status_valid"),
        db.CheckConstraint(f"severity IS NULL OR severity IN {_in(_keys(SEVERITIES))}", name="severity_valid"),
        db.CheckConstraint("source IN ('hr', 'manager', 'employee')", name="source_valid"),
        db.CheckConstraint(f"outcome IS NULL OR outcome IN {_in(_keys(OUTCOMES))}", name="outcome_valid"),
        db.CheckConstraint(f"final_outcome IS NULL OR final_outcome IN {_in(_keys(OUTCOMES))}",
                           name="final_outcome_valid"),
        db.CheckConstraint(f"appeal_outcome IS NULL OR appeal_outcome IN {_in(_keys(APPEAL_OUTCOMES))}",
                           name="appeal_outcome_valid"),
        db.CheckConstraint("respondent_id IS NULL OR respondent_id <> employee_id", name="respondent_not_subject"),
        db.UniqueConstraint("organization_id", "reference", name="uq_er_cases_org_reference"),
        db.Index("ix_er_cases_org_status", "organization_id", "status"),
    )

    @property
    def kind_label(self):
        return dict(KINDS)[self.kind]

    @property
    def status_label(self):
        return dict(STATUSES)[self.status]

    @property
    def category_label(self):
        cats = DISCIPLINARY_CATEGORIES if self.kind == "disciplinary" else GRIEVANCE_CATEGORIES
        return dict(cats).get(self.category, self.category)

    @property
    def severity_label(self):
        return dict(SEVERITIES).get(self.severity) if self.severity else None

    @property
    def outcome_label(self):
        return dict(OUTCOMES).get(self.final_outcome or self.outcome) if (self.final_outcome or self.outcome) else None

    @property
    def original_outcome_label(self):
        return dict(OUTCOMES).get(self.outcome) if self.outcome else None

    @property
    def appeal_outcome_label(self):
        return dict(APPEAL_OUTCOMES).get(self.appeal_outcome) if self.appeal_outcome else None

    @property
    def is_active(self):
        return self.status in ACTIVE_STATUSES

    @property
    def is_suspended(self):
        today = date.today()
        return bool(self.suspended_from and self.suspended_from <= today and
                    (self.suspended_until is None or self.suspended_until >= today) and self.is_active)

    @property
    def warning_live(self):
        return bool(self.kind == "disciplinary" and self.final_outcome in WARNING_OUTCOMES and
                    self.status in ("decided", "appeal", "closed") and
                    (self.warning_expires_on is None or self.warning_expires_on >= date.today()))

    @property
    def can_appeal(self):
        return (self.status == "decided" and self.appealed_at is None and self.appeal_deadline is not None
                and self.appeal_deadline >= date.today())

    @property
    def subject_label(self):
        return "Employee" if self.kind == "disciplinary" else "Raised by"


class CaseEvent(TenantScopedMixin, db.Model):
    """Append-only timeline entry. ``shared`` entries are visible to the subject employee."""
    __tablename__ = "er_case_events"

    id = db.Column(db.Integer, primary_key=True)
    case_id = db.Column(db.Integer, db.ForeignKey("er_cases.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False)
    body = db.Column(EncryptedString)
    shared = db.Column(db.Boolean, nullable=False, default=False)
    author_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    file_id = db.Column(db.Integer, db.ForeignKey("stored_files.id", ondelete="SET NULL"))
    letter = db.Column(EncryptedJSON)  # frozen letter content for query / hearing / outcome letters
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=db.func.now(),
                           server_default=db.func.now())

    case = db.relationship("ERCase", back_populates="events")
    author = db.relationship("User")
    file = db.relationship("StoredFile")

    __table_args__ = (db.CheckConstraint(f"kind IN {_in(_keys(EVENT_KINDS))}", name="kind_valid"),)

    @property
    def kind_label(self):
        return dict(EVENT_KINDS)[self.kind]

    @property
    def letter_label(self):
        return LETTER_EVENTS.get(self.kind) if self.letter else None


class CaseAccess(TenantScopedMixin, db.Model):
    """Explicit access to one case — investigators, panel members, or HR staff on a restricted case."""
    __tablename__ = "er_case_access"

    id = db.Column(db.Integer, primary_key=True)
    case_id = db.Column(db.Integer, db.ForeignKey("er_cases.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    role = db.Column(db.String(20), nullable=False, default="viewer")
    granted_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=db.func.now(),
                           server_default=db.func.now())

    case = db.relationship("ERCase", back_populates="access")
    user = db.relationship("User", foreign_keys=[user_id])
    granted_by = db.relationship("User", foreign_keys=[granted_by_id])

    __table_args__ = (
        db.CheckConstraint(f"role IN {_in(_keys(ACCESS_ROLES))}", name="role_valid"),
        db.UniqueConstraint("case_id", "user_id", name="uq_er_case_access_case_user"),
    )

    @property
    def role_label(self):
        return dict(ACCESS_ROLES)[self.role]
