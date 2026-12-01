"""Employee management business logic (Stage 4).

Routes stay thin; everything that changes employee data lives here so that later
modules (recruitment → hire, self-service, API) reuse the same rules and audit trail.
"""
import csv
import io
import re
from datetime import date
from decimal import Decimal, InvalidOperation

from flask import current_app
from sqlalchemy import false, func, or_, select

from app.extensions import db
from app.models import (Department, Employee, EmployeeDocument, EmployeeMovement, EmploymentContract,
                        Organization, Position, StoredFile)
from app.models.employee import CURRENT_STATUSES, EXIT_STATUSES, LABELS
from app.security.crypto import blind_index
from app.services import audit
from app.storage import delete_file, save_file, sniff_document, validate_image
from app.tenancy import current_tenant_id

GHANA_CARD_RE = re.compile(r"^GHA-\d{9}-\d$")
DIGITAL_ADDRESS_RE = re.compile(r"^[A-Z]{2}-\d{3,4}-\d{3,4}$")

PERSONAL_FIELDS = (
    "title", "first_name", "middle_name", "last_name", "gender", "date_of_birth", "marital_status", "nationality",
    "email", "phone", "alt_phone", "residential_address", "digital_address",
    "emergency_contact_name", "emergency_contact_relationship", "emergency_contact_phone",
)
EMPLOYMENT_FIELDS = ("department_id", "position_id", "supervisor_id", "employment_type", "hire_date",
                     "probation_end_date", "biometric_id")
SENSITIVE_FIELDS = ("ghana_card_number", "ssnit_number", "tin", "bank_name", "bank_branch",
                    "bank_account_number", "basic_salary", "salary_currency")


class EmployeeError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


# ---------------------------------------------------------------- normalisation
def normalize_ghana_card(value):
    if not value:
        return None
    v = "".join(value.split()).upper()
    if re.fullmatch(r"GHA\d{10}", v):  # allow entry without dashes
        v = f"GHA-{v[3:12]}-{v[12]}"
    if not GHANA_CARD_RE.match(v):
        raise EmployeeError("Ghana Card number must look like GHA-123456789-0.", "ghana_card_number")
    return v


def normalize_salary(value):
    if value in (None, ""):
        return None
    try:
        d = Decimal(str(value).replace(",", "")).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise EmployeeError("Enter a valid amount.", "basic_salary")
    if d < 0 or d > Decimal("100000000"):
        raise EmployeeError("Enter a valid amount.", "basic_salary")
    return str(d)


def mask(value, keep=3):
    if not value:
        return None
    return "•" * max(0, len(value) - keep) + value[-keep:]


# ---------------------------------------------------------------- numbering
def next_employee_number(org_id):
    """Allocate the next number for the organization (row lock prevents duplicates
    under concurrent registrations on PostgreSQL)."""
    org = db.session.execute(select(Organization).where(Organization.id == org_id).with_for_update()).scalar_one()
    while True:
        org.employee_number_seq = (org.employee_number_seq or 0) + 1
        number = f"{org.number_prefix}-{org.employee_number_seq:04d}"
        if not _number_taken(number):
            return number


def _number_taken(number, exclude_id=None):
    stmt = select(func.count(Employee.id)).where(func.upper(Employee.employee_number) == number.upper())
    if exclude_id:
        stmt = stmt.where(Employee.id != exclude_id)
    return db.session.scalar(stmt) > 0


# ---------------------------------------------------------------- scope
def current_employee_for(user):
    if user is None or user.organization_id is None:
        return None
    return db.session.scalar(select(Employee).where(Employee.user_id == user.id))


def scoped_employees(user):
    """SELECT of employees the user may see.

    * ``employees.view_all`` → whole organization
    * otherwise (``employees.view``) → direct reports + employees of departments the
      user heads, including all sub-departments (data-driven, not role-name based)
    """
    stmt = select(Employee)
    if user.has_permission("employees.view_all"):
        return stmt
    if not user.has_permission("employees.view"):
        return stmt.where(false())
    me = current_employee_for(user)
    if me is None:
        return stmt.where(false())
    from app.services.structure import headed_department_ids
    depts = headed_department_ids(user)  # includes sub-departments (Stage 5)
    conds = [Employee.supervisor_id == me.id]
    if depts:
        conds.append(Employee.department_id.in_(depts))
    return stmt.where(or_(*conds))


def can_view(user, employee):
    stmt = scoped_employees(user).where(Employee.id == employee.id)
    return db.session.scalar(select(func.count()).select_from(stmt.subquery())) > 0


def get_visible_or_404(user, employee_id):
    from flask import abort
    try:
        employee_id = int(employee_id)
    except (TypeError, ValueError):
        abort(404)
    emp = db.session.scalar(scoped_employees(user).where(Employee.id == employee_id,
                                                         Employee.organization_id == current_tenant_id()))
    if emp is None:
        abort(404)
    return emp


# ---------------------------------------------------------------- reference lookups
def active_departments():
    return list(db.session.scalars(select(Department).where(Department.status == "active").order_by(Department.name)))


def active_positions():
    return list(db.session.scalars(select(Position).where(Position.status == "active").order_by(Position.title)))


def supervisor_candidates(exclude_id=None):
    stmt = select(Employee).where(Employee.employment_status.in_(("probation", "active"))).order_by(
        Employee.first_name, Employee.last_name)
    if exclude_id:
        stmt = stmt.where(Employee.id != exclude_id)
    return list(db.session.scalars(stmt))


def _validate_refs(values, employee_id=None):
    """Ensure referenced department/position/supervisor exist in *this* tenant."""
    for field, model in (("department_id", Department), ("position_id", Position), ("supervisor_id", Employee)):
        ref = values.get(field)
        if ref:
            obj = db.session.get(model, ref)
            if obj is None or obj.organization_id != current_tenant_id():
                raise EmployeeError("Choose a valid option.", field)
            if field == "supervisor_id" and employee_id and _creates_cycle(employee_id, ref):
                raise EmployeeError("An employee cannot report to themselves or to someone who reports to them.", field)
    pos_id, dept_id = values.get("position_id"), values.get("department_id")
    if pos_id and dept_id:
        pos = db.session.get(Position, pos_id)
        if pos.department_id and pos.department_id != dept_id:
            raise EmployeeError("This position belongs to a different department.", "position_id")


def _creates_cycle(employee_id, supervisor_id):
    seen, cur = set(), supervisor_id
    while cur and cur not in seen:
        if cur == employee_id:
            return True
        seen.add(cur)
        cur = db.session.scalar(select(Employee.supervisor_id).where(Employee.id == cur))
    return False


def _clean(values):
    out = {}
    for k, v in values.items():
        if isinstance(v, str):
            v = v.strip() or None
        out[k] = v
    if out.get("email"):
        out["email"] = out["email"].lower()
    if out.get("digital_address"):
        out["digital_address"] = out["digital_address"].upper().replace(" ", "")
        if not DIGITAL_ADDRESS_RE.match(out["digital_address"]):
            raise EmployeeError("Digital address must look like AK-039-5028.", "digital_address")
    for f in ("department_id", "position_id", "supervisor_id"):
        if f in out:
            out[f] = int(out[f]) if out[f] not in (None, "", 0, "0") else None
    if out.get("biometric_id"):
        dup = select(func.count(Employee.id)).where(Employee.biometric_id == out["biometric_id"])
        if out.get("_self_id"):
            dup = dup.where(Employee.id != out["_self_id"])
        if db.session.scalar(dup):
            raise EmployeeError("Another employee already uses this time-clock ID.", "biometric_id")
    out.pop("_self_id", None)
    if out.get("hire_date") and out.get("probation_end_date") and out["probation_end_date"] < out["hire_date"]:
        raise EmployeeError("Probation end date must be after the hire date.", "probation_end_date")
    if out.get("date_of_birth"):
        dob = out["date_of_birth"]
        if dob > date.today() or (date.today().year - dob.year) < 14:
            raise EmployeeError("Enter a valid date of birth (employee must be at least 14).", "date_of_birth")
    return out


def _apply_sensitive(emp, values):
    changed = []
    if "ghana_card_number" in values:
        card = normalize_ghana_card(values["ghana_card_number"])
        h = blind_index(card) if card else None
        if h and db.session.scalar(select(func.count(Employee.id)).where(Employee.ghana_card_hash == h,
                                                                         Employee.id != (emp.id or 0))):
            raise EmployeeError("Another employee already has this Ghana Card number.", "ghana_card_number")
        if card != emp.ghana_card_number:
            emp.ghana_card_number, emp.ghana_card_hash = card, h
            changed.append("ghana_card_number")
    if "basic_salary" in values:
        sal = normalize_salary(values["basic_salary"])
        if sal != emp.basic_salary:
            emp.basic_salary = sal
            changed.append("basic_salary")
    for f in ("ssnit_number", "tin", "bank_name", "bank_branch", "bank_account_number", "salary_currency"):
        if f in values:
            v = values[f]
            if f in ("ssnit_number", "tin", "bank_account_number") and v:
                v = "".join(v.split()).upper()
            if (v or None) != getattr(emp, f):
                setattr(emp, f, v or None)
                changed.append(f)
    return changed


# ---------------------------------------------------------------- create / update
def create_employee(actor, values, *, sensitive=None, employee_number=None):
    values = _clean(values)
    _validate_refs(values)
    if values.get("employment_status", "active") in CURRENT_STATUSES:  # Stage 18: plan employee limit
        from app.models import Organization
        from app.services.billing import LimitError, check_employee_limit
        try:
            check_employee_limit(db.session.get(Organization, actor.organization_id))
        except LimitError as e:
            raise EmployeeError(str(e)) from None
    if employee_number:
        employee_number = employee_number.strip().upper()
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9/_-]{0,29}", employee_number):
            raise EmployeeError("Use letters, numbers, - / or _ (max 30).", "employee_number")
        if _number_taken(employee_number):
            raise EmployeeError("This employee number is already in use.", "employee_number")
    emp = Employee(organization_id=current_tenant_id(), created_by_id=actor.id,
                   employment_status="probation" if values.get("probation_end_date") else "active",
                   **{k: values.get(k) for k in PERSONAL_FIELDS + EMPLOYMENT_FIELDS if k in values})
    sensitive_changed = _apply_sensitive(emp, _clean(sensitive)) if sensitive else []
    if not emp.salary_currency:
        emp.salary_currency = actor.organization.currency
    emp.employee_number = employee_number or next_employee_number(current_tenant_id())
    db.session.add(emp)
    db.session.flush()
    db.session.add(EmployeeMovement(
        employee_id=emp.id, movement_type="hire", effective_date=emp.hire_date, to_department_id=emp.department_id,
        to_position_id=emp.position_id, to_status=emp.employment_status, to_salary=emp.basic_salary,
        recorded_by_id=actor.id))
    audit.record("employee.created", target=emp, target_label=f"{emp.full_name} ({emp.employee_number})",
                 details={"sensitive_fields_set": sensitive_changed} if sensitive_changed else None)
    db.session.commit()
    return emp


def update_employee(actor, emp, values, *, sensitive=None):
    values = _clean({**values, "_self_id": emp.id})
    _validate_refs(values, employee_id=emp.id)
    changes = {}
    for k in PERSONAL_FIELDS + ("employment_type", "hire_date", "probation_end_date", "biometric_id"):
        if k in values and values[k] != getattr(emp, k):
            changes[k] = {"from": _jsonable(getattr(emp, k)), "to": _jsonable(values[k])}
            setattr(emp, k, values[k])
    # Department / position / supervisor edits from the profile form are recorded as a
    # transfer so employment history stays complete.
    struct = {k: values[k] for k in ("department_id", "position_id", "supervisor_id") if k in values}
    if any(struct[k] != getattr(emp, k) for k in struct):
        _record_structure_change(actor, emp, "transfer", date.today(), struct, notes="Updated from employee profile")
        changes["structure"] = {k: struct[k] for k in struct}
    sensitive_changed = _apply_sensitive(emp, _clean(sensitive)) if sensitive is not None else []
    if not changes and not sensitive_changed:
        return False
    details = {"changes": changes} if changes else {}
    if sensitive_changed:
        details["sensitive_fields_changed"] = sensitive_changed  # names only, never values
    audit.record("employee.updated", target=emp, target_label=emp.full_name, details=details)
    db.session.commit()
    return True


def _jsonable(v):
    return v.isoformat() if isinstance(v, date) else v


def _record_structure_change(actor, emp, movement_type, effective_date, new, notes=None, new_salary=None):
    mv = EmployeeMovement(
        employee_id=emp.id, movement_type=movement_type, effective_date=effective_date,
        from_department_id=emp.department_id, to_department_id=new.get("department_id", emp.department_id),
        from_position_id=emp.position_id, to_position_id=new.get("position_id", emp.position_id),
        from_status=emp.employment_status, to_status=emp.employment_status, notes=notes, recorded_by_id=actor.id)
    if new_salary is not None:
        mv.from_salary, mv.to_salary = emp.basic_salary, new_salary
        emp.basic_salary = new_salary
    for k, v in new.items():
        setattr(emp, k, v)
    db.session.add(mv)
    return mv


# ---------------------------------------------------------------- movements
def promote(actor, emp, *, position_id, effective_date, department_id=None, new_salary=None, notes=None):
    new = {"position_id": position_id}
    if department_id:
        new["department_id"] = department_id
    _validate_refs({**{"department_id": emp.department_id}, **new}, employee_id=emp.id)
    salary = normalize_salary(new_salary) if new_salary not in (None, "") else None
    _ensure_current(emp)
    _record_structure_change(actor, emp, "promotion", effective_date, new, notes, new_salary=salary)
    audit.record("employee.promoted", target=emp, target_label=emp.full_name,
                 details={"position_id": position_id, "salary_changed": salary is not None})
    db.session.commit()


def transfer(actor, emp, *, department_id, effective_date, position_id=None, supervisor_id=None, notes=None):
    new = {"department_id": department_id, "supervisor_id": supervisor_id}
    if position_id:
        new["position_id"] = position_id
    _validate_refs(new, employee_id=emp.id)
    _ensure_current(emp)
    _record_structure_change(actor, emp, "transfer", effective_date, new, notes)
    audit.record("employee.transferred", target=emp, target_label=emp.full_name, details={"department_id": department_id})
    db.session.commit()


def _ensure_current(emp):
    if not emp.is_current:
        raise EmployeeError("This employee has left the organization. Reinstate them first.")


def change_status(actor, emp, new_status, *, effective_date, reason=None):
    """Suspension, reinstatement, confirmation and exits (resignation, termination,
    retirement, death). Exits deactivate any linked HRMaster+ login."""
    transitions = {
        "suspension": (("active", "probation"), "suspended"),
        "reinstatement": (("suspended", *EXIT_STATUSES), "active"),
        "confirmation": (("probation",), "active"),
        "resignation": (("active", "probation", "suspended"), "resigned"),
        "termination": (("active", "probation", "suspended"), "terminated"),
        "retirement": (("active", "probation", "suspended"), "retired"),
        "deceased": (("active", "probation", "suspended"), "deceased"),
    }
    if new_status not in transitions:
        raise EmployeeError("Unknown status change.")
    allowed_from, to = transitions[new_status]
    if emp.employment_status not in allowed_from:
        raise EmployeeError(f"Cannot apply “{new_status}” to an employee who is {LABELS['employment_status'][emp.employment_status].lower()}.")
    if new_status in ("resignation", "termination", "retirement", "deceased") and effective_date < emp.hire_date:
        raise EmployeeError("The exit date cannot be before the hire date.", "effective_date")
    db.session.add(EmployeeMovement(
        employee_id=emp.id, movement_type=new_status, effective_date=effective_date,
        from_department_id=emp.department_id, to_department_id=emp.department_id,
        from_position_id=emp.position_id, to_position_id=emp.position_id,
        from_status=emp.employment_status, to_status=to, notes=reason, recorded_by_id=actor.id))
    old = emp.employment_status
    emp.employment_status = to
    if to in EXIT_STATUSES:
        emp.exit_date, emp.exit_reason = effective_date, reason
        if emp.user is not None and emp.user.active:
            emp.user.active = False
            audit.record("user.deactivated", target=emp.user, details={"reason": f"employee {to}"})
        for c in emp.contracts.filter(EmploymentContract.status == "active"):
            c.status = "terminated"
            if not c.end_date or c.end_date > effective_date:
                c.end_date = effective_date
        # Remove them as head of any department
        for d in db.session.scalars(select(Department).where(Department.head_employee_id == emp.id)):
            d.head_employee_id = None
    elif new_status == "reinstatement":
        emp.exit_date, emp.exit_reason = None, None
    if new_status == "confirmation":
        emp.probation_end_date = emp.probation_end_date or effective_date
    audit.record(f"employee.{new_status}", target=emp, target_label=emp.full_name,
                 details={"from": old, "to": to, "effective_date": effective_date.isoformat()})
    db.session.commit()


# ---------------------------------------------------------------- contracts
def add_contract(actor, emp, *, contract_type, start_date, end_date=None, reference=None, notes=None, document_id=None):
    if end_date and end_date < start_date:
        raise EmployeeError("The end date must be after the start date.", "end_date")
    if document_id:
        doc = db.session.get(EmployeeDocument, document_id)
        if doc is None or doc.employee_id != emp.id:
            raise EmployeeError("Choose one of this employee's documents.", "document_id")
    for c in emp.contracts.filter(EmploymentContract.status == "active"):
        c.status = "superseded"
    c = EmploymentContract(employee_id=emp.id, contract_type=contract_type, start_date=start_date, end_date=end_date,
                           reference=reference or None, notes=notes or None, document_id=document_id or None,
                           created_by_id=actor.id, status="active")
    db.session.add(c)
    db.session.flush()
    audit.record("employee.contract_added", target=emp, target_label=emp.full_name,
                 details={"contract_id": c.id, "type": contract_type, "end_date": end_date.isoformat() if end_date else None})
    db.session.commit()
    return c


def end_contract(actor, emp, contract, end_date):
    if contract.employee_id != emp.id:
        raise EmployeeError("Contract not found.")
    contract.status = "terminated"
    contract.end_date = end_date
    audit.record("employee.contract_ended", target=emp, target_label=emp.full_name, details={"contract_id": contract.id})
    db.session.commit()


# ---------------------------------------------------------------- files
def set_photo(actor, emp, upload):
    ctype, data = validate_image(upload.read(), current_app.config["PHOTO_MAX_BYTES"], resize_to=(600, 600))
    old = db.session.get(StoredFile, emp.photo_file_id) if emp.photo_file_id else None
    f = save_file(organization_id=emp.organization_id, category="employee_photo", filename=upload.filename,
                  content_type=ctype, data=data, uploaded_by_id=actor.id)
    emp.photo_file_id = f.id
    if old is not None:
        db.session.flush()
        delete_file(old)
    audit.record("employee.photo_updated", target=emp, target_label=emp.full_name)
    db.session.commit()


def add_document(actor, emp, upload, *, category, title, expiry_date=None, confidential=False, shared=True):
    data = upload.read()
    ctype, ext = sniff_document(data, upload.filename or "", current_app.config["DOCUMENT_MAX_BYTES"])
    f = save_file(organization_id=emp.organization_id, category="employee_document", filename=upload.filename,
                  content_type=ctype, data=data, uploaded_by_id=actor.id)
    doc = EmployeeDocument(employee_id=emp.id, category=category, title=title.strip(), file_id=f.id,
                           expiry_date=expiry_date, confidential=bool(confidential), uploaded_by_id=actor.id,
                           shared_with_employee=bool(shared) and not confidential)
    db.session.add(doc)
    db.session.flush()
    audit.record("employee.document_uploaded", target=emp, target_label=emp.full_name,
                 details={"document_id": doc.id, "category": category, "confidential": doc.confidential,
                          "size": f.size_bytes})
    db.session.commit()
    return doc


def delete_document(actor, emp, doc):
    for c in emp.contracts.filter(EmploymentContract.document_id == doc.id):
        c.document_id = None
    f = doc.file
    db.session.delete(doc)
    db.session.flush()
    delete_file(f)
    audit.record("employee.document_deleted", target=emp, target_label=emp.full_name,
                 details={"document_id": doc.id, "title": doc.title})
    db.session.commit()


def can_access_document(user, emp, doc):
    if doc.employee_id != emp.id:
        return False
    if doc.confidential:
        return user.has_permission("employees.documents") and user.has_permission("employees.sensitive")
    return user.has_permission("employees.documents")


# ---------------------------------------------------------------- export
CSV_DANGEROUS = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(v):
    if v is None:
        return ""
    s = v.isoformat() if isinstance(v, date) else str(v)
    return "'" + s if s.startswith(CSV_DANGEROUS) else s  # prevent spreadsheet formula injection


def export_csv(user, stmt):
    include_sensitive = user.has_permission("employees.sensitive")
    cols = [
        ("Employee number", lambda e: e.employee_number), ("Title", lambda e: e.title),
        ("First name", lambda e: e.first_name), ("Middle name", lambda e: e.middle_name),
        ("Last name", lambda e: e.last_name), ("Gender", lambda e: e.label("gender")),
        ("Date of birth", lambda e: e.date_of_birth), ("Nationality", lambda e: e.nationality),
        ("Email", lambda e: e.email), ("Phone", lambda e: e.phone),
        ("Digital address", lambda e: e.digital_address),
        ("Department", lambda e: e.department.name if e.department else None),
        ("Position", lambda e: e.position.title if e.position else None),
        ("Grade", lambda e: e.position.grade.code if e.position and e.position.grade else None),
        ("Supervisor", lambda e: e.supervisor.full_name if e.supervisor else None),
        ("Employment type", lambda e: e.label("employment_type")),
        ("Status", lambda e: e.label("employment_status")), ("Hire date", lambda e: e.hire_date),
        ("Probation end", lambda e: e.probation_end_date), ("Exit date", lambda e: e.exit_date),
    ]
    if include_sensitive:
        cols += [
            ("Ghana Card", lambda e: e.ghana_card_number), ("SSNIT number", lambda e: e.ssnit_number),
            ("TIN", lambda e: e.tin), ("Bank", lambda e: e.bank_name), ("Bank branch", lambda e: e.bank_branch),
            ("Account number", lambda e: e.bank_account_number), ("Basic salary", lambda e: e.basic_salary),
            ("Currency", lambda e: e.salary_currency),
        ]
    buf = io.StringIO()
    buf.write("﻿")  # UTF-8 BOM so Excel opens Ghanaian names (e.g. Ɔ, Ɛ) correctly
    w = csv.writer(buf)
    w.writerow([c[0] for c in cols])
    count = 0
    for e in db.session.scalars(stmt):
        w.writerow([_csv_safe(fn(e)) for _, fn in cols])
        count += 1
    audit.record("employee.exported", details={"rows": count, "sensitive": include_sensitive})
    db.session.commit()
    return buf.getvalue()


# ---------------------------------------------------------------- stats (dashboard)
def headcount_stats():
    current = Employee.employment_status.in_(("probation", "active", "suspended"))
    today = date.today()
    month_start = today.replace(day=1)
    total = db.session.scalar(select(func.count(Employee.id)).where(current)) or 0
    new = db.session.scalar(select(func.count(Employee.id)).where(current, Employee.hire_date >= month_start)) or 0
    probation = db.session.scalar(select(func.count(Employee.id)).where(Employee.employment_status == "probation")) or 0
    exits = db.session.scalar(select(func.count(Employee.id)).where(Employee.exit_date >= month_start)) or 0
    by_dept = db.session.execute(
        select(func.coalesce(Department.name, "Unassigned"), func.count(Employee.id))
        .select_from(Employee).outerjoin(Department, Employee.department_id == Department.id)
        .where(current).group_by(Department.name).order_by(func.count(Employee.id).desc()).limit(8)).all()
    by_gender = dict(db.session.execute(select(Employee.gender, func.count(Employee.id)).where(current)
                                        .group_by(Employee.gender)).all())
    expiring = db.session.scalar(select(func.count(EmploymentContract.id)).where(
        EmploymentContract.status == "active", EmploymentContract.end_date.is_not(None),
        EmploymentContract.end_date >= today,
        EmploymentContract.end_date <= date.fromordinal(today.toordinal() + 30))) or 0
    return {"total": total, "new": new, "probation": probation, "exits": exits, "by_dept": by_dept,
            "by_gender": by_gender, "expiring_contracts": expiring}
