"""Documents & contracts (Stage 14): library, letters, e-signature requests, expiry and reminders."""
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from flask import current_app
from sqlalchemy import func, select

from app.extensions import db
from app.models import Department, Employee, EmployeeDocument, EmploymentContract, User, utcnow
from app.models.documents import (DEFAULT_CATEGORIES, LETTER_KINDS, Document, DocumentAcknowledgement,
                                  DocumentCategory, DocumentVersion, GeneratedLetter, LetterTemplate, ReminderLog,
                                  SignatureRequest)
from app.models.employee import CURRENT_STATUSES, LABELS
from app.services import audit, esign
from app.services.notifications import notify
from app.storage import UploadError, read_file, save_file, sniff_document

DOCUMENT_PLANS = ("professional", "business", "enterprise")
EXPIRY_WINDOW_DAYS = 60
REMIND_EVERY_DAYS = 7
SIGN_DAYS_DEFAULT = 14


class DocumentsError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def plan_allows(org):
    return org is not None and org.plan in DOCUMENT_PLANS


def employee_of(user):
    from app.services.employees import current_employee_for
    return current_employee_for(user)


def _long(d):
    return f"{d.day} {d:%B %Y}" if d else ""


def hr_users():
    users = db.session.scalars(select(User).where(User.active.is_(True), User.organization_id.is_not(None))).all()
    return [u for u in users if u.has_permission("documents.manage")]


def _upload(actor, org_id, upload, category, field="file", required=True):
    if upload is None or not getattr(upload, "filename", ""):
        if required:
            raise DocumentsError("Choose a file.", field)
        return None
    data = upload.read()
    try:
        ctype, _ = sniff_document(data, upload.filename, current_app.config["DOCUMENT_MAX_BYTES"])
    except UploadError as e:
        raise DocumentsError(str(e), field)
    return save_file(organization_id=org_id, category=category, filename=upload.filename, content_type=ctype,
                     data=data, uploaded_by_id=actor.id)


# ================================================================ library
def ensure_categories(org):
    if db.session.scalar(select(func.count(DocumentCategory.id))) == 0:
        for i, name in enumerate(DEFAULT_CATEGORIES):
            db.session.add(DocumentCategory(organization_id=org.id, name=name, sort_order=i))
        db.session.commit()


def categories(active_only=True):
    stmt = select(DocumentCategory).order_by(DocumentCategory.sort_order, DocumentCategory.name)
    if active_only:
        stmt = stmt.where(DocumentCategory.active.is_(True))
    return db.session.scalars(stmt).all()


def add_category(actor, org, name):
    name = (name or "").strip()
    if not name or len(name) > 80:
        raise DocumentsError("Enter a category name (up to 80 characters).", "name")
    if db.session.scalar(select(DocumentCategory.id).where(func.lower(DocumentCategory.name) == name.lower())):
        raise DocumentsError("That category already exists.", "name")
    n = db.session.scalar(select(func.coalesce(func.max(DocumentCategory.sort_order), 0)))
    c = DocumentCategory(organization_id=org.id, name=name, sort_order=n + 1)
    db.session.add(c)
    audit.record("documents.category_added", target_label=name)
    db.session.commit()
    return c


def _audience(values):
    audience = values.get("audience") or "all"
    depts = None
    if audience == "departments":
        ids = sorted({int(x) for x in values.get("department_ids") or [] if str(x).isdigit()})
        valid = set(db.session.scalars(select(Department.id).where(Department.id.in_(ids))).all()) if ids else set()
        depts = [i for i in ids if i in valid]
        if not depts:
            raise DocumentsError("Choose at least one department.", "department_ids")
    return audience, depts


def create_document(actor, org, values, upload):
    title = (values.get("title") or "").strip()
    if not title:
        raise DocumentsError("Enter a title.", "title")
    cat = db.session.get(DocumentCategory, int(values.get("category_id") or 0))
    if cat is None:
        raise DocumentsError("Choose a category.", "category_id")
    audience, depts = _audience(values)
    f = _upload(actor, org.id, upload, "library")
    doc = Document(organization_id=org.id, category_id=cat.id, title=title[:200],
                   description=(values.get("description") or "").strip()[:2000] or None, audience=audience,
                   department_ids=depts, requires_acknowledgement=bool(values.get("requires_acknowledgement")),
                   review_date=values.get("review_date"), owner_id=actor.id)
    db.session.add(doc)
    db.session.flush()
    v = DocumentVersion(organization_id=org.id, document_id=doc.id, number=1, file_id=f.id,
                        notes=(values.get("notes") or "").strip()[:1000] or None,
                        effective_date=values.get("effective_date") or date.today(), uploaded_by_id=actor.id)
    db.session.add(v)
    db.session.flush()
    doc.current_version_id = v.id
    audit.record("documents.published", target_label=doc.title, details={"version": 1, "audience": audience})
    db.session.commit()
    _index_for_assistant(v)
    _announce(doc, v, new=True)
    return doc


def update_document(actor, doc, values):
    title = (values.get("title") or "").strip()
    if not title:
        raise DocumentsError("Enter a title.", "title")
    cat = db.session.get(DocumentCategory, int(values.get("category_id") or 0))
    if cat is None:
        raise DocumentsError("Choose a category.", "category_id")
    doc.audience, doc.department_ids = _audience(values)
    doc.title, doc.category_id = title[:200], cat.id
    doc.description = (values.get("description") or "").strip()[:2000] or None
    doc.requires_acknowledgement = bool(values.get("requires_acknowledgement"))
    doc.review_date = values.get("review_date")
    audit.record("documents.updated", target_label=doc.title)
    db.session.commit()


def add_version(actor, doc, upload, notes, effective_date=None):
    if doc.status != "active":
        raise DocumentsError("Restore the document before adding a version.")
    notes = (notes or "").strip()
    if not notes:
        raise DocumentsError("Say what changed in this version.", "notes")
    f = _upload(actor, doc.organization_id, upload, "library")
    n = db.session.scalar(select(func.max(DocumentVersion.number)).where(DocumentVersion.document_id == doc.id)) or 0
    v = DocumentVersion(organization_id=doc.organization_id, document_id=doc.id, number=n + 1, file_id=f.id,
                        notes=notes[:1000], effective_date=effective_date or date.today(), uploaded_by_id=actor.id)
    db.session.add(v)
    db.session.flush()
    doc.current_version_id = v.id
    audit.record("documents.version_added", target_label=doc.title, details={"version": v.number})
    db.session.commit()
    _index_for_assistant(v)
    _announce(doc, v, new=False)
    return v


def _index_for_assistant(version):
    """Extract searchable text for the HR assistant (Stage 15). Never blocks publishing."""
    from app.services import assistant
    assistant.safe_index(version)


def set_status(actor, doc, status):
    doc.status = status
    audit.record("documents.archived" if status == "archived" else "documents.restored", target_label=doc.title)
    db.session.commit()


def audience_employees(doc):
    stmt = select(Employee).where(Employee.employment_status.in_(CURRENT_STATUSES))
    if doc.audience == "hr":
        return []
    if doc.audience == "departments":
        stmt = stmt.where(Employee.department_id.in_(doc.department_ids or []))
    return db.session.scalars(stmt.order_by(Employee.first_name, Employee.last_name)).all()


def visible_to(employee, doc):
    if employee is None or doc.status != "active" or doc.current_version_id is None:
        return False
    if doc.audience == "all":
        return True
    if doc.audience == "departments":
        return employee.department_id in (doc.department_ids or [])
    return False


def _announce(doc, version, new):
    if doc.audience == "hr":
        return
    title = (f"New document: {doc.title}" if new else f"Updated: {doc.title} (version {version.number})")
    body = "Please read and acknowledge it." if doc.requires_acknowledgement else None
    for e in audience_employees(doc):
        if e.user is not None and e.user.active:
            notify(e.user, title, body, link=f"/app/me/library/{doc.id}", icon="file-text")
    db.session.commit()


def library_for(employee):
    docs = db.session.scalars(select(Document).where(Document.status == "active")
                              .order_by(Document.title)).all()
    return [d for d in docs if visible_to(employee, d)]


def acknowledged(employee, version):
    if employee is None or version is None:
        return None
    return db.session.scalar(select(DocumentAcknowledgement).where(
        DocumentAcknowledgement.version_id == version.id, DocumentAcknowledgement.employee_id == employee.id))


def acknowledge(user, doc):
    emp = employee_of(user)
    if not visible_to(emp, doc):
        raise DocumentsError("This document isn't available to you.")
    if not doc.requires_acknowledgement:
        raise DocumentsError("This document doesn't need an acknowledgement.")
    if acknowledged(emp, doc.current_version):
        return
    db.session.add(DocumentAcknowledgement(organization_id=doc.organization_id, version_id=doc.current_version_id,
                                           employee_id=emp.id, user_id=user.id))
    audit.record("documents.acknowledged", target=emp, target_label=doc.title,
                 details={"version": doc.current_version.number})
    db.session.commit()


def pending_acknowledgements(employee):
    return [d for d in library_for(employee) if d.requires_acknowledgement and
            acknowledged(employee, d.current_version) is None]


def ack_stats(doc):
    if not doc.requires_acknowledgement or doc.current_version_id is None:
        return None
    people = audience_employees(doc)
    done = {a.employee_id: a for a in db.session.scalars(select(DocumentAcknowledgement).where(
        DocumentAcknowledgement.version_id == doc.current_version_id))}
    pending = [e for e in people if e.id not in done]
    return {"total": len(people), "done": len([e for e in people if e.id in done]), "pending": pending,
            "acks": done, "pct": round(100 * (len(people) - len(pending)) / len(people)) if people else 100}


def remind_acknowledgements(actor, doc):
    stats = ack_stats(doc)
    if not stats:
        raise DocumentsError("This document doesn't need acknowledgements.")
    sent = 0
    for e in stats["pending"]:
        key = f"ack:{doc.current_version_id}:{e.id}"
        if e.user is not None and e.user.active and _due(key, days=1):
            notify(e.user, f"Please acknowledge: {doc.title}", "Read it and confirm you have done so.",
                   link=f"/app/me/library/{doc.id}", icon="file-text")
            _mark(key)
            sent += 1
    audit.record("documents.ack_reminders_sent", target_label=doc.title, details={"sent": sent})
    db.session.commit()
    return sent


# ================================================================ letters: merge fields
FIELD_RE = re.compile(r"\{\{\s*([a-z_]+)\.([a-z_]+)\s*\}\}")
CUSTOM_RE = re.compile(r"^[a-z][a-z0-9_]{0,29}$")
SENSITIVE_FIELDS = {"employee.basic_salary"}

FIELDS = [
    ("employee.full_name", "Full name"), ("employee.first_name", "First name"), ("employee.last_name", "Surname"),
    ("employee.title", "Title (Mr, Mrs, Dr…)"), ("employee.salutation", "Salutation, e.g. Mr Mensah"),
    ("employee.employee_number", "Staff number"), ("employee.position", "Position"),
    ("employee.department", "Department"), ("employee.grade", "Job grade"),
    ("employee.employment_type", "Employment type"), ("employee.hire_date", "Date of appointment"),
    ("employee.probation_end_date", "Probation end date"), ("employee.supervisor", "Supervisor"),
    ("employee.address", "Residential address"), ("employee.digital_address", "GhanaPost GPS address"),
    ("employee.basic_salary", "Basic salary (monthly, restricted)"),
    ("organization.name", "Organization name"), ("organization.address", "Organization address"),
    ("organization.phone", "Organization phone"), ("organization.email", "Organization e-mail"),
    ("letter.date", "Date of the letter"), ("letter.reference", "Letter reference"),
]
FIELD_KEYS = {k for k, _ in FIELDS}


def template_fields(body, subject=""):
    """(known fields used, custom field names, unknown fields) in a template."""
    used, custom, unknown = [], [], []
    for scope, name in FIELD_RE.findall((subject or "") + "\n" + (body or "")):
        key = f"{scope}.{name}"
        if scope == "custom":
            if name not in custom:
                custom.append(name)
        elif key in FIELD_KEYS:
            if key not in used:
                used.append(key)
        elif key not in unknown:
            unknown.append(key)
    # anything that looks like a placeholder but isn't scope.name
    for bad in re.findall(r"\{\{(.*?)\}\}", (subject or "") + (body or "")):
        if not FIELD_RE.fullmatch("{{" + bad + "}}") and ("{{" + bad + "}}") not in unknown:
            unknown.append("{{" + bad.strip() + "}}")
    return used, custom, unknown


def _money(value, currency):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError):
        return ""
    sym = {"GHS": "GH₵", None: "GH₵", "": "GH₵", "USD": "US$", "EUR": "€", "GBP": "£"}.get(currency, f"{currency} ")
    return f"{sym}{amount:,.2f}"


def field_values(employee, org, reference=None, today=None):
    today = today or date.today()
    e = employee
    salutation = f"{e.title} {e.last_name}" if e.title else e.full_name
    grade = e.position.grade.name if (e.position is not None and getattr(e.position, "grade", None)) else ""
    return {
        "employee.full_name": e.full_name, "employee.first_name": e.first_name, "employee.last_name": e.last_name,
        "employee.title": e.title or "", "employee.salutation": salutation,
        "employee.employee_number": e.employee_number, "employee.position": e.position.title if e.position else "",
        "employee.department": e.department.name if e.department else "", "employee.grade": grade,
        "employee.employment_type": LABELS["employment_type"].get(e.employment_type, e.employment_type or ""),
        "employee.hire_date": _long(e.hire_date), "employee.probation_end_date": _long(e.probation_end_date),
        "employee.supervisor": e.supervisor.full_name if e.supervisor else "",
        "employee.address": e.residential_address or "", "employee.digital_address": e.digital_address or "",
        "employee.basic_salary": _money(e.basic_salary, e.salary_currency) if e.basic_salary else "",
        "organization.name": org.name, "organization.address": org.address or "",
        "organization.phone": org.phone or "", "organization.email": org.email or "",
        "letter.date": _long(today), "letter.reference": reference or "(assigned when issued)",
    }


def render(text, values, custom):
    def sub(m):
        scope, name = m.group(1), m.group(2)
        if scope == "custom":
            return custom.get(name, "")
        return values.get(f"{scope}.{name}", m.group(0))
    return FIELD_RE.sub(sub, text or "")


def save_template(actor, t, values, new):
    name = (values.get("name") or "").strip()
    subject = (values.get("subject") or "").strip()
    body = (values.get("body") or "").replace("\r\n", "\n").strip()
    if not name:
        raise DocumentsError("Enter a name.", "name")
    if not subject:
        raise DocumentsError("Enter the subject line.", "subject")
    if not body:
        raise DocumentsError("Write the letter.", "body")
    if len(body) > 20000:
        raise DocumentsError("Keep the letter under 20,000 characters.", "body")
    if values.get("kind") not in dict(LETTER_KINDS):
        raise DocumentsError("Choose a type.", "kind")
    _, _, unknown = template_fields(body, subject)
    if unknown:
        raise DocumentsError("Unknown merge field" + ("s" if len(unknown) > 1 else "") + ": " + ", ".join(unknown)
                             + ". Use the fields listed beside the editor, or {{ custom.name }} for a value you "
                               "type when generating.", "body")
    dup = db.session.scalar(select(LetterTemplate.id).where(func.lower(LetterTemplate.name) == name.lower(),
                                                            LetterTemplate.id != (t.id or 0)))
    if dup:
        raise DocumentsError("A template with this name already exists.", "name")
    t.name, t.subject, t.body, t.kind = name[:120], subject[:200], body, values["kind"]
    t.signatory_name = (values.get("signatory_name") or "").strip()[:120] or None
    t.signatory_title = (values.get("signatory_title") or "").strip()[:120] or None
    t.requires_signature = bool(values.get("requires_signature"))
    t.share_with_employee = bool(values.get("share_with_employee"))
    if new:
        db.session.add(t)
    audit.record("documents.template_saved", target_label=t.name, details={"new": new})
    db.session.commit()
    return t


STANDARD_TEMPLATES = [
    {
        "name": "Appointment letter", "kind": "appointment", "requires_signature": True,
        "subject": "Offer of appointment — {{ employee.position }}",
        "body": """Dear {{ employee.salutation }},

We are pleased to offer you appointment as {{ employee.position }} in the {{ employee.department }} department of {{ organization.name }}, with effect from {{ employee.hire_date }}.

1. Probation. Your appointment is subject to a probationary period ending on {{ employee.probation_end_date }}. Your appointment will be confirmed in writing if your performance and conduct are satisfactory.

2. Salary. Your basic salary will be {{ employee.basic_salary }} per month, paid monthly in arrears and subject to statutory deductions, including PAYE income tax and your SSNIT contribution.

3. Hours and leave. Your normal working hours and annual leave will be in accordance with company policy and the Labour Act, 2003 (Act 651).

4. Notice. After confirmation, either party may end this appointment by giving {{ custom.notice_period }} notice in writing, or pay in lieu of notice.

5. Conduct. You will be bound by the company's policies, the employee handbook and the code of conduct, as amended from time to time.

If you accept this offer on these terms, please sign below.

We look forward to working with you.""",
    },
    {
        "name": "Confirmation of appointment", "kind": "confirmation",
        "subject": "Confirmation of appointment",
        "body": """Dear {{ employee.salutation }},

Following a review of your performance during your probationary period, we are pleased to confirm your appointment as {{ employee.position }} with effect from {{ custom.effective_date }}.

All other terms and conditions of your appointment remain unchanged.

Congratulations, and thank you for your contribution so far.""",
    },
    {
        "name": "Promotion letter", "kind": "promotion",
        "subject": "Promotion to {{ custom.new_position }}",
        "body": """Dear {{ employee.salutation }},

We are pleased to inform you that management has approved your promotion from {{ employee.position }} to {{ custom.new_position }}, with effect from {{ custom.effective_date }}.

Your new basic salary will be {{ custom.new_salary }} per month. All other terms and conditions of your appointment remain unchanged.

Congratulations on this well-deserved promotion.""",
    },
    {
        "name": "Transfer letter", "kind": "transfer",
        "subject": "Transfer to {{ custom.new_location }}",
        "body": """Dear {{ employee.salutation }},

This is to inform you that you have been transferred from the {{ employee.department }} department to {{ custom.new_location }}, with effect from {{ custom.effective_date }}.

You will report to {{ custom.new_supervisor }}. Please hand over your current responsibilities to your supervisor before the effective date.

All other terms and conditions of your appointment remain unchanged.""",
    },
    {
        "name": "Salary adjustment", "kind": "salary",
        "subject": "Adjustment of salary",
        "body": """Dear {{ employee.salutation }},

We are pleased to inform you that your basic salary has been adjusted to {{ custom.new_salary }} per month with effect from {{ custom.effective_date }}.

{{ custom.reason }}

All other terms and conditions of your appointment remain unchanged.""",
    },
    {
        "name": "Introduction / employment verification", "kind": "introduction", "share_with_employee": True,
        "subject": "To whom it may concern — {{ employee.full_name }}",
        "body": """This is to confirm that {{ employee.full_name }} (staff number {{ employee.employee_number }}) has been employed by {{ organization.name }} since {{ employee.hire_date }} and currently holds the position of {{ employee.position }} in the {{ employee.department }} department.

This letter is issued at the employee's request for the purpose of {{ custom.purpose }}, and carries no liability on the part of the company.

For further verification, please contact the Human Resources office on {{ organization.phone }} or {{ organization.email }}.""",
    },
    {
        "name": "Acceptance of resignation", "kind": "resignation_acceptance",
        "subject": "Acceptance of resignation",
        "body": """Dear {{ employee.salutation }},

We acknowledge receipt of your letter of resignation dated {{ custom.resignation_date }}, and accept your resignation. Your last working day will be {{ custom.last_day }}.

Please hand over all company property, documents and access cards to your supervisor before your last day. Your final entitlements will be computed and paid in accordance with your conditions of service.

We thank you for your service and wish you every success in the future.""",
    },
]


def install_standard_templates(actor, org):
    existing = {n.lower() for n in db.session.scalars(select(LetterTemplate.name))}
    added = 0
    for t in STANDARD_TEMPLATES:
        if t["name"].lower() in existing:
            continue
        db.session.add(LetterTemplate(organization_id=org.id, name=t["name"], kind=t["kind"], subject=t["subject"],
                                      body=t["body"], requires_signature=t.get("requires_signature", False),
                                      share_with_employee=t.get("share_with_employee", True),
                                      signatory_name=actor.full_name, signatory_title="Human Resources"))
        added += 1
    audit.record("documents.templates_installed", details={"added": added})
    db.session.commit()
    return added


# ================================================================ letters: generation
def _canonical(content):
    return json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def letter_hash(content):
    return hashlib.sha256(_canonical(content)).hexdigest()


def _next_letter_reference(year):
    prefix = f"LTR/{year}/"
    n = db.session.scalar(select(func.count(GeneratedLetter.id)).where(GeneratedLetter.reference.like(prefix + "%")))
    return f"{prefix}{n + 1:04d}"


def preview(actor, org, template, employee, custom, *, subject=None, body=None):
    """Render without saving. Returns (subject, body, warnings)."""
    subject = template.subject if subject is None else subject
    body = template.body if body is None else body
    used, custom_names, unknown = template_fields(body, subject)
    if unknown:
        raise DocumentsError("Unknown merge field" + ("s" if len(unknown) > 1 else "") + ": " + ", ".join(unknown),
                             "body")
    if any(f in SENSITIVE_FIELDS for f in used) and not actor.has_permission("employees.sensitive"):
        raise DocumentsError("This letter includes the employee's salary. You need access to restricted employee "
                             "fields to generate it.")
    values = field_values(employee, org)
    custom = {k: (custom.get(k) or "").strip()[:500] for k in custom_names}
    warnings = [dict(FIELDS)[f] for f in used if f not in ("letter.reference",) and not values.get(f)]
    warnings += [f"“{k.replace('_', ' ')}” (typed value)" for k in custom_names if not custom.get(k)]
    return render(subject, values, custom), render(body, values, custom), warnings


def issue_letter(actor, org, template, employee, custom, *, subject=None, body=None, signatory_name=None,
                 signatory_title=None, share=True):
    if employee is None:
        raise DocumentsError("Choose an employee.", "employee_id")
    used, custom_names, _ = template_fields(body if body is not None else template.body,
                                            subject if subject is not None else template.subject)
    missing = [k for k in custom_names if not (custom.get(k) or "").strip()]
    if missing:
        raise DocumentsError("Fill in: " + ", ".join(k.replace("_", " ") for k in missing) + ".", "custom")
    signatory_name = (signatory_name or template.signatory_name or "").strip()
    signatory_title = (signatory_title or template.signatory_title or "").strip()
    if not signatory_name or not signatory_title:
        raise DocumentsError("Enter the signatory's name and title.", "signatory_name")
    today = date.today()
    reference = _next_letter_reference(today.year)
    values = field_values(employee, org, reference=reference, today=today)
    if any(f in SENSITIVE_FIELDS for f in used) and not actor.has_permission("employees.sensitive"):
        raise DocumentsError("This letter includes the employee's salary. You need access to restricted employee "
                             "fields to generate it.")
    custom = {k: (custom.get(k) or "").strip()[:500] for k in custom_names}
    content = {
        "subject": render(subject if subject is not None else template.subject, values, custom)[:200],
        "body": render(body if body is not None else template.body, values, custom),
        "date": today.isoformat(), "reference": reference,
        "org": {"name": org.name, "address": org.address, "phone": org.phone, "email": org.email},
        "to": {"name": employee.full_name, "title": employee.title, "number": employee.employee_number,
               "position": employee.position.title if employee.position else None,
               "department": employee.department.name if employee.department else None,
               "address": employee.residential_address, "digital_address": employee.digital_address},
        "signatory": {"name": signatory_name[:120], "title": signatory_title[:120]},
        "template": template.name,
    }
    letter = GeneratedLetter(organization_id=org.id, reference=reference, employee_id=employee.id,
                             template_id=template.id, kind=template.kind, content=content,
                             sha256=letter_hash(content), shared_with_employee=bool(share), issued_by_id=actor.id)
    db.session.add(letter)
    db.session.flush()
    audit.record("documents.letter_issued", target=employee, target_label=reference,
                 details={"template": template.name, "shared": bool(share)})
    if share and employee.user is not None and employee.user.active:
        notify(employee.user, f"New letter: {content['subject']}", reference, link=f"/app/me/letters/{letter.id}",
               icon="file-text")
    db.session.commit()
    return letter


def void_letter(actor, letter, reason):
    reason = (reason or "").strip()
    if not reason:
        raise DocumentsError("Give a reason.", "reason")
    if letter.voided_at:
        raise DocumentsError("This letter is already void.")
    letter.voided_at, letter.void_reason = utcnow(), reason[:500]
    for r in letter.signature_requests.filter(SignatureRequest.status == "pending"):
        r.status, r.closed_at = "cancelled", utcnow()
        r.decline_reason = "The letter was voided."
    audit.record("documents.letter_voided", target=letter.employee, target_label=letter.reference)
    db.session.commit()


def verify_letter(letter):
    return letter_hash(letter.content) == letter.sha256


# ================================================================ signatures
def _target_hash(req):
    if req.letter_id:
        return letter_hash(req.letter.content)
    return hashlib.sha256(read_file(req.employee_document.file)).hexdigest()


def request_signature(actor, org, *, employee, letter=None, employee_document=None, message=None,
                      days=SIGN_DAYS_DEFAULT, provider="internal"):
    if (letter is None) == (employee_document is None):
        raise DocumentsError("Choose one document to sign.")
    target = letter or employee_document
    if target.employee_id != employee.id:
        raise DocumentsError("That document belongs to another employee.")
    if letter is not None and letter.voided_at:
        raise DocumentsError("This letter has been voided.")
    if employee.user is None or not employee.user.active:
        raise DocumentsError(f"{employee.full_name} has no active HRMaster+ login, so they can't sign "
                             "electronically. Print the document for a handwritten signature, or invite them first.")
    p = esign.get(provider)
    if not p.available():
        raise DocumentsError(p.unavailable_reason(), "provider")
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = SIGN_DAYS_DEFAULT
    if not 1 <= days <= 90:
        raise DocumentsError("Allow between 1 and 90 days to sign.", "days")
    col = SignatureRequest.letter_id if letter is not None else SignatureRequest.employee_document_id
    pending = db.session.scalars(select(SignatureRequest).where(col == target.id,
                                                                SignatureRequest.status == "pending")).all()
    if any(r.effective_status == "pending" for r in pending):
        raise DocumentsError("This document is already waiting for a signature.")
    if employee_document is not None and not employee_document.shared_with_employee:
        employee_document.shared_with_employee = True  # they must be able to read what they sign
    title = letter.subject if letter is not None else employee_document.title
    req = SignatureRequest(organization_id=org.id, letter_id=letter.id if letter else None,
                           employee_document_id=employee_document.id if employee_document else None,
                           employee_id=employee.id, title=title[:200], message=(message or "").strip()[:1000] or None,
                           provider=p.key, status="pending", requested_by_id=actor.id,
                           expires_on=date.today() + timedelta(days=days))
    req.letter, req.employee_document = letter, employee_document
    req.document_sha256 = _target_hash(req)
    db.session.add(req)
    db.session.flush()
    req.provider_ref = p.send(req)
    audit.record("documents.signature_requested", target=employee, target_label=title[:120],
                 details={"provider": p.key, "sha256": req.document_sha256[:16], "expires": req.expires_on.isoformat()})
    notify(employee.user, f"Please sign: {title}", f"By {req.expires_on:%d %b %Y}", link=f"/app/me/sign/{req.id}",
           icon="pen-line")
    db.session.commit()
    return req


def mark_viewed(user, req):
    if req.viewed_at is None and req.employee.user_id == user.id:
        req.viewed_at = utcnow()
        audit.record("documents.signature_viewed", target=req.employee, target_label=req.title[:120])
        db.session.commit()


def _norm(name):
    return " ".join((name or "").lower().replace(".", " ").split())


def name_matches(typed, employee):
    t = _norm(typed)
    options = {_norm(employee.full_name), _norm(f"{employee.first_name} {employee.last_name}"),
               _norm(" ".join(filter(None, [employee.title, employee.first_name, employee.last_name]))),
               _norm(" ".join(filter(None, [employee.first_name, employee.middle_name, employee.last_name])))}
    return t in options


def sign(user, req, *, typed_name, password, agree, ip=None, user_agent=None):
    from app.services.recruitment import ip_hash
    if req.employee.user_id != user.id:
        raise DocumentsError("Only the employee can sign this document.")
    status = req.effective_status
    if status != "pending":
        raise DocumentsError(f"This request is {dict([('signed', 'already signed'), ('declined', 'declined'), ('cancelled', 'cancelled'), ('expired', 'expired')])[status]}.")
    if not agree:
        raise DocumentsError("Confirm that you have read the document and agree to sign it electronically.", "agree")
    if not name_matches(typed_name, req.employee):
        raise DocumentsError(f"Type your full name as it appears on your record ({req.employee.full_name}).",
                             "typed_name")
    if not password or not user.check_password(password):
        audit.record("documents.signature_password_failed", target=req.employee, target_label=req.title[:120])
        db.session.commit()
        raise DocumentsError("That password isn't right.", "password")
    current = _target_hash(req)
    if current != req.document_sha256:
        audit.record("documents.signature_integrity_failed", target=req.employee, target_label=req.title[:120])
        db.session.commit()
        raise DocumentsError("This document has changed since the request was made, so it can't be signed. "
                             "Ask HR to send it again.")
    req.status, req.signed_at, req.closed_at = "signed", utcnow(), utcnow()
    req.signer_name, req.signer_user_id = typed_name.strip()[:160], user.id
    req.evidence = {"method": "Password re-entered and full name typed in the signer's own account",
                    "sha256_at_signing": current, "ip_hash": ip_hash(ip) if ip else None,
                    "user_agent": (user_agent or "")[:250], "signed_at": req.signed_at.isoformat(),
                    "account_email": user.email}
    audit.record("documents.signed", target=req.employee, target_label=req.title[:120],
                 details={"sha256": current[:16]})
    if req.requested_by is not None and req.requested_by.active:
        notify(req.requested_by, f"Signed: {req.title}", req.employee.full_name, link=f"/app/documents/signatures/"
                                                                                       f"{req.id}", icon="pen-line")
    db.session.commit()


def decline(user, req, reason):
    if req.employee.user_id != user.id:
        raise DocumentsError("Only the employee can decline.")
    if req.effective_status != "pending":
        raise DocumentsError("This request is no longer open.")
    reason = (reason or "").strip()
    if not reason:
        raise DocumentsError("Tell HR why you are declining.", "reason")
    req.status, req.decline_reason, req.closed_at = "declined", reason[:1000], utcnow()
    audit.record("documents.signature_declined", target=req.employee, target_label=req.title[:120])
    if req.requested_by is not None and req.requested_by.active:
        notify(req.requested_by, f"Declined: {req.title}", req.employee.full_name,
               link=f"/app/documents/signatures/{req.id}", icon="pen-line")
    db.session.commit()


def cancel_request(actor, req, reason=None):
    if req.effective_status != "pending":
        raise DocumentsError("Only pending requests can be cancelled.")
    esign.get(req.provider).cancel(req)
    req.status, req.closed_at = "cancelled", utcnow()
    req.decline_reason = (reason or "").strip()[:1000] or "Cancelled by HR."
    audit.record("documents.signature_cancelled", target=req.employee, target_label=req.title[:120])
    db.session.commit()


def verify_request(req):
    """Recompute the document's fingerprint now and compare with the one fixed at request time."""
    try:
        now = _target_hash(req)
    except Exception:  # file missing from storage
        now = None
    return {"now": now, "matches": now == req.document_sha256}


def my_signature_requests(employee):
    return db.session.scalars(select(SignatureRequest).where(SignatureRequest.employee_id == employee.id)
                              .order_by(SignatureRequest.requested_at.desc())).all()


def signature_for_letter(letter):
    return db.session.scalar(select(SignatureRequest).where(SignatureRequest.letter_id == letter.id,
                                                            SignatureRequest.status == "signed"))


# ================================================================ expiry hub & reminders
def expiring(days=EXPIRY_WINDOW_DAYS, today=None):
    today = today or date.today()
    horizon = today + timedelta(days=days)
    items = []
    current = Employee.employment_status.in_(CURRENT_STATUSES)
    for d in db.session.scalars(select(EmployeeDocument).join(Employee).where(
            current, EmployeeDocument.expiry_date.is_not(None), EmployeeDocument.expiry_date <= horizon)):
        items.append({"key": f"employee_document:{d.id}", "kind": "Employee document", "icon": "file-text",
                      "title": d.title, "employee": d.employee, "date": d.expiry_date,
                      "url": f"/app/employees/{d.employee_id}?tab=documents", "what": "expires"})
    for c in db.session.scalars(select(EmploymentContract).join(Employee).where(
            current, EmploymentContract.status == "active", EmploymentContract.end_date.is_not(None),
            EmploymentContract.end_date <= horizon)):
        items.append({"key": f"contract:{c.id}", "kind": "Contract", "icon": "file-signature",
                      "title": f"{c.type_label} contract" + (f" {c.reference}" if c.reference else ""),
                      "employee": c.employee, "date": c.end_date,
                      "url": f"/app/employees/{c.employee_id}?tab=employment", "what": "ends"})
    for e in db.session.scalars(select(Employee).where(Employee.employment_status == "probation",
                                                       Employee.probation_end_date.is_not(None),
                                                       Employee.probation_end_date <= horizon)):
        items.append({"key": f"probation:{e.id}", "kind": "Probation", "icon": "user-check",
                      "title": "Probation review", "employee": e, "date": e.probation_end_date,
                      "url": f"/app/employees/{e.id}?tab=employment", "what": "ends"})
    for doc in db.session.scalars(select(Document).where(Document.status == "active",
                                                         Document.review_date.is_not(None),
                                                         Document.review_date <= horizon)):
        items.append({"key": f"library_review:{doc.id}", "kind": "Policy review", "icon": "book-open",
                      "title": doc.title, "employee": None, "date": doc.review_date,
                      "url": f"/app/documents/library/{doc.id}", "what": "review due"})
    for r in db.session.scalars(select(SignatureRequest).where(SignatureRequest.status == "pending",
                                                               SignatureRequest.expires_on <= today + timedelta(days=3))):
        items.append({"key": f"signature:{r.id}", "kind": "Signature", "icon": "pen-line", "title": r.title,
                      "employee": r.employee, "date": r.expires_on, "url": f"/app/documents/signatures/{r.id}",
                      "what": "request expires"})
    for it in items:
        it["days"] = (it["date"] - today).days
    return sorted(items, key=lambda i: (i["date"], i["kind"]))


def _due(key, days=REMIND_EVERY_DAYS):
    row = db.session.scalar(select(ReminderLog).where(ReminderLog.item_key == key))
    if row is None:
        return True
    sent = row.sent_at if row.sent_at.tzinfo else row.sent_at.replace(tzinfo=timezone.utc)
    return sent <= datetime.now(timezone.utc) - timedelta(days=days)


def _mark(key):
    from app.tenancy import current_tenant_id
    row = db.session.scalar(select(ReminderLog).where(ReminderLog.item_key == key))
    if row is None:
        db.session.add(ReminderLog(organization_id=current_tenant_id(), item_key=key, sent_at=utcnow()))
    else:
        row.sent_at = utcnow()


def send_reminders(org, actor=None, today=None):
    """Remind HR (one digest) and employees (their own expiring documents). Safe to run daily."""
    today = today or date.today()
    window = [i for i in expiring(30, today) if i["kind"] != "Signature" or i["days"] >= 0]
    fresh = [i for i in window if _due(i["key"])]
    told_employees = 0
    for i in fresh:
        emp = i["employee"]
        if i["kind"] == "Employee document" and emp is not None and emp.user is not None and emp.user.active:
            when = "has expired" if i["days"] < 0 else f"expires on {i['date']:%d %b %Y}"
            notify(emp.user, f"Your {i['title']} {when}", "Please upload the renewed document or contact HR.",
                   link="/app/me/documents", icon="file-text")
            told_employees += 1
        if i["kind"] == "Signature" and emp is not None and emp.user is not None and emp.user.active:
            notify(emp.user, f"Reminder: please sign {i['title']}", f"The request expires on {i['date']:%d %b %Y}.",
                   link=i["url"].replace("/app/documents/signatures/", "/app/me/sign/"), icon="pen-line")
            told_employees += 1
        _mark(i["key"])
    if fresh:
        overdue = sum(1 for i in fresh if i["days"] < 0)
        for u in hr_users():
            notify(u, f"{len(fresh)} document{'s' if len(fresh) != 1 else ''} need attention",
                   (f"{overdue} already past their date. " if overdue else "") + "Open the expiry list for details.",
                   link="/app/documents/expiring", icon="calendar-clock")
    audit.record("documents.reminders_sent", actor=actor, details={"items": len(fresh), "employees": told_employees,
                                                                   "manual": actor is not None})
    db.session.commit()
    return {"items": len(fresh), "employees": told_employees, "in_window": len(window)}


def overview():
    today = date.today()
    exp = expiring()
    pending = db.session.scalars(select(SignatureRequest).where(SignatureRequest.status == "pending")).all()
    return {
        "expiring": exp, "overdue": [i for i in exp if i["days"] < 0],
        "pending_signatures": [r for r in pending if r.effective_status == "pending"],
        "recent_letters": db.session.scalars(select(GeneratedLetter).order_by(GeneratedLetter.issued_at.desc())
                                             .limit(6)).all(),
        "library": db.session.scalar(select(func.count(Document.id)).where(Document.status == "active")),
        "templates": db.session.scalar(select(func.count(LetterTemplate.id)).where(LetterTemplate.active.is_(True))),
        "review_due": db.session.scalars(select(Document).where(Document.status == "active",
                                                                Document.review_date <= today)).all(),
    }
