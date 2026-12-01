"""WTForms definitions (server-side validation for every input)."""
from zoneinfo import available_timezones

from flask_wtf import FlaskForm
from flask_wtf.file import FileAllowed, FileField
from wtforms.fields.choices import SelectChoice
from wtforms import BooleanField, EmailField, PasswordField, RadioField, SelectField, StringField, TextAreaField
from wtforms.validators import URL, DataRequired, Email, EqualTo, Length, Optional, Regexp, ValidationError

from app.models.organization import ORG_TYPES, SIZE_BANDS

# Country → (name, currency, default timezone). Ghana first; others ready for expansion.
COUNTRIES = {
    "GH": ("Ghana", "GHS", "Africa/Accra"),
    "NG": ("Nigeria", "NGN", "Africa/Lagos"),
    "KE": ("Kenya", "KES", "Africa/Nairobi"),
    "ZA": ("South Africa", "ZAR", "Africa/Johannesburg"),
    "SL": ("Sierra Leone", "SLE", "Africa/Freetown"),
    "LR": ("Liberia", "LRD", "Africa/Monrovia"),
    "GM": ("The Gambia", "GMD", "Africa/Banjul"),
    "TG": ("Togo", "XOF", "Africa/Lome"),
    "CI": ("Côte d'Ivoire", "XOF", "Africa/Abidjan"),
    "RW": ("Rwanda", "RWF", "Africa/Kigali"),
    "UG": ("Uganda", "UGX", "Africa/Kampala"),
    "TZ": ("Tanzania", "TZS", "Africa/Dar_es_Salaam"),
    "GB": ("United Kingdom", "GBP", "Europe/London"),
    "US": ("United States", "USD", "America/New_York"),
    "CA": ("Canada", "CAD", "America/Toronto"),
    "AE": ("United Arab Emirates", "AED", "Asia/Dubai"),
}
CURRENCIES = sorted({c[1] for c in COUNTRIES.values()} | {"EUR"})
TIMEZONES = sorted(tz for tz in available_timezones() if "/" in tz and not tz.startswith(("Etc/", "SystemV/", "posix/", "right/")))

PHONE_RE = r"^[0-9+()\-\s]{7,20}$"


def opts(pairs):
    """(value, label) pairs -> WTForms SelectChoice objects (tuple choices are deprecated)."""
    return [SelectChoice(str(v), str(l)) for v, l in pairs]


class StrongPassword:
    def __call__(self, form, field):
        from app.services.accounts import password_problems
        email = form.email.data if hasattr(form, "email") and form.email.data else ""
        problems = password_problems(field.data or "", email)
        if problems:
            raise ValidationError(" ".join(problems))


class RegisterForm(FlaskForm):
    full_name = StringField("Full name", validators=[DataRequired(), Length(2, 160)])
    email = EmailField("Work email", validators=[DataRequired(), Email(), Length(max=255)])
    password = PasswordField("Password", validators=[DataRequired(), StrongPassword()])
    confirm = PasswordField("Confirm password", validators=[DataRequired(), EqualTo("password", "Passwords must match.")])
    accept_terms = BooleanField("I agree to the Terms of Service and Privacy Policy",
                                validators=[DataRequired("You must accept the terms to continue.")])


class LoginForm(FlaskForm):
    email = EmailField("Email", validators=[DataRequired(), Email(), Length(max=255)])
    password = PasswordField("Password", validators=[DataRequired(), Length(max=200)])
    remember = BooleanField("Keep me signed in on this device")


class OrganizationForm(FlaskForm):
    name = StringField("Organization name", validators=[DataRequired(), Length(2, 160)])
    org_type = RadioField("Organization type", choices=opts((k, v) for k, v, _ in ORG_TYPES), default="company",
                          validators=[DataRequired()])
    country_code = SelectField("Country", choices=opts((k, v[0]) for k, v in COUNTRIES.items()), default="GH")
    currency = SelectField("Currency", choices=opts((c, c) for c in CURRENCIES), default="GHS")
    timezone = SelectField("Time zone", choices=opts((t, t.replace("_", " ")) for t in TIMEZONES), default="Africa/Accra")
    size_band = SelectField("Number of employees", choices=opts([("", "Select…")] + SIZE_BANDS), validators=[Optional()])
    industry = StringField("Industry / sector", validators=[Optional(), Length(max=120)])
    phone = StringField("Phone number", validators=[Optional(), Regexp(PHONE_RE, message="Enter a valid phone number.")])


class OrganizationSettingsForm(OrganizationForm):
    email = EmailField("Organization email", validators=[Optional(), Email(), Length(max=255)])
    website = StringField("Website", validators=[Optional(), URL(require_tld=True, message="Enter a full URL, e.g. https://example.com"), Length(max=255)])
    address = TextAreaField("Address", validators=[Optional(), Length(max=500)])


class BrandingForm(FlaskForm):
    logo = FileField("Logo", validators=[FileAllowed(["png", "jpg", "jpeg", "webp"], "PNG, JPEG or WebP only.")])
    brand_color = StringField("Brand colour", validators=[Optional(), Regexp(r"^#[0-9a-fA-F]{6}$", message="Use a hex colour like #0B1F3A.")])


class InviteForm(FlaskForm):
    full_name = StringField("Full name", validators=[Optional(), Length(max=160)])
    email = EmailField("Email address", validators=[DataRequired(), Email(), Length(max=255)])
    role = SelectField("Role", validators=[DataRequired()])


class RoleForm(FlaskForm):
    role = SelectField("Role", validators=[DataRequired()])


class AcceptInviteForm(FlaskForm):
    full_name = StringField("Full name", validators=[DataRequired(), Length(2, 160)])
    password = PasswordField("Create password", validators=[DataRequired(), StrongPassword()])
    confirm = PasswordField("Confirm password", validators=[DataRequired(), EqualTo("password", "Passwords must match.")])


class ProfileForm(FlaskForm):
    full_name = StringField("Full name", validators=[DataRequired(), Length(2, 160)])
    job_title = StringField("Job title", validators=[Optional(), Length(max=120)])
    phone = StringField("Phone", validators=[Optional(), Regexp(PHONE_RE, message="Enter a valid phone number.")])


class PasswordChangeForm(FlaskForm):
    current_password = PasswordField("Current password", validators=[DataRequired()])
    password = PasswordField("New password", validators=[DataRequired(), StrongPassword()])
    confirm = PasswordField("Confirm new password", validators=[DataRequired(), EqualTo("password", "Passwords must match.")])


class SuspendForm(FlaskForm):
    reason = TextAreaField("Reason", validators=[DataRequired(), Length(5, 500)])


class EmptyForm(FlaskForm):
    """CSRF-only form for POST buttons (deactivate, revoke, logout…)."""


# ====================================================================== Stage 4
from wtforms import DateField, DecimalField, IntegerField  # noqa: E402
from wtforms.validators import NumberRange  # noqa: E402

from app.models.employee import (CONTRACT_TYPES, DOCUMENT_CATEGORIES, EMPLOYMENT_TYPES, GENDERS,  # noqa: E402
                                 MARITAL_STATUSES)

TITLES = ["", "Mr", "Mrs", "Ms", "Miss", "Dr", "Prof", "Rev", "Hon", "Nana", "Togbe"]


def _opt(pairs, blank="Select…"):
    return opts([("", blank)] + list(pairs))


class EmployeeForm(FlaskForm):
    employee_number = StringField("Employee number", validators=[Optional(), Length(max=30)])
    title = SelectField("Title", choices=opts((t, t or "—") for t in TITLES), validators=[Optional()])
    first_name = StringField("First name", validators=[DataRequired(), Length(max=80)])
    middle_name = StringField("Middle name", validators=[Optional(), Length(max=80)])
    last_name = StringField("Last name", validators=[DataRequired(), Length(max=80)])
    gender = SelectField("Gender", choices=_opt(GENDERS), validators=[Optional()])
    date_of_birth = DateField("Date of birth", validators=[Optional()])
    marital_status = SelectField("Marital status", choices=_opt(MARITAL_STATUSES), validators=[Optional()])
    nationality = StringField("Nationality", default="Ghanaian", validators=[Optional(), Length(max=60)])

    email = EmailField("Email", validators=[Optional(), Email(), Length(max=255)])
    phone = StringField("Phone", validators=[Optional(), Regexp(PHONE_RE, message="Enter a valid phone number.")])
    alt_phone = StringField("Alternative phone", validators=[Optional(), Regexp(PHONE_RE, message="Enter a valid phone number.")])
    residential_address = TextAreaField("Residential address", validators=[Optional(), Length(max=500)])
    digital_address = StringField("GhanaPost digital address", validators=[Optional(), Length(max=20)])
    emergency_contact_name = StringField("Emergency contact name", validators=[Optional(), Length(max=160)])
    emergency_contact_relationship = StringField("Relationship", validators=[Optional(), Length(max=60)])
    emergency_contact_phone = StringField("Emergency contact phone", validators=[Optional(), Regexp(PHONE_RE, message="Enter a valid phone number.")])

    department_id = SelectField("Department", validators=[Optional()])
    position_id = SelectField("Position / job title", validators=[Optional()])
    supervisor_id = SelectField("Supervisor", validators=[Optional()])
    employment_type = SelectField("Employment type", choices=opts(EMPLOYMENT_TYPES), default="permanent")
    hire_date = DateField("Employment date", validators=[DataRequired()])
    probation_end_date = DateField("Probation ends", validators=[Optional()])
    biometric_id = StringField("Time-clock ID", validators=[Optional(), Length(max=40), Regexp(r"^[A-Za-z0-9_-]+$", message="Letters, numbers, - and _ only.")])

    # Restricted — removed from the form for users without employees.sensitive
    ghana_card_number = StringField("Ghana Card number", validators=[Optional(), Length(max=20)])
    ssnit_number = StringField("SSNIT number", validators=[Optional(), Length(max=20)])
    tin = StringField("TIN", validators=[Optional(), Length(max=20)])
    bank_name = StringField("Bank", validators=[Optional(), Length(max=120)])
    bank_branch = StringField("Branch", validators=[Optional(), Length(max=120)])
    bank_account_number = StringField("Account number", validators=[Optional(), Length(max=30)])
    basic_salary = DecimalField("Basic salary (monthly)", places=2, validators=[Optional()])
    salary_currency = SelectField("Currency", choices=opts((c, c) for c in CURRENCIES), validators=[Optional()])

    SENSITIVE = ("ghana_card_number", "ssnit_number", "tin", "bank_name", "bank_branch", "bank_account_number",
                 "basic_salary", "salary_currency")

    def set_choices(self, departments, positions, supervisors):
        self.department_id.choices = _opt(((d.id, d.name) for d in departments), "No department")
        self.position_id.choices = _opt(((p.id, p.label) for p in positions), "No position")
        self.supervisor_id.choices = _opt(((e.id, f"{e.full_name} ({e.employee_number})") for e in supervisors), "No supervisor")

    def strip_sensitive(self):
        for f in self.SENSITIVE:
            delattr(self, f)


class PhotoForm(FlaskForm):
    photo = FileField("Passport photograph", validators=[DataRequired("Choose a photo."), FileAllowed(["png", "jpg", "jpeg", "webp"], "PNG, JPEG or WebP only.")])


class DocumentForm(FlaskForm):
    file = FileField("File", validators=[DataRequired("Choose a file.")])
    category = SelectField("Category", choices=opts(DOCUMENT_CATEGORIES), default="other")
    title = StringField("Title", validators=[DataRequired(), Length(max=160)])
    expiry_date = DateField("Expiry date", validators=[Optional()])
    confidential = BooleanField("Confidential (visible only to users with restricted-data access)")
    shared_with_employee = BooleanField("Employee can see it in self-service", default=True)


class ContractForm(FlaskForm):
    contract_type = SelectField("Contract type", choices=opts(CONTRACT_TYPES))
    reference = StringField("Reference", validators=[Optional(), Length(max=60)])
    start_date = DateField("Start date", validators=[DataRequired()])
    end_date = DateField("End date", validators=[Optional()])
    document_id = SelectField("Signed copy", validators=[Optional()])
    notes = TextAreaField("Notes", validators=[Optional(), Length(max=1000)])


class PromotionForm(FlaskForm):
    position_id = SelectField("New position", validators=[DataRequired()])
    department_id = SelectField("Department (if changing)", validators=[Optional()])
    effective_date = DateField("Effective date", validators=[DataRequired()])
    new_salary = DecimalField("New basic salary", places=2, validators=[Optional()])
    notes = TextAreaField("Notes", validators=[Optional(), Length(max=1000)])


class TransferForm(FlaskForm):
    department_id = SelectField("New department", validators=[DataRequired()])
    position_id = SelectField("New position (optional)", validators=[Optional()])
    supervisor_id = SelectField("New supervisor", validators=[Optional()])
    effective_date = DateField("Effective date", validators=[DataRequired()])
    notes = TextAreaField("Notes", validators=[Optional(), Length(max=1000)])


STATUS_ACTIONS = [
    ("confirmation", "Confirm appointment (end probation)"), ("suspension", "Suspend"),
    ("reinstatement", "Reinstate"), ("resignation", "Resignation"), ("termination", "Termination"),
    ("retirement", "Retirement"), ("deceased", "Deceased"),
]


class StatusForm(FlaskForm):
    action = SelectField("Change", choices=opts(STATUS_ACTIONS))
    effective_date = DateField("Effective date", validators=[DataRequired()])
    reason = TextAreaField("Reason / notes", validators=[Optional(), Length(max=500)])


class EmployeeInviteForm(FlaskForm):
    email = EmailField("Login email", validators=[DataRequired(), Email(), Length(max=255)])
    role = SelectField("Role", validators=[DataRequired()])


class DepartmentForm(FlaskForm):
    name = StringField("Department name", validators=[DataRequired(), Length(max=120)])
    code = StringField("Code", validators=[Optional(), Length(max=20), Regexp(r"^[A-Za-z0-9_-]+$", message="Letters, numbers, - and _ only.")])
    parent_id = SelectField("Parent department", validators=[Optional()])
    head_employee_id = SelectField("Department head", validators=[Optional()])
    description = TextAreaField("Description", validators=[Optional(), Length(max=500)])


class PositionForm(FlaskForm):
    title = StringField("Position title", validators=[DataRequired(), Length(max=120)])
    department_id = SelectField("Department", validators=[Optional()])
    grade_id = SelectField("Job grade", validators=[Optional()])
    establishment = IntegerField("Approved posts (establishment)", validators=[Optional(), NumberRange(0, 100000)])
    description = TextAreaField("Description / responsibilities", validators=[Optional(), Length(max=1000)])


class JobGradeForm(FlaskForm):
    code = StringField("Grade code", validators=[DataRequired(), Length(max=20)])
    name = StringField("Grade name", validators=[DataRequired(), Length(max=80)])
    level = IntegerField("Seniority level", default=1, validators=[DataRequired(), NumberRange(0, 999)])
    min_salary = DecimalField("Minimum basic salary", places=2, validators=[Optional(), NumberRange(0)])
    max_salary = DecimalField("Maximum basic salary", places=2, validators=[Optional(), NumberRange(0)])
    description = TextAreaField("Description", validators=[Optional(), Length(max=500)])

    def validate_max_salary(self, field):
        if field.data is not None and self.min_salary.data is not None and field.data < self.min_salary.data:
            raise ValidationError("Maximum must be greater than or equal to the minimum.")


class BulkAllocationForm(FlaskForm):
    department_id = SelectField("Move to department", validators=[Optional()])
    supervisor_id = SelectField("Set supervisor", validators=[Optional()])
    effective_date = DateField("Effective date", validators=[DataRequired()])
    notes = StringField("Notes", validators=[Optional(), Length(max=500)])


class NumberingForm(FlaskForm):
    employee_number_prefix = StringField("Employee number prefix", validators=[
        Optional(), Length(1, 8), Regexp(r"^[A-Za-z0-9]+$", message="Letters and numbers only.")])


# ====================================================================== Stage 6
from wtforms import SelectMultipleField, TimeField, widgets  # noqa: E402

from app.models.attendance import DEVICE_VENDORS, WEEKDAYS  # noqa: E402


class MultiCheckboxField(SelectMultipleField):
    widget = widgets.ListWidget(prefix_label=False)
    option_widget = widgets.CheckboxInput()


class AttendanceTimesForm(FlaskForm):
    work_date = DateField("Date", validators=[DataRequired()])
    clock_in = TimeField("Clock in", validators=[Optional()])
    clock_out = TimeField("Clock out", validators=[Optional()])
    notes = StringField("Notes", validators=[Optional(), Length(max=500)])


class CorrectionForm(FlaskForm):
    work_date = DateField("Date", validators=[DataRequired()])
    clock_in = TimeField("Correct clock-in", validators=[Optional()])
    clock_out = TimeField("Correct clock-out", validators=[Optional()])
    reason = TextAreaField("Reason", validators=[DataRequired(), Length(5, 500)])


class ReviewForm(FlaskForm):
    note = StringField("Note (optional)", validators=[Optional(), Length(max=500)])


class ScheduleForm(FlaskForm):
    name = StringField("Schedule name", validators=[DataRequired(), Length(max=80)])
    start_time = TimeField("Start time", validators=[DataRequired()])
    end_time = TimeField("End time", validators=[DataRequired()])
    break_minutes = IntegerField("Unpaid break (minutes)", default=60, validators=[DataRequired(), NumberRange(0, 600)])
    working_days = MultiCheckboxField("Working days", choices=opts(WEEKDAYS), default=["0", "1", "2", "3", "4"])
    late_grace_minutes = IntegerField("Late after (grace minutes)", default=10, validators=[DataRequired(), NumberRange(0, 240)])
    early_grace_minutes = IntegerField("Early departure grace (minutes)", default=10, validators=[DataRequired(), NumberRange(0, 240)])
    overtime_threshold_minutes = IntegerField("Count overtime from (minutes)", default=30, validators=[DataRequired(), NumberRange(0, 600)])
    is_default = BooleanField("Default schedule for employees without an assignment")

    def validate_working_days(self, field):
        if not field.data:
            raise ValidationError("Choose at least one working day.")


class AssignScheduleForm(FlaskForm):
    schedule_id = SelectField("Schedule", validators=[DataRequired()])
    department_id = SelectField("Everyone in department", validators=[Optional()])
    employee_id = SelectField("Or one employee", validators=[Optional()])
    start_date = DateField("From", validators=[DataRequired()])
    end_date = DateField("Until (optional)", validators=[Optional()])


class HolidayForm(FlaskForm):
    date = DateField("Date", validators=[DataRequired()])
    name = StringField("Name", validators=[DataRequired(), Length(max=120)])
    kind = SelectField("Type", choices=opts([("statutory", "Statutory public holiday"), ("organization", "Organization day off")]),
                       default="statutory")


class LoadHolidaysForm(FlaskForm):
    year = IntegerField("Year", validators=[DataRequired(), NumberRange(2020, 2100)])


class DeviceForm(FlaskForm):
    name = StringField("Device name", validators=[DataRequired(), Length(max=80)])
    vendor = SelectField("Connection type", choices=opts(DEVICE_VENDORS))
    serial_number = StringField("Serial number (SN)", validators=[Optional(), Length(max=64),
                                                                   Regexp(r"^[A-Za-z0-9_-]+$", message="Letters, numbers, - and _ only.")])
    location = StringField("Location", validators=[Optional(), Length(max=120)])
    allowed_ips = StringField("Allowed IP addresses (optional)", validators=[Optional(), Length(max=255)])

    def validate(self, extra_validators=None):
        ok = super().validate(extra_validators)
        # Form-level check: Optional() on the field would otherwise skip an empty value
        if self.vendor.data == "zkteco_adms" and not (self.serial_number.data or "").strip():
            self.serial_number.errors = list(self.serial_number.errors) + [
                "The serial number is required for ADMS push devices."]
            return False
        return ok


class PunchImportForm(FlaskForm):
    file = FileField("Attendance log (CSV)", validators=[DataRequired("Choose a file."), FileAllowed(["csv", "txt"], "CSV files only.")])
    device_id = SelectField("Device (optional)", validators=[Optional()])


# ====================================================================== Stage 7
from app.models.leave import ACCRUALS, GENDER_RULES, LEAVE_UNITS  # noqa: E402


class LeaveRequestForm(FlaskForm):
    leave_type_id = SelectField("Leave type", validators=[DataRequired()])
    start_date = DateField("First day", validators=[DataRequired()])
    end_date = DateField("Last day", validators=[DataRequired()])
    reason = TextAreaField("Reason / notes", validators=[Optional(), Length(max=500)])
    relief_employee_id = SelectField("Colleague covering (optional)", validators=[Optional()])
    contact_during_leave = StringField("Contact while away (optional)", validators=[Optional(), Length(max=120)])
    attachment = FileField("Supporting document", validators=[FileAllowed(["pdf", "png", "jpg", "jpeg", "webp", "docx"],
                                                                           "PDF, image or Word document only.")])


class HRLeaveRecordForm(LeaveRequestForm):
    employee_id = SelectField("Employee", validators=[DataRequired()])


class LeaveDecisionForm(FlaskForm):
    note = StringField("Note", validators=[Optional(), Length(max=500)])


class LeaveCancelForm(FlaskForm):
    reason = StringField("Reason", validators=[Optional(), Length(max=255)])


class LeaveTypeForm(FlaskForm):
    name = StringField("Name", validators=[DataRequired(), Length(max=80)])
    code = StringField("Code", validators=[DataRequired(), Length(max=20), Regexp(r"^[A-Za-z0-9_-]+$", message="Letters, numbers, - and _ only.")])
    color = StringField("Colour", default="#2563eb", validators=[DataRequired(), Regexp(r"^#[0-9a-fA-F]{6}$", message="Use a hex colour like #2563eb.")])
    unit = SelectField("Counted in", choices=opts(LEAVE_UNITS))
    paid = BooleanField("Paid leave", default=True)
    accrual = SelectField("Entitlement", choices=opts(ACCRUALS))
    annual_entitlement = DecimalField("Days per year", places=1, validators=[Optional(), NumberRange(0, 366)])
    max_days_per_request = DecimalField("Maximum days per request", places=1, validators=[Optional(), NumberRange(0.5, 366)])
    max_carry_over = DecimalField("Maximum carry-over to next year", places=1, default=0, validators=[Optional(), NumberRange(0, 366)])
    eligible_after_months = IntegerField("Available after (months of service)", default=0, validators=[Optional(), NumberRange(0, 120)])
    gender = SelectField("Available to", choices=opts(GENDER_RULES))
    min_notice_days = IntegerField("Minimum notice (days)", default=0, validators=[Optional(), NumberRange(0, 365)])
    requires_attachment = BooleanField("Supporting document required")
    requires_hr_approval = BooleanField("HR approval required after the line manager")
    allow_negative = BooleanField("Allow requests beyond the available balance")
    description = TextAreaField("Description shown to employees", validators=[Optional(), Length(max=500)])

    def validate(self, extra_validators=None):
        ok = super().validate(extra_validators)
        if self.accrual.data in ("upfront", "monthly") and self.annual_entitlement.data is None:
            self.annual_entitlement.errors = list(self.annual_entitlement.errors) + ["Enter the yearly entitlement."]
            return False
        if self.accrual.data == "per_request" and self.max_days_per_request.data is None:
            self.max_days_per_request.errors = list(self.max_days_per_request.errors) + [
                "Enter the maximum days per request."]
            return False
        return ok


class LeaveAdjustmentForm(FlaskForm):
    leave_type_id = SelectField("Leave type", validators=[DataRequired()])
    year = IntegerField("Year", validators=[DataRequired(), NumberRange(2000, 2100)])
    days = DecimalField("Days (+ add, − deduct)", places=1, validators=[DataRequired(message="Enter a number of days.")])
    kind = SelectField("Kind", choices=opts([("adjustment", "Correction"), ("opening", "Opening balance (migration)")]))
    reason = StringField("Reason", validators=[DataRequired(), Length(3, 255)])


class CarryOverForm(FlaskForm):
    year = IntegerField("Close year", validators=[DataRequired(), NumberRange(2000, 2100)])


# ---------------------------------------------------------------- Stage 8: payroll
from app.models.payroll import CALC_METHODS, COMPONENT_KINDS, MOMO_NETWORKS, PAYMENT_METHODS, PRORATION, SPECIALS  # noqa: E402,E501

MONTHS = [(i, date_names) for i, date_names in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
     "November", "December"], start=1)]
_MONEY = "Enter a valid amount."


class PayrollRunForm(FlaskForm):
    month = SelectField("Month", choices=opts(MONTHS))
    year = IntegerField("Year", validators=[DataRequired(), NumberRange(2000, 2100)])
    pay_date = DateField("Pay date", validators=[Optional()])
    notes = StringField("Notes", validators=[Optional(), Length(max=500)])


class PayComponentForm(FlaskForm):
    name = StringField("Name", validators=[DataRequired(), Length(max=80)])
    code = StringField("Code", validators=[DataRequired(), Length(max=20),
                                           Regexp(r"^[A-Za-z0-9_-]+$", message="Letters, numbers, - and _ only.")])
    kind = SelectField("Type", choices=opts(COMPONENT_KINDS))
    special = SelectField("Special tax treatment", choices=opts(SPECIALS))
    taxable = BooleanField("Taxable (earnings only)", default=True)
    calc = SelectField("Calculated as", choices=opts(CALC_METHODS))
    default_value = DecimalField("Default value", places=2, validators=[Optional(), NumberRange(0)])
    description = StringField("Description", validators=[Optional(), Length(max=300)])
    sort_order = IntegerField("Order", default=100, validators=[Optional(), NumberRange(0, 10000)])


class PayItemForm(FlaskForm):
    component_id = SelectField("Component", validators=[DataRequired()])
    value = StringField("Amount (or % of basic)", validators=[DataRequired(message=_MONEY), Length(max=20)])
    effective_from = DateField("Effective from", validators=[DataRequired()])
    note = StringField("Note", validators=[Optional(), Length(max=255)])


class EndPayItemForm(FlaskForm):
    end_date = DateField("End on", validators=[DataRequired()])


class TaxSettingsForm(FlaskForm):
    tax_resident = BooleanField("Resident for tax purposes")
    ssnit_exempt = BooleanField("Exempt from SSNIT")
    annual_tax_relief = StringField("Personal reliefs granted by GRA (per year)", validators=[Optional(), Length(max=20)])
    payment_method = SelectField("Paid by", choices=opts(PAYMENT_METHODS))
    mobile_money_network = SelectField("Mobile money network", choices=opts([("", "—")] + MOMO_NETWORKS))
    mobile_money_number = StringField("Mobile money number", validators=[Optional(), Length(max=20),
                                      Regexp(r"^\+?[0-9 ]{9,16}$", message="Enter a valid phone number.")])


class PayrollInputForm(FlaskForm):
    employee_id = SelectField("Employee", validators=[DataRequired()])
    component_id = SelectField("Component", validators=[DataRequired()])
    amount = StringField("Amount", validators=[DataRequired(message=_MONEY), Length(max=20)])
    note = StringField("Note", validators=[Optional(), Length(max=255)])


class PayrollImportForm(FlaskForm):
    file = FileField("CSV file", validators=[DataRequired(), FileAllowed(["csv", "txt"], "Upload a .csv file.")])


class PayrollNoteForm(FlaskForm):
    note = TextAreaField("Note", validators=[DataRequired(), Length(3, 500)])


class PayrollSettingsForm(FlaskForm):
    pay_day = IntegerField("Usual pay day", validators=[DataRequired(), NumberRange(1, 31)])
    proration_basis = SelectField("Pro-rate part months by", choices=opts(PRORATION))
    overtime_multiplier = DecimalField("Overtime rate (× hourly pay)", places=2,
                                       validators=[DataRequired(), NumberRange(1, 5)])
    hours_per_month = DecimalField("Standard hours per month", places=2,
                                   validators=[DataRequired(), NumberRange(1, 400)])
    deduct_absence = BooleanField("Deduct unexplained absences (from attendance)")
    payslip_note = StringField("Note printed on payslips", validators=[Optional(), Length(max=300)])
    email_payslips = BooleanField("E-mail each employee their payslip as a PDF when payroll is approved")
    payslip_password = SelectField("Protect payslip PDFs with", choices=opts([
        ("dob", "Employee's date of birth (DDMMYYYY)"), ("staff_number", "Employee's staff number"),
        ("none", "No password (not recommended)")]))


# ---------------------------------------------------------------- Stage 9: self-service
from app.models.ess import ANNOUNCEMENT_CATEGORIES, REQUEST_KINDS  # noqa: E402


class ProfileChangeForm(FlaskForm):
    """Fields are rendered per section; validation happens in the service so rules live in one place."""
    note = TextAreaField("Note for HR (optional)", validators=[Optional(), Length(max=500)])
    attachment = FileField("Supporting document", validators=[
        Optional(), FileAllowed(["pdf", "png", "jpg", "jpeg", "webp", "doc", "docx"], "Upload a PDF, image or Word file.")])


class HRRequestForm(FlaskForm):
    kind = SelectField("What do you need?", choices=opts((k, v[0]) for k, v in REQUEST_KINDS.items()))
    subject = StringField("Subject", validators=[Optional(), Length(max=160)])
    addressee = TextAreaField("Addressed to", validators=[Optional(), Length(max=300)])
    purpose = StringField("Purpose", validators=[Optional(), Length(max=300)])
    details = TextAreaField("Details", validators=[Optional(), Length(max=4000)])


class IssueLetterForm(FlaskForm):
    signatory_name = StringField("Signed by", validators=[DataRequired(), Length(max=120)])
    signatory_title = StringField("Signatory's title", validators=[DataRequired(), Length(max=120)])
    extra = TextAreaField("Additional paragraph (optional)", validators=[Optional(), Length(max=1500)])


class RequestResponseForm(FlaskForm):
    response = TextAreaField("Response", validators=[Optional(), Length(max=5000)])
    attachment = FileField("Attachment (optional)", validators=[
        Optional(), FileAllowed(["pdf", "png", "jpg", "jpeg", "webp", "doc", "docx"], "Upload a PDF, image or Word file.")])


class DecisionNoteForm(FlaskForm):
    note = TextAreaField("Note", validators=[Optional(), Length(max=500)])


class EmployeeUploadForm(FlaskForm):
    title = StringField("Title", validators=[DataRequired(), Length(max=160)])
    category = SelectField("Category", choices=opts([("certificate", "Certificate / qualification"),
                                                     ("identification", "Identification"), ("cv", "CV / Résumé"),
                                                     ("medical", "Medical"), ("other", "Other")]))
    file = FileField("File", validators=[DataRequired(message="Choose a file."), FileAllowed(
        ["pdf", "png", "jpg", "jpeg", "webp", "doc", "docx"], "Upload a PDF, image or Word file.")])


class AnnouncementForm(FlaskForm):
    title = StringField("Title", validators=[DataRequired(), Length(max=160)])
    body = TextAreaField("Message", validators=[DataRequired(), Length(max=10000)])
    category = SelectField("Category", choices=opts(ANNOUNCEMENT_CATEGORIES))
    department_id = SelectField("Audience", choices=[])
    pinned = BooleanField("Pin to the top")
    requires_ack = BooleanField("Ask everyone to acknowledge they have read it")
    expires_on = DateField("Hide after", validators=[Optional()])


# ---------------------------------------------------------------- Stage 10: recruitment
from wtforms import DateTimeLocalField, SelectMultipleField  # noqa: E402

from app.models.recruitment import INTERVIEW_MODES, RECOMMENDATIONS, REJECTION_REASONS, SOURCES  # noqa: E402

_CV_EXT = ["pdf", "docx"]


class VacancyForm(FlaskForm):
    title = StringField("Job title", validators=[DataRequired(), Length(max=160)])
    position_id = SelectField("Position (from your structure)", validators=[Optional()])
    department_id = SelectField("Department", validators=[Optional()])
    employment_type = SelectField("Employment type", choices=opts(EMPLOYMENT_TYPES))
    location = StringField("Location", validators=[Optional(), Length(max=160)])
    openings = IntegerField("Number of openings", default=1, validators=[DataRequired(), NumberRange(1, 500)])
    description = TextAreaField("About the role", validators=[DataRequired(), Length(max=10000)])
    requirements = TextAreaField("Requirements", validators=[Optional(), Length(max=10000)])
    salary_min = DecimalField("Salary from (monthly)", places=2, validators=[Optional(), NumberRange(0)])
    salary_max = DecimalField("Salary to (monthly)", places=2, validators=[Optional(), NumberRange(0)])
    show_salary = BooleanField("Show the salary range on the careers page")
    closing_date = DateField("Closing date", validators=[Optional()])
    is_public = BooleanField("List on the public careers page", default=True)
    hiring_manager_id = SelectField("Hiring manager", validators=[Optional()])
    criteria = TextAreaField("Interview scoring criteria (one per line)", validators=[Optional(), Length(max=1000)])


class PublicApplicationForm(FlaskForm):
    first_name = StringField("First name", validators=[DataRequired(), Length(max=80)])
    last_name = StringField("Last name", validators=[DataRequired(), Length(max=80)])
    email = StringField("Email", validators=[DataRequired(), Length(max=255)])
    phone = StringField("Phone", validators=[Optional(), Length(max=40)])
    location = StringField("Where are you based?", validators=[Optional(), Length(max=160)])
    cv = FileField("CV", validators=[FileAllowed(_CV_EXT, "Upload a PDF or Word (.docx) file.")])
    cover_letter = TextAreaField("Why are you a good fit? (optional)", validators=[Optional(), Length(max=8000)])
    expected_salary = StringField("Expected monthly salary (optional)", validators=[Optional(), Length(max=60)])
    notice_period = StringField("Notice period (optional)", validators=[Optional(), Length(max=60)])
    source = SelectField("How did you hear about this job?", choices=opts([
        ("careers_page", "Our website"), ("linkedin", "LinkedIn"), ("job_board", "Job board / newspaper"),
        ("referral", "Someone who works here"), ("other", "Other")]))
    consent = BooleanField("I agree that my information may be used to assess this application")
    website = StringField("Leave this empty")  # honeypot


class AddApplicantForm(FlaskForm):
    first_name = StringField("First name", validators=[DataRequired(), Length(max=80)])
    last_name = StringField("Last name", validators=[DataRequired(), Length(max=80)])
    email = StringField("Email", validators=[DataRequired(), Length(max=255)])
    phone = StringField("Phone", validators=[Optional(), Length(max=40)])
    location = StringField("Location", validators=[Optional(), Length(max=160)])
    source = SelectField("Source", choices=opts(SOURCES), default="referral")
    cv = FileField("CV (optional)", validators=[FileAllowed(_CV_EXT, "Upload a PDF or Word (.docx) file.")])
    cover_letter = TextAreaField("Notes from the candidate (optional)", validators=[Optional(), Length(max=8000)])


class StageForm(FlaskForm):
    stage = SelectField("Move to", choices=[])
    reason = SelectField("Reason", choices=_opt(REJECTION_REASONS, "—"), validators=[Optional()])
    note = TextAreaField("Note (optional)", validators=[Optional(), Length(max=2000)])


class NoteForm(FlaskForm):
    note = TextAreaField("Add a note", validators=[DataRequired(), Length(max=4000)])


class InterviewForm(FlaskForm):
    title = StringField("Title", default="First interview", validators=[DataRequired(), Length(max=120)])
    scheduled_at = DateTimeLocalField("Date and time", format="%Y-%m-%dT%H:%M", validators=[DataRequired()])
    duration_minutes = IntegerField("Duration (minutes)", default=45, validators=[DataRequired(), NumberRange(5, 600)])
    mode = SelectField("Format", choices=opts(INTERVIEW_MODES))
    location = StringField("Location or link", validators=[Optional(), Length(max=300)])
    panel = SelectMultipleField("Interviewers", choices=[], validators=[DataRequired(message="Choose at least one interviewer.")])


class ScoreForm(FlaskForm):
    recommendation = SelectField("Recommendation", choices=_opt(RECOMMENDATIONS, "Choose…"))
    comments = TextAreaField("Comments", validators=[Optional(), Length(max=4000)])


class OfferForm(FlaskForm):
    position_id = SelectField("Position", validators=[Optional()])
    department_id = SelectField("Department", validators=[Optional()])
    employment_type = SelectField("Employment type", choices=opts(EMPLOYMENT_TYPES))
    start_date = DateField("Start date", validators=[DataRequired()])
    basic_salary = StringField("Basic salary (monthly)", validators=[DataRequired(), Length(max=20)])
    probation_months = IntegerField("Probation (months)", default=6, validators=[Optional(), NumberRange(0, 24)])
    expires_on = DateField("Candidate must respond by", validators=[DataRequired()])
    extra_terms = TextAreaField("Other terms (optional)", validators=[Optional(), Length(max=3000)])
    signatory_name = StringField("Signed by", validators=[Optional(), Length(max=120)])
    signatory_title = StringField("Signatory's title", validators=[Optional(), Length(max=120)])


class OfferResponseForm(FlaskForm):
    note = TextAreaField("Message (optional)", validators=[Optional(), Length(max=500)])


# ---------------------------------------------------------------- Stage 11: performance
from app.models.performance import DEV_TYPES, RATING_SCALE  # noqa: E402


class AppraisalTemplateForm(FlaskForm):
    name = StringField("Name", validators=[DataRequired(), Length(max=120)])
    description = StringField("Description", validators=[Optional(), Length(max=500)])
    competencies = TextAreaField("Competencies (one per line: Name | description)", validators=[Optional(), Length(max=4000)])
    objectives_weight = IntegerField("Objectives share of the overall score (%)", default=60,
                                     validators=[DataRequired(message="Enter 0 to 100."), NumberRange(0, 100)])
    min_objectives = IntegerField("Minimum objectives", default=3, validators=[Optional(), NumberRange(0, 20)])
    max_objectives = IntegerField("Maximum objectives", default=8, validators=[Optional(), NumberRange(1, 20)])
    self_assessment = BooleanField("Employees complete a self-assessment", default=True)
    second_review = BooleanField("Department head reviews after the line manager", default=True)


class AppraisalCycleForm(FlaskForm):
    name = StringField("Name", validators=[DataRequired(), Length(max=120)])
    template_id = SelectField("Template", validators=[DataRequired()])
    period_start = DateField("Period from", validators=[DataRequired()])
    period_end = DateField("Period to", validators=[DataRequired()])
    objectives_due = DateField("Objectives agreed by", validators=[Optional()])
    self_due = DateField("Self-assessments due", validators=[Optional()])
    review_due = DateField("Manager reviews due", validators=[Optional()])
    department_id = SelectField("Who is included", validators=[Optional()])
    min_service_months = IntegerField("Minimum service at period end (months)", default=3,
                                      validators=[Optional(), NumberRange(0, 24)])


class ObjectiveForm(FlaskForm):
    title = StringField("Objective", validators=[DataRequired(), Length(max=200)])
    measure = StringField("Measure / KPI", validators=[Optional(), Length(max=300)])
    target = StringField("Target", validators=[Optional(), Length(max=200)])
    weight = IntegerField("Weight (%)", default=0, validators=[Optional(), NumberRange(0, 100)])


class DevelopmentForm(FlaskForm):
    need = StringField("Development need", validators=[DataRequired(), Length(max=200)])
    action_type = SelectField("Type", choices=opts(DEV_TYPES))
    action = StringField("Agreed action", validators=[Optional(), Length(max=300)])
    due_date = DateField("By", validators=[Optional()])


class CompleteAppraisalForm(FlaskForm):
    final_rating = SelectField("Final rating", choices=_opt(((v, f"{v} – {l}") for v, l in RATING_SCALE),
                                                            "Use the calculated rating"))
    reason = TextAreaField("Reason for calibration", validators=[Optional(), Length(max=500)])
    comment = TextAreaField("HR comment", validators=[Optional(), Length(max=3000)])


# ---------------------------------------------------------------- Stage 12: training
from app.models.training import CATEGORIES, DELIVERY, PROVIDER_KINDS, SKILL_LEVELS  # noqa: E402


class ProviderForm(FlaskForm):
    name = StringField("Name", validators=[DataRequired(), Length(max=160)])
    kind = SelectField("Type", choices=opts(PROVIDER_KINDS))
    contact_name = StringField("Contact person", validators=[Optional(), Length(max=120)])
    email = StringField("Email", validators=[Optional(), Email(), Length(max=255)])
    phone = StringField("Phone", validators=[Optional(), Length(max=40)])
    website = StringField("Website", validators=[Optional(), Length(max=255), Regexp(r"^https?://[^\s]+$", message="Enter a full address starting with https://")])
    accreditation = StringField("Accreditation", validators=[Optional(), Length(max=200)])
    notes = StringField("Notes", validators=[Optional(), Length(max=500)])


class ProgrammeForm(FlaskForm):
    code = StringField("Code", validators=[DataRequired(), Length(max=20),
                                           Regexp(r"^[A-Za-z0-9_-]+$", message="Letters, numbers, - and _ only.")])
    title = StringField("Title", validators=[DataRequired(), Length(max=200)])
    category = SelectField("Category", choices=opts(CATEGORIES))
    provider_id = SelectField("Provider", validators=[Optional()])
    delivery = SelectField("Delivery", choices=opts(DELIVERY))
    description = TextAreaField("Description", validators=[Optional(), Length(max=5000)])
    duration_hours = DecimalField("Duration (hours)", places=1, validators=[Optional(), NumberRange(0, 2000)])
    cost_per_participant = DecimalField("Cost per participant", places=2, validators=[Optional(), NumberRange(0)])
    issues_certificate = BooleanField("Participants who pass receive a certificate")
    certificate_valid_months = IntegerField("Certificate valid for (months)", validators=[Optional(), NumberRange(1, 120)])
    skills = StringField("Skills developed (comma-separated)", validators=[Optional(), Length(max=600)])
    mandatory = BooleanField("Mandatory / compliance training")


class SessionForm(FlaskForm):
    programme_id = SelectField("Programme", validators=[DataRequired()])
    start_date = DateField("Starts", validators=[DataRequired()])
    end_date = DateField("Ends", validators=[DataRequired()])
    venue = StringField("Venue or link", validators=[Optional(), Length(max=300)])
    trainer = StringField("Trainer / facilitator", validators=[Optional(), Length(max=160)])
    capacity = IntegerField("Places", validators=[Optional(), NumberRange(1, 1000)])
    fixed_cost = DecimalField("Session cost (venue, facilitator…)", places=2, validators=[Optional(), NumberRange(0)])
    open_for_requests = BooleanField("Employees can request a place", default=True)
    notes = StringField("Notes", validators=[Optional(), Length(max=500)])


class NominateForm(FlaskForm):
    employees = SelectMultipleField("Employees", choices=[], validate_choice=False, validators=[DataRequired(message="Choose at least one person.")])
    reason = StringField("Reason (optional)", validators=[Optional(), Length(max=500)])


class CertificateForm(FlaskForm):
    employee_id = SelectField("Employee", validators=[Optional()])
    name = StringField("Certificate", validators=[DataRequired(), Length(max=200)])
    issuer = StringField("Issued by", validators=[Optional(), Length(max=160)])
    number = StringField("Certificate number", validators=[Optional(), Length(max=80)])
    issued_on = DateField("Issued on", validators=[DataRequired()])
    expires_on = DateField("Expires on", validators=[Optional()])
    file = FileField("Copy (PDF or image)", validators=[FileAllowed(["pdf", "png", "jpg", "jpeg", "webp"], "Upload a PDF or image.")])


class SkillForm(FlaskForm):
    employee_id = SelectField("Employee", validators=[DataRequired()])
    skill = StringField("Skill", validators=[DataRequired(), Length(max=80)])
    level = SelectField("Level", choices=opts(SKILL_LEVELS))
    note = StringField("Evidence / note", validators=[Optional(), Length(max=200)])


# ---------------------------------------------------------------- Stage 13: employee relations
from app.models.relations import (ACCESS_ROLES, APPEAL_OUTCOMES, DISCIPLINARY_CATEGORIES,  # noqa: E402
                                  GRIEVANCE_CATEGORIES, SEVERITIES)


class CaseForm(FlaskForm):
    employee_id = SelectField("Employee", validators=[DataRequired(message="Choose the employee.")])
    respondent_id = SelectField("Complaint is about (optional)", validators=[Optional()])
    category = SelectField("Category", validators=[DataRequired(message="Choose a category.")])
    severity = SelectField("Seriousness", choices=_opt(SEVERITIES, "Choose…"), validators=[Optional()])
    title = StringField("Short title", validators=[DataRequired(), Length(max=200)])
    summary = TextAreaField("What happened", validators=[DataRequired(), Length(max=10000)])
    desired_outcome = TextAreaField("Outcome sought", validators=[Optional(), Length(max=2000)])
    incident_date = DateField("Date of the incident", validators=[Optional()])
    restricted = BooleanField("Restrict to the people I add to the case")


class GrievanceForm(FlaskForm):
    category = SelectField("What is it about?", choices=_opt(GRIEVANCE_CATEGORIES, "Choose…"),
                           validators=[DataRequired(message="Choose what it's about.")])
    respondent_id = SelectField("Is it about a particular person? (optional)", validators=[Optional()])
    title = StringField("Short title", validators=[DataRequired(), Length(max=200)])
    summary = TextAreaField("Describe your concern", validators=[DataRequired(), Length(max=10000)])
    desired_outcome = TextAreaField("What would put it right?", validators=[Optional(), Length(max=2000)])
    incident_date = DateField("When did it happen? (optional)", validators=[Optional()])


class IncidentForm(FlaskForm):
    employee_id = SelectField("Team member", validators=[DataRequired(message="Choose the team member.")])
    category = SelectField("Type of issue", choices=_opt(DISCIPLINARY_CATEGORIES, "Choose…"),
                           validators=[DataRequired(message="Choose the type of issue.")])
    severity = SelectField("Seriousness", choices=_opt(SEVERITIES, "Choose…"),
                           validators=[DataRequired(message="Choose how serious it is.")])
    title = StringField("Short title", validators=[DataRequired(), Length(max=200)])
    summary = TextAreaField("What happened", validators=[DataRequired(), Length(max=10000)])
    incident_date = DateField("Date of the incident", validators=[Optional()])


_DOC_FILE = FileField("Attachment (PDF, image, Word)", validators=[FileAllowed(
    ["pdf", "png", "jpg", "jpeg", "webp", "doc", "docx"], "Upload a PDF, image or Word document.")])


class CaseNoteForm(FlaskForm):
    body = TextAreaField("Note", validators=[Optional(), Length(max=10000)])
    file = _DOC_FILE


class SignatoryMixin:
    signatory_name = StringField("Signed by", validators=[DataRequired(), Length(max=120)])
    signatory_title = StringField("Signatory's title", validators=[DataRequired(), Length(max=120)])


class QueryForm(SignatoryMixin, FlaskForm):
    allegations = TextAreaField("Allegations", validators=[DataRequired(), Length(max=10000)])
    due = DateField("Respond by", validators=[DataRequired()])


class HearingForm(SignatoryMixin, FlaskForm):
    when = DateTimeLocalField("Date and time", format="%Y-%m-%dT%H:%M", validators=[DataRequired()])
    location = StringField("Where", validators=[DataRequired(), Length(max=200)])
    panel = SelectMultipleField("Panel", choices=[], validate_choice=False, validators=[Optional()])
    note = TextAreaField("Anything else the employee should know", validators=[Optional(), Length(max=2000)])


class HearingRecordForm(FlaskForm):
    minutes = TextAreaField("Minutes / summary", validators=[DataRequired(), Length(max=10000)])
    attended = BooleanField("The employee attended", default=True)
    file = _DOC_FILE


class DecisionForm(SignatoryMixin, FlaskForm):
    outcome = SelectField("Outcome", validators=[DataRequired(message="Choose an outcome.")])
    reasons = TextAreaField("Reasons", validators=[DataRequired(), Length(max=10000)])
    effective = DateField("Takes effect", validators=[Optional()])
    warning_expires = DateField("Warning expires", validators=[Optional()])
    suspension_until = DateField("Unpaid suspension ends", validators=[Optional()])
    appeal_days = StringField("Days allowed to appeal", default="10", validators=[Optional(), Regexp(r"^\d{1,2}$")])


class AppealForm(FlaskForm):
    grounds = TextAreaField("Grounds of appeal", validators=[DataRequired(), Length(max=10000)])
    file = _DOC_FILE


class AppealDecisionForm(SignatoryMixin, FlaskForm):
    result = SelectField("Appeal outcome", choices=_opt(APPEAL_OUTCOMES, "Choose…"),
                         validators=[DataRequired(message="Choose the appeal outcome.")])
    new_outcome = SelectField("New outcome (if varied)", validators=[Optional()])
    reasons = TextAreaField("Reasons", validators=[DataRequired(), Length(max=10000)])


class CaseSuspendForm(FlaskForm):
    start = DateField("From", validators=[DataRequired()])
    until = DateField("Until (optional)", validators=[Optional()])
    paid = BooleanField("On full pay", default=True)
    reason = TextAreaField("Reason", validators=[DataRequired(), Length(max=2000)])


class ResponseForm(FlaskForm):
    body = TextAreaField("Your response", validators=[Optional(), Length(max=10000)])
    file = _DOC_FILE


class CaseAccessForm(FlaskForm):
    user_id = SelectField("Person", validators=[DataRequired(message="Choose a person.")])
    role = SelectField("Role", choices=opts(ACCESS_ROLES), default="investigator", validators=[DataRequired()])


# ---------------------------------------------------------------- Stage 14: documents & contracts
from app.models.documents import AUDIENCES, LETTER_KINDS  # noqa: E402

_LIB_FILE = FileField("File", validators=[FileAllowed(["pdf", "png", "jpg", "jpeg", "webp", "doc", "docx"],
                                                      "Upload a PDF, image or Word document.")])


class LibraryDocumentForm(FlaskForm):
    title = StringField("Title", validators=[DataRequired(), Length(max=200)])
    category_id = SelectField("Category", validators=[DataRequired(message="Choose a category.")])
    description = TextAreaField("Summary", validators=[Optional(), Length(max=2000)])
    audience = SelectField("Who can see it", choices=opts(AUDIENCES), default="all")
    department_ids = SelectMultipleField("Departments", choices=[], validate_choice=False, validators=[Optional()])
    requires_acknowledgement = BooleanField("Employees must confirm they have read it")
    review_date = DateField("Review by", validators=[Optional()])
    effective_date = DateField("Effective from", validators=[Optional()])
    notes = StringField("Version note", validators=[Optional(), Length(max=1000)])
    file = _LIB_FILE


class DocumentVersionForm(FlaskForm):
    file = _LIB_FILE
    notes = StringField("What changed", validators=[DataRequired(), Length(max=1000)])
    effective_date = DateField("Effective from", validators=[Optional()])


class CategoryForm(FlaskForm):
    name = StringField("New category", validators=[DataRequired(), Length(max=80)])


class LetterTemplateForm(FlaskForm):
    name = StringField("Template name", validators=[DataRequired(), Length(max=120)])
    kind = SelectField("Type", choices=opts(LETTER_KINDS), default="other")
    subject = StringField("Subject line", validators=[DataRequired(), Length(max=200)])
    body = TextAreaField("Letter", validators=[DataRequired(), Length(max=20000)])
    signatory_name = StringField("Signed by", validators=[Optional(), Length(max=120)])
    signatory_title = StringField("Signatory's title", validators=[Optional(), Length(max=120)])
    requires_signature = BooleanField("Ask the employee to sign it electronically")
    share_with_employee = BooleanField("Share with the employee in self-service", default=True)


class SignatureRequestForm(FlaskForm):
    message = TextAreaField("Message to the employee", validators=[Optional(), Length(max=1000)])
    days = StringField("Days to sign", default="14", validators=[Optional(), Regexp(r"^\d{1,2}$")])
    provider = SelectField("Signing method", default="internal")


class SignForm(FlaskForm):
    agree = BooleanField("I have read this document and agree to sign it electronically")
    typed_name = StringField("Type your full name", validators=[DataRequired(), Length(max=160)])
    password = PasswordField("Your HRMaster+ password", validators=[DataRequired(), Length(max=200)])


# ---------------------------------------------------------------- Stage 15: AI HR assistant
from app.models.assistant import DRAFT_KINDS, TONES  # noqa: E402


class AskForm(FlaskForm):
    question = TextAreaField("Your question", validators=[DataRequired(), Length(max=1000)])


class DraftForm(FlaskForm):
    kind = SelectField("What to draft", choices=opts(DRAFT_KINDS), default="announcement")
    tone = SelectField("Tone", choices=opts(TONES), default="formal")
    brief = TextAreaField("Brief", validators=[DataRequired(), Length(min=10, max=3000)])


class AISettingsForm(FlaskForm):
    enabled = BooleanField("Turn on the HR assistant")
    employees_enabled = BooleanField("Let all employees ask policy questions (not just HR)", default=True)
    monthly_limit = StringField("Monthly request cap (optional)", validators=[Optional(), Regexp(r"^\d{1,6}$")])
    history_days = StringField("Keep conversation history for (days)", default="90",
                               validators=[DataRequired(), Regexp(r"^\d{1,3}$")])
    acknowledge = BooleanField("I understand what is sent to the AI provider and confirm our organization may use it")


# ---------------------------------------------------------------- Stage 16: reports & analytics
from app.models.reports import FREQUENCIES, RANGES  # noqa: E402


class ReportScheduleForm(FlaskForm):
    name = StringField("Name", validators=[Optional(), Length(max=160)])
    report_key = SelectField("Report", validators=[DataRequired()])
    frequency = SelectField("How often", choices=opts(FREQUENCIES), default="monthly")
    range_key = SelectField("Period covered", choices=opts(RANGES), default="last_month")
    department_id = SelectField("Department", coerce=int, default=0)
    employment_type = SelectField("Employment type", default="")
    recipients = MultiCheckboxField("Recipients", coerce=int)
    active = BooleanField("Active", default=True)
    email_copy = BooleanField("Also e-mail each recipient", default=True)
    attach_excel = BooleanField("Attach the figures as an Excel file", default=False)


# ---------------------------------------------------------------- Stage 17: notifications
class ForgotPasswordForm(FlaskForm):
    email = EmailField("Email", validators=[DataRequired(), Email(), Length(max=255)])


class ResetPasswordForm(FlaskForm):
    password = PasswordField("New password", validators=[DataRequired(), StrongPassword()])
    confirm = PasswordField("Confirm new password", validators=[DataRequired(), EqualTo("password", "Passwords must match.")])


class MessagingSettingsForm(FlaskForm):
    email_enabled = BooleanField("Send e-mail notifications to staff")
    sender_name = StringField("Sender name", validators=[Optional(), Length(max=80)])
    reply_to = EmailField("Reply-to address", validators=[Optional(), Email(), Length(max=255)])
    sms_enabled = BooleanField("Send SMS notifications (charged by your SMS provider)")
    sms_sender_id = StringField("SMS sender ID", validators=[Optional(), Regexp(r"^[A-Za-z0-9 ]{3,11}$",
                                message="3–11 letters or digits, as registered with the SMS provider.")])
    sms_monthly_limit = IntegerField("Monthly SMS limit", default=500, validators=[DataRequired(), NumberRange(0, 100000)])


class DelegationForm(FlaskForm):
    delegate_id = SelectField("Colleague who approves for me", coerce=int, validators=[DataRequired()])
    start_date = DateField("From", validators=[DataRequired()])
    end_date = DateField("To", validators=[DataRequired()])
    note = StringField("Note (optional)", validators=[Optional(), Length(max=300)])


class TestMessageForm(FlaskForm):
    channel = SelectField("Channel", choices=opts([("email", "E-mail"), ("sms", "SMS")]), default="email")
    to = StringField("Send to", validators=[DataRequired(), Length(max=255)])


# ---------------------------------------------------------------- Stage 18: billing
class PlanChoiceForm(FlaskForm):
    plan = SelectField("Plan", choices=opts([("starter", "Starter"), ("professional", "Professional"),
                                             ("business", "Business")]), validators=[DataRequired()])
    interval = SelectField("Billing", choices=opts([("monthly", "Monthly"), ("annual", "Yearly (2 months free)")]),
                           validators=[DataRequired()])


class BillingDetailsForm(FlaskForm):
    billing_name = StringField("Name on invoices", validators=[DataRequired(), Length(max=200)])
    billing_email = EmailField("Billing e-mail", validators=[DataRequired(), Email(), Length(max=255)])
    billing_address = TextAreaField("Address", validators=[Optional(), Length(max=500)])
    customer_tin = StringField("TIN / Ghana Card PIN", validators=[Optional(), Regexp(
        r"^[A-Za-z0-9-]{8,20}$", message="Enter your 11-character TIN or Ghana Card PIN (e.g. GHA-123456789-0).")])


class ManualPaymentForm(FlaskForm):
    channel = SelectField("Received by", validators=[DataRequired()])
    note = StringField("Reference", validators=[DataRequired(), Length(max=120)])


# ---------------------------------------------------------------- Stage 20: integrations
class ApiKeyForm(FlaskForm):
    name = StringField("Name", validators=[DataRequired(), Length(max=80)])
    scopes = MultiCheckboxField("Permissions", choices=[])
    expires = SelectField("Expires", choices=opts([("", "Never"), ("30", "In 30 days"), ("90", "In 90 days"),
                                                   ("365", "In a year")]), default="365")
    ip_allowlist = TextAreaField("Only allow these IP addresses (optional)", validators=[Optional(), Length(max=500)])


class WebhookForm(FlaskForm):
    url = StringField("Endpoint URL", validators=[DataRequired(), Length(max=500)])
    description = StringField("Description (optional)", validators=[Optional(), Length(max=200)])
    events = MultiCheckboxField("Events to send", choices=[])
    active = BooleanField("Active", default=True)
