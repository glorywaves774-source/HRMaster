"""Documents & contracts (Stage 14).

* **Library** — organization documents (policies, handbook, forms) with categories, numbered versions,
  an audience, an optional review date, and per-version acknowledgements by employees.
* **Letters** — templates with safe ``{{ merge.fields }}`` and letters generated from them for one
  employee. The rendered letter is frozen (encrypted) with its SHA-256 at issue.
* **Signatures** — requests for an employee to e-sign a generated letter or an uploaded employee
  document, through a provider adapter (built-in by default). The document's SHA-256 is fixed when the
  request is made and checked again at signing, so any later change is detectable.
* **Reminder log** — when an expiry reminder was last sent for an item, so reminders aren't repeated.
"""
from datetime import date

from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow
from app.security.crypto import EncryptedJSON

DEFAULT_CATEGORIES = ["Policies", "Employee handbook", "Code of conduct", "Health and safety", "Forms",
                      "Benefits", "IT and data protection"]
AUDIENCES = [("all", "Everyone"), ("departments", "Selected departments"), ("hr", "HR team only")]
DOC_STATUSES = [("active", "Active"), ("archived", "Archived")]

LETTER_KINDS = [
    ("appointment", "Appointment letter"), ("confirmation", "Confirmation of appointment"),
    ("promotion", "Promotion"), ("transfer", "Transfer"), ("salary", "Salary adjustment"),
    ("introduction", "Introduction / employment verification"), ("resignation_acceptance", "Acceptance of resignation"),
    ("contract_renewal", "Contract renewal"), ("other", "Other"),
]

SIGNATURE_STATUSES = [("pending", "Awaiting signature"), ("signed", "Signed"), ("declined", "Declined"),
                      ("cancelled", "Cancelled"), ("expired", "Expired")]


def _in(values):
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _keys(pairs):
    return [k for k, _ in pairs]


class DocumentCategory(TenantScopedMixin, db.Model):
    __tablename__ = "document_categories"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    active = db.Column(db.Boolean, nullable=False, default=True)

    __table_args__ = (db.UniqueConstraint("organization_id", "name", name="uq_document_categories_org_name"),)


class Document(TenantScopedMixin, TimestampMixin, db.Model):
    """An organization document in the library."""
    __tablename__ = "documents"

    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(db.Integer, db.ForeignKey("document_categories.id", ondelete="RESTRICT"), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.String(2000))
    audience = db.Column(db.String(20), nullable=False, default="all")
    department_ids = db.Column(db.JSON)  # when audience == "departments"
    requires_acknowledgement = db.Column(db.Boolean, nullable=False, default=False)
    review_date = db.Column(db.Date)  # when the owner should review / renew it
    status = db.Column(db.String(20), nullable=False, default="active")
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    current_version_id = db.Column(db.Integer, db.ForeignKey("document_versions.id", ondelete="SET NULL",
                                                             use_alter=True, name="fk_documents_current_version"))

    category = db.relationship("DocumentCategory")
    owner = db.relationship("User")
    current_version = db.relationship("DocumentVersion", foreign_keys=[current_version_id], post_update=True)
    versions = db.relationship("DocumentVersion", foreign_keys="DocumentVersion.document_id",
                               back_populates="document", order_by="desc(DocumentVersion.number)", lazy="dynamic")

    __table_args__ = (
        db.CheckConstraint(f"audience IN {_in(_keys(AUDIENCES))}", name="audience_valid"),
        db.CheckConstraint(f"status IN {_in(_keys(DOC_STATUSES))}", name="status_valid"),
    )

    @property
    def audience_label(self):
        return dict(AUDIENCES)[self.audience]

    @property
    def review_due(self):
        return self.review_date is not None and self.review_date <= date.today()


class DocumentVersion(TenantScopedMixin, db.Model):
    __tablename__ = "document_versions"

    id = db.Column(db.Integer, primary_key=True)
    document_id = db.Column(db.Integer, db.ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    number = db.Column(db.Integer, nullable=False)
    file_id = db.Column(db.Integer, db.ForeignKey("stored_files.id", ondelete="RESTRICT"), nullable=False)
    notes = db.Column(db.String(1000))  # what changed
    effective_date = db.Column(db.Date)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    # Stage 15: text extracted for the HR assistant (ok | empty | unsupported | error) and a cached summary
    text_status = db.Column(db.String(12))
    text_chars = db.Column(db.Integer)
    ai_summary = db.Column(db.Text)
    ai_summary_at = db.Column(db.DateTime(timezone=True))

    document = db.relationship("Document", foreign_keys=[document_id], back_populates="versions")
    file = db.relationship("StoredFile")
    uploaded_by = db.relationship("User")
    acknowledgements = db.relationship("DocumentAcknowledgement", back_populates="version", lazy="dynamic",
                                       cascade="all, delete-orphan")

    __table_args__ = (db.UniqueConstraint("document_id", "number", name="uq_document_versions_doc_number"),)


class DocumentAcknowledgement(TenantScopedMixin, db.Model):
    """An employee confirmed they have read a specific version."""
    __tablename__ = "document_acknowledgements"

    id = db.Column(db.Integer, primary_key=True)
    version_id = db.Column(db.Integer, db.ForeignKey("document_versions.id", ondelete="CASCADE"), nullable=False,
                           index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    acknowledged_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    version = db.relationship("DocumentVersion", back_populates="acknowledgements")
    employee = db.relationship("Employee")

    __table_args__ = (db.UniqueConstraint("version_id", "employee_id", name="uq_document_ack_version_employee"),)


class LetterTemplate(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "letter_templates"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    kind = db.Column(db.String(30), nullable=False, default="other")
    subject = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False)
    signatory_name = db.Column(db.String(120))
    signatory_title = db.Column(db.String(120))
    requires_signature = db.Column(db.Boolean, nullable=False, default=False)
    share_with_employee = db.Column(db.Boolean, nullable=False, default=True)
    active = db.Column(db.Boolean, nullable=False, default=True)

    __table_args__ = (
        db.CheckConstraint(f"kind IN {_in(_keys(LETTER_KINDS))}", name="kind_valid"),
        db.UniqueConstraint("organization_id", "name", name="uq_letter_templates_org_name"),
    )

    @property
    def kind_label(self):
        return dict(LETTER_KINDS)[self.kind]


class GeneratedLetter(TenantScopedMixin, db.Model):
    """A letter issued to one employee — frozen at issue."""
    __tablename__ = "generated_letters"

    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(20), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    template_id = db.Column(db.Integer, db.ForeignKey("letter_templates.id", ondelete="SET NULL"))
    kind = db.Column(db.String(30), nullable=False)
    content = db.Column(EncryptedJSON, nullable=False)  # subject, body, letterhead, signatory, addressee
    sha256 = db.Column(db.String(64), nullable=False)
    shared_with_employee = db.Column(db.Boolean, nullable=False, default=True)
    issued_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    issued_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    voided_at = db.Column(db.DateTime(timezone=True))
    void_reason = db.Column(db.String(500))

    employee = db.relationship("Employee")
    template = db.relationship("LetterTemplate")
    issued_by = db.relationship("User")

    __table_args__ = (
        db.CheckConstraint(f"kind IN {_in(_keys(LETTER_KINDS))}", name="kind_valid"),
        db.UniqueConstraint("organization_id", "reference", name="uq_generated_letters_org_reference"),
    )

    @property
    def kind_label(self):
        return dict(LETTER_KINDS)[self.kind]

    @property
    def subject(self):
        return (self.content or {}).get("subject", "")


class SignatureRequest(TenantScopedMixin, db.Model):
    """A request for an employee to e-sign one document."""
    __tablename__ = "signature_requests"

    id = db.Column(db.Integer, primary_key=True)
    letter_id = db.Column(db.Integer, db.ForeignKey("generated_letters.id", ondelete="CASCADE"), index=True)
    employee_document_id = db.Column(db.Integer, db.ForeignKey("employee_documents.id", ondelete="CASCADE"),
                                     index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False)
    message = db.Column(db.String(1000))
    provider = db.Column(db.String(30), nullable=False, default="internal")
    provider_ref = db.Column(db.String(120))
    status = db.Column(db.String(20), nullable=False, default="pending")
    document_sha256 = db.Column(db.String(64), nullable=False)
    requested_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    requested_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    expires_on = db.Column(db.Date, nullable=False)
    viewed_at = db.Column(db.DateTime(timezone=True))
    signed_at = db.Column(db.DateTime(timezone=True))
    signer_name = db.Column(db.String(160))
    signer_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    evidence = db.Column(EncryptedJSON)  # ip hash, user agent, method, hash checked at signing
    decline_reason = db.Column(db.String(1000))
    closed_at = db.Column(db.DateTime(timezone=True))

    letter = db.relationship("GeneratedLetter", backref=db.backref("signature_requests", lazy="dynamic"))
    employee_document = db.relationship("EmployeeDocument")
    employee = db.relationship("Employee")
    requested_by = db.relationship("User", foreign_keys=[requested_by_id])
    signer_user = db.relationship("User", foreign_keys=[signer_user_id])

    __table_args__ = (
        db.CheckConstraint(f"status IN {_in(_keys(SIGNATURE_STATUSES))}", name="status_valid"),
        db.CheckConstraint("(letter_id IS NULL) <> (employee_document_id IS NULL)", name="one_target"),
    )

    @property
    def effective_status(self):
        if self.status == "pending" and self.expires_on < date.today():
            return "expired"
        return self.status

    @property
    def status_label(self):
        return dict(SIGNATURE_STATUSES)[self.effective_status]


class ReminderLog(TenantScopedMixin, db.Model):
    """When a reminder was last sent for an item (e.g. ``employee_document:12``)."""
    __tablename__ = "reminder_log"

    id = db.Column(db.Integer, primary_key=True)
    item_key = db.Column(db.String(60), nullable=False)
    sent_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (db.UniqueConstraint("organization_id", "item_key", name="uq_reminder_log_org_item"),)
