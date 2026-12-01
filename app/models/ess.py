"""Employee self-service models (Stage 9): profile change requests, HR requests and letters,
announcements with read/acknowledgement tracking."""
from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow
from app.security.crypto import EncryptedJSON

# section key → (label, icon, fields, needs_sensitive_approver, attachment_required)
PROFILE_SECTIONS = {
    "contact": ("Contact details", "phone", ("phone", "alt_phone", "email"), False, False),
    "address": ("Home address", "map-pin", ("residential_address", "digital_address"), False, False),
    "emergency": ("Emergency contact", "heart-pulse",
                  ("emergency_contact_name", "emergency_contact_relationship", "emergency_contact_phone"), False, False),
    "personal": ("Name and marital status", "user",
                 ("title", "first_name", "middle_name", "last_name", "marital_status"), False, False),
    "bank": ("Bank and payment details", "landmark",
             ("payment_method", "bank_name", "bank_branch", "bank_account_number", "mobile_money_network",
              "mobile_money_number"), True, True),
}
FIELD_LABELS = {
    "phone": "Phone", "alt_phone": "Alternative phone", "email": "Email",
    "residential_address": "Residential address", "digital_address": "GhanaPost digital address",
    "emergency_contact_name": "Emergency contact name", "emergency_contact_relationship": "Relationship",
    "emergency_contact_phone": "Emergency contact phone", "title": "Title", "first_name": "First name",
    "middle_name": "Middle name", "last_name": "Last name", "marital_status": "Marital status",
    "payment_method": "Paid by", "bank_name": "Bank", "bank_branch": "Branch",
    "bank_account_number": "Account number", "mobile_money_network": "Mobile money network",
    "mobile_money_number": "Mobile money number",
}
SENSITIVE_FIELDS = {"bank_account_number", "mobile_money_number"}
NAME_FIELDS = {"first_name", "middle_name", "last_name"}

REQUEST_KINDS = {
    # key: (label, icon, is_letter, needs_sensitive, description)
    "employment_letter": ("Employment confirmation letter", "file-text", True, False,
                          "Confirms that you work here, your position and start date."),
    "salary_letter": ("Salary confirmation letter", "banknote", True, True,
                      "Confirms your employment and basic salary — often needed for loans or tenancy."),
    "introduction_letter": ("Introduction letter", "mail", True, False,
                            "Introduces you to a bank, embassy or other institution for a stated purpose."),
    "document_copy": ("Copy of a document", "copy", False, False,
                      "A copy of your contract, appointment letter or another record HR holds."),
    "general": ("General HR enquiry", "message-circle", False, False, "Any other question for HR."),
}
REQUEST_STATUSES = ("open", "completed", "declined", "cancelled")


def _in(values):
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


class ProfileChangeRequest(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "profile_change_requests"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    requested_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    section = db.Column(db.String(20), nullable=False)
    changes = db.Column(EncryptedJSON, nullable=False)  # {field: {"old": …, "new": …}}
    note = db.Column(db.String(500))
    attachment_file_id = db.Column(db.Integer, db.ForeignKey("stored_files.id", ondelete="SET NULL"))
    status = db.Column(db.String(20), nullable=False, default="pending")
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    decided_at = db.Column(db.DateTime(timezone=True))
    decision_note = db.Column(db.String(500))

    employee = db.relationship("Employee")
    requested_by = db.relationship("User", foreign_keys=[requested_by_id])
    decided_by = db.relationship("User", foreign_keys=[decided_by_id])
    attachment = db.relationship("StoredFile")

    __table_args__ = (
        db.CheckConstraint(f"section IN {_in(PROFILE_SECTIONS)}", name="section_valid"),
        db.CheckConstraint("status IN ('pending', 'approved', 'rejected', 'cancelled')", name="status_valid"),
        db.Index("ix_profile_change_requests_org_status", "organization_id", "status"),
    )

    @property
    def section_label(self):
        return PROFILE_SECTIONS[self.section][0]

    @property
    def needs_sensitive(self):
        return PROFILE_SECTIONS[self.section][3]


class HRRequest(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "hr_requests"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    requested_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    kind = db.Column(db.String(30), nullable=False)
    subject = db.Column(db.String(160))
    addressee = db.Column(db.String(300))  # who a letter is addressed to
    purpose = db.Column(db.String(300))
    details = db.Column(db.Text)
    status = db.Column(db.String(20), nullable=False, default="open")
    response = db.Column(db.Text)
    response_file_id = db.Column(db.Integer, db.ForeignKey("stored_files.id", ondelete="SET NULL"))
    handled_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    completed_at = db.Column(db.DateTime(timezone=True))
    # Issued letters: frozen at issue time so later changes never alter an issued letter
    reference = db.Column(db.String(30))
    letter = db.Column(EncryptedJSON)

    employee = db.relationship("Employee")
    requested_by = db.relationship("User", foreign_keys=[requested_by_id])
    handled_by = db.relationship("User", foreign_keys=[handled_by_id])
    response_file = db.relationship("StoredFile")

    __table_args__ = (
        db.CheckConstraint(f"kind IN {_in(REQUEST_KINDS)}", name="kind_valid"),
        db.CheckConstraint(f"status IN {_in(REQUEST_STATUSES)}", name="status_valid"),
        db.UniqueConstraint("organization_id", "reference", name="uq_hr_requests_org_reference"),
        db.Index("ix_hr_requests_org_status", "organization_id", "status"),
    )

    @property
    def kind_label(self):
        return REQUEST_KINDS[self.kind][0]

    @property
    def is_letter(self):
        return REQUEST_KINDS[self.kind][2]

    @property
    def needs_sensitive(self):
        return REQUEST_KINDS[self.kind][3]

    @property
    def title(self):
        return self.subject or self.kind_label


class Announcement(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "announcements"

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(160), nullable=False)
    body = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(20), nullable=False, default="general")
    department_id = db.Column(db.Integer, db.ForeignKey("departments.id", ondelete="SET NULL"))  # NULL = everyone
    pinned = db.Column(db.Boolean, nullable=False, default=False)
    requires_ack = db.Column(db.Boolean, nullable=False, default=False)
    status = db.Column(db.String(20), nullable=False, default="draft")
    published_at = db.Column(db.DateTime(timezone=True))
    expires_on = db.Column(db.Date)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    published_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    department = db.relationship("Department")
    created_by = db.relationship("User", foreign_keys=[created_by_id])
    published_by = db.relationship("User", foreign_keys=[published_by_id])

    __table_args__ = (
        db.CheckConstraint("status IN ('draft', 'published', 'archived')", name="status_valid"),
        db.CheckConstraint("category IN ('general', 'policy', 'event', 'urgent', 'holiday')", name="category_valid"),
        db.Index("ix_announcements_org_status", "organization_id", "status"),
    )


ANNOUNCEMENT_CATEGORIES = [("general", "General"), ("policy", "Policy"), ("event", "Event"),
                           ("urgent", "Urgent"), ("holiday", "Holiday / closure")]
CATEGORY_TONES = {"general": "neutral", "policy": "info", "event": "success", "urgent": "danger", "holiday": "warning"}


class AnnouncementRead(TenantScopedMixin, db.Model):
    __tablename__ = "announcement_reads"

    id = db.Column(db.Integer, primary_key=True)
    announcement_id = db.Column(db.Integer, db.ForeignKey("announcements.id", ondelete="CASCADE"), nullable=False,
                                index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    read_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    acknowledged_at = db.Column(db.DateTime(timezone=True))

    user = db.relationship("User")

    __table_args__ = (
        db.UniqueConstraint("announcement_id", "user_id", name="uq_announcement_reads_announcement_user"),
    )
