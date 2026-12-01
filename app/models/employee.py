"""Employee management & organization structure models (Stage 4)."""
from datetime import date, timedelta

from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow
from app.security.crypto import EncryptedString

# ---------------------------------------------------------------- reference data
GENDERS = [("female", "Female"), ("male", "Male"), ("other", "Other"), ("undisclosed", "Prefer not to say")]
MARITAL_STATUSES = [("single", "Single"), ("married", "Married"), ("divorced", "Divorced"),
                    ("widowed", "Widowed"), ("separated", "Separated")]
EMPLOYMENT_TYPES = [
    ("permanent", "Permanent"), ("contract", "Fixed-term contract"), ("temporary", "Temporary"),
    ("part_time", "Part-time"), ("casual", "Casual"), ("intern", "Intern"),
    ("national_service", "National Service"), ("consultant", "Consultant"),
]
EMPLOYMENT_STATUSES = [
    ("probation", "On probation"), ("active", "Active"), ("suspended", "Suspended"),
    ("resigned", "Resigned"), ("terminated", "Terminated"), ("retired", "Retired"), ("deceased", "Deceased"),
]
CURRENT_STATUSES = ("probation", "active", "suspended")
EXIT_STATUSES = ("resigned", "terminated", "retired", "deceased")
CONTRACT_TYPES = [
    ("permanent", "Permanent appointment"), ("fixed_term", "Fixed-term"), ("probation", "Probationary"),
    ("internship", "Internship"), ("national_service", "National Service"), ("consultancy", "Consultancy"),
]
CONTRACT_STATUSES = ("active", "expired", "terminated", "superseded")
DOCUMENT_CATEGORIES = [
    ("cv", "CV / Résumé"), ("certificate", "Certificate / qualification"), ("identification", "Identification"),
    ("contract", "Employment contract"), ("appointment_letter", "Appointment letter"),
    ("promotion_letter", "Promotion letter"), ("transfer_letter", "Transfer letter"),
    ("warning_letter", "Warning letter"), ("medical", "Medical"), ("other", "Other"),
]
MOVEMENT_TYPES = {
    "hire": "Hired", "promotion": "Promotion", "transfer": "Transfer", "suspension": "Suspended",
    "reinstatement": "Reinstated", "confirmation": "Confirmed after probation", "resignation": "Resigned",
    "termination": "Terminated", "retirement": "Retired", "deceased": "Deceased", "salary_change": "Salary change",
}

LABELS = {
    "gender": dict(GENDERS), "marital_status": dict(MARITAL_STATUSES), "employment_type": dict(EMPLOYMENT_TYPES),
    "employment_status": dict(EMPLOYMENT_STATUSES), "contract_type": dict(CONTRACT_TYPES),
    "document_category": dict(DOCUMENT_CATEGORIES), "movement_type": MOVEMENT_TYPES,
}


def _in(values):
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


# ---------------------------------------------------------------- structure
class Department(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "departments"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    code = db.Column(db.String(20))
    description = db.Column(db.String(500))
    parent_id = db.Column(db.Integer, db.ForeignKey("departments.id", ondelete="RESTRICT"), index=True)
    head_employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", use_alter=True, ondelete="SET NULL"))
    status = db.Column(db.String(20), nullable=False, default="active")
    closed_at = db.Column(db.DateTime(timezone=True))

    parent = db.relationship("Department", remote_side=[id], foreign_keys=[parent_id])
    head = db.relationship("Employee", foreign_keys=[head_employee_id], post_update=True)

    __table_args__ = (
        db.UniqueConstraint("organization_id", "name", name="uq_departments_org_name"),
        db.UniqueConstraint("organization_id", "code", name="uq_departments_org_code"),
        db.CheckConstraint("status IN ('active', 'closed')", name="status_valid"),
    )

    @property
    def is_active(self):
        return self.status == "active"


class JobGrade(TenantScopedMixin, TimestampMixin, db.Model):
    """Organization-defined grade/level with an optional salary band (Stage 5)."""

    __tablename__ = "job_grades"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(20), nullable=False)
    name = db.Column(db.String(80), nullable=False)
    level = db.Column(db.Integer, nullable=False, default=0)  # higher = more senior
    min_salary = db.Column(db.Numeric(14, 2))
    max_salary = db.Column(db.Numeric(14, 2))
    description = db.Column(db.String(500))
    status = db.Column(db.String(20), nullable=False, default="active")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "code", name="uq_job_grades_org_code"),
        db.CheckConstraint("status IN ('active', 'archived')", name="status_valid"),
        db.CheckConstraint("min_salary IS NULL OR max_salary IS NULL OR min_salary <= max_salary", name="band_valid"),
    )

    @property
    def label(self):
        return f"{self.code} · {self.name}" if self.name and self.name != self.code else self.code


class Position(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "positions"

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(120), nullable=False)
    department_id = db.Column(db.Integer, db.ForeignKey("departments.id", ondelete="RESTRICT"), index=True)
    grade_id = db.Column(db.Integer, db.ForeignKey("job_grades.id", ondelete="SET NULL"), index=True)
    establishment = db.Column(db.Integer)  # approved number of posts; NULL = not set
    description = db.Column(db.String(1000))
    status = db.Column(db.String(20), nullable=False, default="active")

    department = db.relationship("Department")
    grade = db.relationship("JobGrade")

    __table_args__ = (
        db.UniqueConstraint("organization_id", "department_id", "title", name="uq_positions_org_dept_title"),
        db.CheckConstraint("status IN ('active', 'archived')", name="status_valid"),
        db.CheckConstraint("establishment IS NULL OR establishment >= 0", name="establishment_valid"),
    )

    @property
    def label(self):
        return f"{self.title} — {self.department.name}" if self.department else self.title


# ---------------------------------------------------------------- employees
class Employee(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "employees"

    id = db.Column(db.Integer, primary_key=True)
    employee_number = db.Column(db.String(30), nullable=False)

    # Personal
    title = db.Column(db.String(20))
    first_name = db.Column(db.String(80), nullable=False)
    middle_name = db.Column(db.String(80))
    last_name = db.Column(db.String(80), nullable=False)
    gender = db.Column(db.String(20))
    date_of_birth = db.Column(db.Date)
    marital_status = db.Column(db.String(20))
    nationality = db.Column(db.String(60), default="Ghanaian")

    # Contact
    email = db.Column(db.String(255))
    phone = db.Column(db.String(40))
    alt_phone = db.Column(db.String(40))
    residential_address = db.Column(db.String(500))
    digital_address = db.Column(db.String(20))  # GhanaPost GPS, e.g. AK-039-5028
    emergency_contact_name = db.Column(db.String(160))
    emergency_contact_relationship = db.Column(db.String(60))
    emergency_contact_phone = db.Column(db.String(40))

    # Restricted (encrypted at rest; employees.sensitive permission)
    ghana_card_number = db.Column(EncryptedString)
    ghana_card_hash = db.Column(db.String(64))
    ssnit_number = db.Column(EncryptedString)
    tin = db.Column(EncryptedString)
    bank_name = db.Column(db.String(120))
    bank_branch = db.Column(db.String(120))
    bank_account_number = db.Column(EncryptedString)
    basic_salary = db.Column(EncryptedString)  # decimal string, e.g. "4500.00"
    salary_currency = db.Column(db.String(3))

    # Payroll (Stage 8)
    tax_resident = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    ssnit_exempt = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    annual_tax_relief = db.Column(db.Numeric(12, 2))  # personal reliefs granted by GRA for the year
    payment_method = db.Column(db.String(20), nullable=False, default="bank", server_default="bank")
    mobile_money_network = db.Column(db.String(20))
    mobile_money_number = db.Column(EncryptedString)

    # Employment
    department_id = db.Column(db.Integer, db.ForeignKey("departments.id", ondelete="RESTRICT"), index=True)
    position_id = db.Column(db.Integer, db.ForeignKey("positions.id", ondelete="RESTRICT"), index=True)
    supervisor_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="SET NULL"), index=True)
    employment_type = db.Column(db.String(30), nullable=False, default="permanent")
    employment_status = db.Column(db.String(20), nullable=False, default="active", index=True)
    hire_date = db.Column(db.Date, nullable=False)
    probation_end_date = db.Column(db.Date)
    exit_date = db.Column(db.Date)
    exit_reason = db.Column(db.String(500))

    biometric_id = db.Column(db.String(40))  # enrolment number on time clocks (Stage 6)

    photo_file_id = db.Column(db.Integer, db.ForeignKey("stored_files.id", ondelete="SET NULL"))
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), unique=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    department = db.relationship("Department", foreign_keys=[department_id])
    position = db.relationship("Position")
    supervisor = db.relationship("Employee", remote_side=[id], foreign_keys=[supervisor_id])
    user = db.relationship("User", foreign_keys=[user_id])

    __table_args__ = (
        db.UniqueConstraint("organization_id", "employee_number", name="uq_employees_org_number"),
        db.UniqueConstraint("organization_id", "ghana_card_hash", name="uq_employees_org_ghana_card"),
        db.UniqueConstraint("organization_id", "biometric_id", name="uq_employees_org_biometric_id"),
        db.Index("ix_employees_org_last_name", "organization_id", "last_name"),
        db.CheckConstraint(f"employment_status IN {_in(dict(EMPLOYMENT_STATUSES))}", name="status_valid"),
        db.CheckConstraint(f"employment_type IN {_in(dict(EMPLOYMENT_TYPES))}", name="type_valid"),
    )

    @property
    def full_name(self):
        return " ".join(p for p in (self.first_name, self.middle_name, self.last_name) if p)

    @property
    def salary_band_status(self):
        """'below' / 'above' / None compared with the position's grade band (restricted data)."""
        from decimal import Decimal
        g = self.position.grade if self.position else None
        if not g or not self.basic_salary:
            return None
        sal = Decimal(self.basic_salary)
        if g.min_salary is not None and sal < g.min_salary:
            return "below"
        if g.max_salary is not None and sal > g.max_salary:
            return "above"
        return None

    @property
    def display_name(self):
        return f"{self.first_name} {self.last_name}"

    @property
    def initials(self):
        return f"{(self.first_name or '?')[0]}{(self.last_name or '')[:1]}".upper()

    @property
    def is_current(self):
        return self.employment_status in CURRENT_STATUSES

    @property
    def age(self):
        if not self.date_of_birth:
            return None
        t = date.today()
        dob = self.date_of_birth
        return t.year - dob.year - ((t.month, t.day) < (dob.month, dob.day))

    @property
    def years_of_service(self):
        end = self.exit_date or date.today()
        return round((end - self.hire_date).days / 365.25, 1) if self.hire_date else None

    @property
    def probation_due(self):
        return (self.employment_status == "probation" and self.probation_end_date is not None
                and self.probation_end_date <= date.today() + timedelta(days=14))

    def label(self, field):
        return LABELS.get(field, {}).get(getattr(self, field), getattr(self, field))


class EmployeeMovement(TenantScopedMixin, db.Model):
    """Employment history: every hire, promotion, transfer and status change."""

    __tablename__ = "employee_movements"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    movement_type = db.Column(db.String(30), nullable=False)
    effective_date = db.Column(db.Date, nullable=False)
    from_department_id = db.Column(db.Integer, db.ForeignKey("departments.id", ondelete="SET NULL"))
    to_department_id = db.Column(db.Integer, db.ForeignKey("departments.id", ondelete="SET NULL"))
    from_position_id = db.Column(db.Integer, db.ForeignKey("positions.id", ondelete="SET NULL"))
    to_position_id = db.Column(db.Integer, db.ForeignKey("positions.id", ondelete="SET NULL"))
    from_status = db.Column(db.String(20))
    to_status = db.Column(db.String(20))
    from_salary = db.Column(EncryptedString)
    to_salary = db.Column(EncryptedString)
    notes = db.Column(db.String(1000))
    recorded_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    employee = db.relationship("Employee", backref=db.backref("movements", order_by="desc(EmployeeMovement.effective_date), desc(EmployeeMovement.id)", lazy="dynamic"))
    from_department = db.relationship("Department", foreign_keys=[from_department_id])
    to_department = db.relationship("Department", foreign_keys=[to_department_id])
    from_position = db.relationship("Position", foreign_keys=[from_position_id])
    to_position = db.relationship("Position", foreign_keys=[to_position_id])
    recorded_by = db.relationship("User")

    @property
    def type_label(self):
        return MOVEMENT_TYPES.get(self.movement_type, self.movement_type)


class EmploymentContract(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "employment_contracts"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    contract_type = db.Column(db.String(30), nullable=False)
    reference = db.Column(db.String(60))
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date)
    status = db.Column(db.String(20), nullable=False, default="active")
    document_id = db.Column(db.Integer, db.ForeignKey("employee_documents.id", ondelete="SET NULL"))
    notes = db.Column(db.String(1000))
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    employee = db.relationship("Employee", backref=db.backref("contracts", order_by="desc(EmploymentContract.start_date)", lazy="dynamic"))
    document = db.relationship("EmployeeDocument")

    __table_args__ = (db.CheckConstraint(f"status IN {_in(CONTRACT_STATUSES)}", name="status_valid"),)

    @property
    def effective_status(self):
        if self.status == "active" and self.end_date and self.end_date < date.today():
            return "expired"
        return self.status

    @property
    def expiring_soon(self):
        return (self.effective_status == "active" and self.end_date is not None
                and self.end_date <= date.today() + timedelta(days=30))

    @property
    def type_label(self):
        return LABELS["contract_type"].get(self.contract_type, self.contract_type)


class EmployeeDocument(TenantScopedMixin, db.Model):
    __tablename__ = "employee_documents"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    category = db.Column(db.String(30), nullable=False)
    title = db.Column(db.String(160), nullable=False)
    file_id = db.Column(db.Integer, db.ForeignKey("stored_files.id", ondelete="RESTRICT"), nullable=False)
    expiry_date = db.Column(db.Date)
    confidential = db.Column(db.Boolean, nullable=False, default=False)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    # Self-service (Stage 9)
    shared_with_employee = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    submitted_by_employee = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    review_status = db.Column(db.String(20), nullable=False, default="approved", server_default="approved")
    review_note = db.Column(db.String(500))
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    reviewed_at = db.Column(db.DateTime(timezone=True))

    employee = db.relationship("Employee", backref=db.backref("documents", order_by="desc(EmployeeDocument.created_at)", lazy="dynamic"))
    file = db.relationship("StoredFile")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id])

    __table_args__ = (
        db.CheckConstraint("review_status IN ('approved', 'pending', 'rejected')", name="review_status_valid"),
    )

    @property
    def visible_to_employee(self):
        """Employees see their own uploads and documents HR shared with them (never confidential ones)."""
        return self.submitted_by_employee or (self.shared_with_employee and not self.confidential)

    @property
    def category_label(self):
        return LABELS["document_category"].get(self.category, self.category)

    @property
    def is_expired(self):
        return self.expiry_date is not None and self.expiry_date < date.today()
