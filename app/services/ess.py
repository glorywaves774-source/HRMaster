"""Employee self-service (Stage 9): profile change requests, HR requests and letters, employee
document uploads and announcements.

Principles:

* Employees never change their own record directly. They submit a change request; HR approves
  it, and only then is the employee record updated. Bank details need an approver who can see
  restricted data, and supporting evidence.
* Nobody can approve or process their own request.
* Issued letters are frozen (snapshotted) with a reference number, so a letter can always be
  reproduced exactly as issued.
"""
import re
from datetime import date

from flask import current_app
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import Announcement, AnnouncementRead, Employee, EmployeeDocument, HRRequest, ProfileChangeRequest, User
from app.models.employee import LABELS, MARITAL_STATUSES
from app.models.ess import (FIELD_LABELS, NAME_FIELDS, PROFILE_SECTIONS, REQUEST_KINDS, SENSITIVE_FIELDS)
from app.models.payroll import MOMO_NETWORKS, PAYMENT_METHODS
from app.services import audit
from app.services.notifications import notify
from app.storage import UploadError, save_file, sniff_document

PHONE_RE = re.compile(r"^[0-9+()\-\s]{7,20}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
GPS_RE = re.compile(r"^([A-Z]{2})-?(\d{3,4})-?(\d{4})$", re.I)
TITLES = ("Mr", "Mrs", "Ms", "Miss", "Dr", "Prof", "Rev", "Hon")
EMPLOYEE_DOC_CATEGORIES = ("cv", "certificate", "identification", "medical", "other")


class ESSError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def handlers(org, sensitive=False, exclude_user_id=None):
    users = db.session.scalars(select(User).where(User.organization_id == org.id, User.active.is_(True)))
    return [u for u in users if u.has_permission("requests.manage")
            and (not sensitive or u.has_permission("employees.sensitive")) and u.id != exclude_user_id]


def _save_attachment(actor, org_id, upload, category):
    data = upload.read()
    try:
        ctype, _ = sniff_document(data, upload.filename or "", current_app.config["DOCUMENT_MAX_BYTES"])
    except UploadError as e:
        raise ESSError(str(e), "attachment")
    return save_file(organization_id=org_id, category=category, filename=upload.filename, content_type=ctype,
                     data=data, uploaded_by_id=actor.id)


# ================================================================ profile changes
def current_values(emp, section):
    return {f: getattr(emp, f) for f in PROFILE_SECTIONS[section][2]}


def display_value(field, value):
    if value in (None, ""):
        return "—"
    if field == "marital_status":
        return LABELS["marital_status"].get(value, value)
    if field == "payment_method":
        return dict(PAYMENT_METHODS).get(value, value)
    if field == "mobile_money_network":
        return dict(MOMO_NETWORKS).get(value, value)
    return str(value)


def mask(field, value):
    if field in SENSITIVE_FIELDS and value:
        return "•••• " + str(value)[-4:]
    return display_value(field, value)


def pending_change(emp, section):
    return db.session.scalar(select(ProfileChangeRequest).where(
        ProfileChangeRequest.employee_id == emp.id, ProfileChangeRequest.section == section,
        ProfileChangeRequest.status == "pending"))


def _clean(field, value):
    v = (value or "").strip() if isinstance(value, str) or value is None else value
    v = v or None
    if v is None:
        return None
    if field in ("phone", "alt_phone", "emergency_contact_phone") and not PHONE_RE.match(v):
        raise ESSError("Enter a valid phone number.", field)
    if field == "mobile_money_number" and not re.match(r"^\+?[0-9 ]{9,16}$", v):
        raise ESSError("Enter a valid mobile money number.", field)
    if field == "email":
        if not EMAIL_RE.match(v) or len(v) > 255:
            raise ESSError("Enter a valid email address.", field)
        v = v.lower()
    if field == "digital_address":
        m = GPS_RE.match(v.replace(" ", ""))
        if not m:
            raise ESSError("Enter a GhanaPost digital address like GA-123-4567.", field)
        v = "-".join(m.groups()).upper()
    if field == "title" and v not in TITLES:
        raise ESSError("Choose a title.", field)
    if field == "marital_status" and v not in dict(MARITAL_STATUSES):
        raise ESSError("Choose a marital status.", field)
    if field == "payment_method" and v not in dict(PAYMENT_METHODS):
        raise ESSError("Choose how you are paid.", field)
    if field == "mobile_money_network" and v not in dict(MOMO_NETWORKS):
        raise ESSError("Choose a network.", field)
    if field == "bank_account_number":
        v = re.sub(r"\s+", "", v)
        if not re.match(r"^[0-9A-Za-z-]{6,34}$", v):
            raise ESSError("Enter a valid account number.", field)
    limits = {"residential_address": 500, "first_name": 80, "middle_name": 80, "last_name": 80,
              "emergency_contact_name": 160, "emergency_contact_relationship": 60, "bank_name": 120,
              "bank_branch": 120}
    if field in limits and len(v) > limits[field]:
        raise ESSError(f"Use at most {limits[field]} characters.", field)
    return v


def request_profile_change(actor, emp, org, section, values, note=None, attachment=None):
    if section not in PROFILE_SECTIONS:
        raise ESSError("Unknown section.")
    if emp.user_id != actor.id:
        raise ESSError("You can only request changes to your own record.")
    if pending_change(emp, section):
        raise ESSError("You already have a pending change for this section. Cancel it first to submit a new one.")
    label, _icon, fields, sensitive, attachment_required = PROFILE_SECTIONS[section]
    cleaned = {f: _clean(f, values.get(f)) for f in fields}
    if section == "personal":
        for f in ("first_name", "last_name"):
            if not cleaned[f]:
                raise ESSError("This field is required.", f)
    if section == "bank":
        method = cleaned["payment_method"] or "bank"
        cleaned["payment_method"] = method
        if method == "bank":
            if not cleaned["bank_name"]:
                raise ESSError("Enter the bank name.", "bank_name")
            if not cleaned["bank_account_number"]:
                raise ESSError("Enter the account number.", "bank_account_number")
            cleaned["mobile_money_network"] = cleaned["mobile_money_number"] = None
        elif method == "mobile_money":
            if not cleaned["mobile_money_network"]:
                raise ESSError("Choose a network.", "mobile_money_network")
            if not cleaned["mobile_money_number"]:
                raise ESSError("Enter the mobile money number.", "mobile_money_number")
            cleaned["bank_name"] = cleaned["bank_branch"] = cleaned["bank_account_number"] = None
        else:
            for f in ("bank_name", "bank_branch", "bank_account_number", "mobile_money_network",
                      "mobile_money_number"):
                cleaned[f] = None
    current = current_values(emp, section)
    changes = {f: {"old": current[f], "new": cleaned[f]} for f in fields if (current[f] or None) != cleaned[f]}
    if not changes:
        raise ESSError("Nothing has changed.")
    has_file = attachment is not None and getattr(attachment, "filename", "")
    if (attachment_required or NAME_FIELDS & changes.keys()) and not has_file:
        what = "a bank statement or letter showing the account" if section == "bank" else \
            "evidence of the name change (e.g. marriage certificate or statutory declaration)"
        raise ESSError(f"Attach {what}.", "attachment")
    f = _save_attachment(actor, emp.organization_id, attachment, "profile_change") if has_file else None
    req = ProfileChangeRequest(employee_id=emp.id, requested_by_id=actor.id, section=section, changes=changes,
                               note=(note or "").strip()[:500] or None, attachment_file_id=f.id if f else None,
                               status="pending")
    db.session.add(req)
    db.session.flush()
    audit.record("ess.profile_change_requested", target=emp, target_label=emp.full_name,
                 details={"section": section, "fields": sorted(changes)})
    for u in handlers(org, sensitive=sensitive, exclude_user_id=actor.id):
        notify(u, f"{emp.full_name} asked to update their {label.lower()}", None,
               link=f"/app/requests/profile/{req.id}", icon="user-pen", category="approvals")
    db.session.commit()
    return req


def can_decide_profile(user, req):
    if req.status != "pending" or not user.has_permission("requests.manage"):
        return False
    if req.employee.user_id == user.id:
        return False
    return not req.needs_sensitive or user.has_permission("employees.sensitive")


def decide_profile(actor, req, approve, note=None):
    if not can_decide_profile(actor, req):
        raise ESSError("You cannot decide this request.")
    note = (note or "").strip()[:500] or None
    emp = req.employee
    if not approve and not note:
        raise ESSError("Give a reason so the employee knows what to fix.", "note")
    conflicts = []
    if approve:
        for field, ch in req.changes.items():
            if (getattr(emp, field) or None) != (ch["old"] or None):
                conflicts.append(field)
            setattr(emp, field, ch["new"])
        if req.section == "bank":
            from app.services.payroll import _flag_open_runs
            _flag_open_runs(emp.id, date.today())
    req.status = "approved" if approve else "rejected"
    req.decided_by_id, req.decided_at, req.decision_note = actor.id, func.now(), note
    audit.record(f"ess.profile_change_{req.status}", target=emp, target_label=emp.full_name,
                 details={"section": req.section, "fields": sorted(req.changes), "overwrote_newer": conflicts})
    if emp.user and emp.user.active:
        if approve:
            notify(emp.user, f"Your {req.section_label.lower()} change was approved",
                   "Your bank details were changed. If you did not ask for this, contact HR immediately."
                   if req.section == "bank" else None, link="/app/me/profile", icon="check")
        else:
            notify(emp.user, f"Your {req.section_label.lower()} change was not approved", note,
                   link="/app/me/profile", icon="x")
    db.session.commit()
    return conflicts


def cancel_profile_change(actor, req):
    if req.employee.user_id != actor.id or req.status != "pending":
        raise ESSError("This request can't be cancelled.")
    req.status = "cancelled"
    audit.record("ess.profile_change_cancelled", target=req.employee, target_label=req.employee.full_name,
                 details={"section": req.section})
    db.session.commit()


def profile_requests_for(emp, limit=20):
    return list(db.session.scalars(select(ProfileChangeRequest).where(ProfileChangeRequest.employee_id == emp.id)
                                   .order_by(ProfileChangeRequest.created_at.desc()).limit(limit)))


# ================================================================ HR requests & letters
def submit_request(actor, emp, org, kind, *, subject=None, addressee=None, purpose=None, details=None):
    if kind not in REQUEST_KINDS:
        raise ESSError("Choose a request type.", "kind")
    if emp.user_id != actor.id:
        raise ESSError("You can only make requests for yourself.")
    subject, addressee, purpose, details = (
        (v or "").strip() or None for v in (subject, addressee, purpose, details))
    if kind == "introduction_letter" and not addressee:
        raise ESSError("Who should the letter be addressed to?", "addressee")
    if kind in ("employment_letter", "salary_letter", "introduction_letter") and not purpose:
        raise ESSError("Say what the letter is for.", "purpose")
    if kind in ("document_copy", "general") and not details:
        raise ESSError("Tell HR what you need.", "details")
    if kind == "general" and not subject:
        raise ESSError("Add a subject.", "subject")
    open_count = db.session.scalar(select(func.count(HRRequest.id)).where(
        HRRequest.employee_id == emp.id, HRRequest.status == "open"))
    if open_count >= 10:
        raise ESSError("You have 10 open requests. Wait for HR to respond or cancel one first.")
    req = HRRequest(employee_id=emp.id, requested_by_id=actor.id, kind=kind, subject=subject,
                    addressee=addressee, purpose=purpose, details=details, status="open")
    db.session.add(req)
    db.session.flush()
    audit.record("ess.request_submitted", target=emp, target_label=emp.full_name, details={"kind": kind})
    for u in handlers(org, sensitive=req.needs_sensitive, exclude_user_id=actor.id):
        notify(u, f"New request from {emp.full_name}", req.title, link=f"/app/requests/hr/{req.id}", icon="inbox",
               category="approvals")
    db.session.commit()
    return req


def can_handle(user, req):
    if not user.has_permission("requests.manage") or req.employee.user_id == user.id:
        return False
    return not req.needs_sensitive or user.has_permission("employees.sensitive")


def can_view_request(user, req):
    return req.employee.user_id == user.id or (user.has_permission("requests.manage") and
                                                (not req.needs_sensitive or user.has_permission("employees.sensitive")))


def letter_data(req, org, *, signatory_name, signatory_title, extra=None, issued=None, reference="DRAFT"):
    emp = req.employee
    if req.kind == "salary_letter" and not emp.basic_salary:
        raise ESSError("This employee has no basic salary recorded, so a salary letter can't be issued.")
    current = emp.employment_status in ("probation", "active", "suspended")
    data = {
        "kind": req.kind, "reference": reference, "issued": (issued or date.today()).isoformat(),
        "org_name": org.name, "org_address": org.address, "org_phone": org.phone, "org_email": org.email,
        "addressee": req.addressee or "To whom it may concern", "purpose": req.purpose,
        "employee_name": emp.full_name, "employee_title": emp.title, "employee_number": emp.employee_number,
        "position": emp.position.title if emp.position else None,
        "department": emp.department.name if emp.department else None,
        "employment_type": LABELS["employment_type"].get(emp.employment_type, emp.employment_type),
        "hire_date": emp.hire_date.isoformat(), "current": current,
        "exit_date": emp.exit_date.isoformat() if emp.exit_date else None,
        "signatory_name": signatory_name.strip(), "signatory_title": signatory_title.strip(),
        "extra": (extra or "").strip() or None,
    }
    if req.kind == "salary_letter":
        data["salary"] = str(emp.basic_salary)
        data["currency"] = emp.salary_currency or org.currency
    return data


def _next_reference(year):
    prefix = f"HR/{year}/"
    count = db.session.scalar(select(func.count(HRRequest.id)).where(HRRequest.reference.like(prefix + "%")))
    return f"{prefix}{count + 1:04d}"


def issue_letter(actor, req, org, *, signatory_name, signatory_title, extra=None):
    if not can_handle(actor, req) or req.status != "open" or not req.is_letter:
        raise ESSError("This request can't be issued.")
    if not (signatory_name or "").strip() or not (signatory_title or "").strip():
        raise ESSError("Enter the signatory's name and title.", "signatory_name")
    today = date.today()
    for _attempt in range(3):
        ref = _next_reference(today.year)
        req.letter = letter_data(req, org, signatory_name=signatory_name, signatory_title=signatory_title,
                                 extra=extra, issued=today, reference=ref)
        req.reference, req.status = ref, "completed"
        req.handled_by_id, req.completed_at = actor.id, func.now()
        try:
            db.session.flush()
            break
        except IntegrityError:  # two letters issued at the same moment
            db.session.rollback()
            req = db.session.get(HRRequest, req.id)
    else:
        raise ESSError("Could not allocate a reference number. Try again.")
    audit.record("ess.letter_issued", target=req.employee, target_label=req.employee.full_name,
                 details={"kind": req.kind, "reference": req.reference})
    if req.employee.user and req.employee.user.active:
        notify(req.employee.user, f"Your {req.kind_label.lower()} is ready", req.reference,
               link=f"/app/me/requests/{req.id}", icon="file-text")
    db.session.commit()
    return req


def respond(actor, req, response, upload=None):
    if not can_handle(actor, req) or req.status != "open":
        raise ESSError("This request can't be completed.")
    if req.is_letter:
        raise ESSError("Issue the letter instead.")
    response = (response or "").strip()
    if not response:
        raise ESSError("Write a response.", "response")
    has_file = upload is not None and getattr(upload, "filename", "")
    if has_file:
        req.response_file_id = _save_attachment(actor, req.organization_id, upload, "hr_request").id
    req.response, req.status = response[:5000], "completed"
    req.handled_by_id, req.completed_at = actor.id, func.now()
    audit.record("ess.request_completed", target=req.employee, target_label=req.employee.full_name,
                 details={"kind": req.kind, "attachment": bool(has_file)})
    if req.employee.user and req.employee.user.active:
        notify(req.employee.user, f"HR responded to your request: {req.title}", None,
               link=f"/app/me/requests/{req.id}", icon="message-circle")
    db.session.commit()


def decline(actor, req, note):
    if not can_handle(actor, req) or req.status != "open":
        raise ESSError("This request can't be declined.")
    note = (note or "").strip()
    if not note:
        raise ESSError("Give a reason.", "response")
    req.response, req.status = note[:5000], "declined"
    req.handled_by_id, req.completed_at = actor.id, func.now()
    audit.record("ess.request_declined", target=req.employee, target_label=req.employee.full_name,
                 details={"kind": req.kind})
    if req.employee.user and req.employee.user.active:
        notify(req.employee.user, f"Your request was declined: {req.title}", note[:200],
               link=f"/app/me/requests/{req.id}", icon="x")
    db.session.commit()


def cancel_request(actor, req):
    if req.employee.user_id != actor.id or req.status != "open":
        raise ESSError("This request can't be cancelled.")
    req.status = "cancelled"
    audit.record("ess.request_cancelled", target=req.employee, target_label=req.employee.full_name,
                 details={"kind": req.kind})
    db.session.commit()


def requests_for(emp):
    return list(db.session.scalars(select(HRRequest).where(HRRequest.employee_id == emp.id)
                                   .order_by(HRRequest.created_at.desc())))


# ================================================================ documents
def my_documents(emp):
    return [d for d in emp.documents if d.visible_to_employee]


def upload_own_document(actor, emp, org, upload, *, category, title):
    if emp.user_id != actor.id:
        raise ESSError("You can only upload to your own record.")
    if category not in EMPLOYEE_DOC_CATEGORIES:
        raise ESSError("Choose a category.", "category")
    if not (title or "").strip():
        raise ESSError("Give the document a title.", "title")
    f = _save_attachment(actor, emp.organization_id, upload, "employee_document")
    doc = EmployeeDocument(employee_id=emp.id, category=category, title=title.strip()[:160], file_id=f.id,
                           confidential=False, uploaded_by_id=actor.id, shared_with_employee=True,
                           submitted_by_employee=True, review_status="pending")
    db.session.add(doc)
    db.session.flush()
    audit.record("ess.document_uploaded", target=emp, target_label=emp.full_name,
                 details={"document_id": doc.id, "category": category, "size": f.size_bytes})
    for u in handlers(org, exclude_user_id=actor.id):
        notify(u, f"{emp.full_name} uploaded a document for review", doc.title,
               link="/app/requests/?tab=documents", icon="file-up", category="approvals")
    db.session.commit()
    return doc


def review_document(actor, doc, approve, note=None):
    if not actor.has_permission("requests.manage") or doc.review_status != "pending" \
            or doc.employee.user_id == actor.id:
        raise ESSError("You cannot review this document.")
    note = (note or "").strip()[:500] or None
    if not approve and not note:
        raise ESSError("Give a reason.", "note")
    doc.review_status = "approved" if approve else "rejected"
    doc.review_note, doc.reviewed_by_id, doc.reviewed_at = note, actor.id, func.now()
    emp = doc.employee
    audit.record(f"ess.document_{doc.review_status}", target=emp, target_label=emp.full_name,
                 details={"document_id": doc.id})
    if emp.user and emp.user.active:
        notify(emp.user, f"Your document “{doc.title}” was {'accepted' if approve else 'not accepted'}",
               note, link="/app/me/documents", icon="check" if approve else "x")
    db.session.commit()


def pending_documents():
    return list(db.session.scalars(select(EmployeeDocument).where(EmployeeDocument.review_status == "pending")
                                   .order_by(EmployeeDocument.created_at)))


# ================================================================ announcements
def _user_department_ids(user):
    from app.services.employees import current_employee_for
    from app.services.structure import ancestors
    emp = current_employee_for(user)
    if emp is None or emp.department is None:
        return set()
    return {emp.department_id} | {d.id for d in ancestors(emp.department)}


def visible_announcements(user, include_expired=False):
    """Published announcements for the user's audience: everyone, or their department (an
    announcement for a department also reaches its sub-departments)."""
    today = date.today()
    stmt = select(Announcement).where(Announcement.status == "published")
    if not include_expired:
        stmt = stmt.where(or_(Announcement.expires_on.is_(None), Announcement.expires_on >= today))
    depts = _user_department_ids(user)
    stmt = stmt.where(or_(Announcement.department_id.is_(None),
                          Announcement.department_id.in_(depts) if depts else False))
    return list(db.session.scalars(stmt.order_by(Announcement.pinned.desc(), Announcement.published_at.desc())))


def can_see(user, ann):
    if user.has_permission("announcements.manage"):
        return True
    return ann.status == "published" and (ann.department_id is None or ann.department_id in
                                          _user_department_ids(user))


def reads_for(user, ids):
    if not ids:
        return {}
    return {r.announcement_id: r for r in db.session.scalars(select(AnnouncementRead).where(
        AnnouncementRead.user_id == user.id, AnnouncementRead.announcement_id.in_(ids)))}


def unread_announcements(user):
    anns = visible_announcements(user)
    reads = reads_for(user, [a.id for a in anns])
    return [a for a in anns if a.id not in reads or (a.requires_ack and reads[a.id].acknowledged_at is None)]


def mark_read(user, ann, acknowledge=False):
    r = db.session.scalar(select(AnnouncementRead).where(AnnouncementRead.announcement_id == ann.id,
                                                          AnnouncementRead.user_id == user.id))
    if r is None:
        r = AnnouncementRead(announcement_id=ann.id, user_id=user.id)
        db.session.add(r)
    if acknowledge and ann.requires_ack and r.acknowledged_at is None:
        r.acknowledged_at = func.now()
        audit.record("ess.announcement_acknowledged", target=ann, target_label=ann.title)
    db.session.commit()
    return r


def audience_users(ann):
    from app.services.structure import descendant_ids
    users = list(db.session.scalars(select(User).where(User.organization_id == ann.organization_id,
                                                       User.active.is_(True))))
    if ann.department_id is None:
        return users
    depts = descendant_ids([ann.department_id])
    emp_users = set(db.session.scalars(select(Employee.user_id).where(Employee.department_id.in_(depts),
                                                                      Employee.user_id.is_not(None))))
    return [u for u in users if u.id in emp_users]


def save_announcement(actor, ann, *, new):
    if new:
        ann.created_by_id = actor.id
        db.session.add(ann)
    db.session.flush()
    audit.record("ess.announcement_saved", target=ann, target_label=ann.title, details={"new": new})
    db.session.commit()


def publish(actor, ann):
    if ann.status == "published":
        raise ESSError("Already published.")
    if ann.expires_on and ann.expires_on < date.today():
        raise ESSError("The expiry date is in the past.")
    first = ann.published_at is None
    ann.status, ann.published_by_id = "published", actor.id
    ann.published_at = ann.published_at or func.now()
    audit.record("ess.announcement_published", target=ann, target_label=ann.title,
                 details={"department_id": ann.department_id})
    if first:
        for u in audience_users(ann):
            if u.id != actor.id:
                notify(u, ("Action needed: " if ann.requires_ack else "") + ann.title, None,
                       link=f"/app/announcements/{ann.id}", icon="megaphone")
    db.session.commit()


def archive(actor, ann):
    ann.status = "archived"
    audit.record("ess.announcement_archived", target=ann, target_label=ann.title)
    db.session.commit()


def announcement_stats(ann):
    audience = audience_users(ann)
    ids = {u.id for u in audience}
    reads = list(db.session.scalars(select(AnnouncementRead).where(AnnouncementRead.announcement_id == ann.id)))
    reads = [r for r in reads if r.user_id in ids]
    return {"audience": len(audience), "read": len(reads),
            "acknowledged": sum(1 for r in reads if r.acknowledged_at),
            "pending_ack": [u for u in audience if ann.requires_ack and u.id not in
                            {r.user_id for r in reads if r.acknowledged_at}]}


# ================================================================ HR desk counts
def desk_counts(user):
    if not user.has_permission("requests.manage"):
        return {"profile": 0, "requests": 0, "documents": 0, "total": 0}
    sens = user.has_permission("employees.sensitive")
    prof = [r for r in db.session.scalars(select(ProfileChangeRequest).where(ProfileChangeRequest.status == "pending"))
            if can_decide_profile(user, r)]
    reqs = [r for r in db.session.scalars(select(HRRequest).where(HRRequest.status == "open"))
            if r.employee.user_id != user.id and (sens or not r.needs_sensitive)]
    docs = [d for d in pending_documents() if d.employee.user_id != user.id]
    return {"profile": len(prof), "requests": len(reqs), "documents": len(docs),
            "total": len(prof) + len(reqs) + len(docs)}
