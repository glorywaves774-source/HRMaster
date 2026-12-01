"""Employee relations (Stage 13): confidential disciplinary and grievance cases.

Disciplinary flow (fair procedure — the employee is told the allegation and heard before any sanction)::

    open ──▶ investigation ──▶ query (written allegation, response due) ──▶ hearing ──▶ decided
      │            │  (interim suspension, normally on pay)                       │
      └────────────┴──────────▶ withdrawn (no further action)                     ▼
                                     decided ──appeal (within the window)──▶ appeal ──▶ closed
                                     decided ──window passes / no appeal────────────────▶ closed

Grievances follow the same path without the query step: raised by the employee (or recorded by HR),
investigated, heard at a meeting, decided (upheld / partly / not upheld / resolved), appealable.

Who can see a case
------------------
* Never the people it concerns through the HR side: the subject employee and, for a grievance, the
  person complained about. The subject sees their own case only through self-service, and only the
  entries shared with them (letters, their responses, the decision).
* Anyone on the case's access list (handler, investigator, hearing panel, viewer).
* Other ``relations.manage`` holders — unless the case is **restricted**, in which case only the
  access list. Cases involving someone who holds ``relations.manage`` are restricted automatically.

Fairness rules enforced here
----------------------------
* A warning or unpaid suspension needs a written query or a hearing on file; demotion and dismissal
  need a hearing. An investigator can't decide the case; an appeal is decided by someone other than
  the original decision-maker and the investigators.
* Letters (query, hearing invitation, outcome, appeal outcome) are frozen when issued.
"""
import csv
import io
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from flask import current_app
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import AuditLog, Employee, User, utcnow
from app.models.relations import (ACCESS_ROLES, APPEAL_OUTCOMES, DISCIPLINARY_CATEGORIES,
                                  DISCIPLINARY_OUTCOMES, GRIEVANCE_CATEGORIES, GRIEVANCE_OUTCOMES, SEVERITIES,
                                  WARNING_MONTHS, WARNING_OUTCOMES, CaseAccess, CaseEvent, ERCase)
from app.services import audit
from app.services.notifications import notify
from app.storage import UploadError, save_file, sniff_document

RELATIONS_PLANS = ("business", "enterprise")
DEFAULT_QUERY_DAYS = 5
DEFAULT_APPEAL_DAYS = 10
MAX_TEXT = 10000
NEEDS_HEARD = ("verbal_warning", "written_warning", "final_warning", "suspension")
NEEDS_HEARING = ("demotion", "dismissal", "summary_dismissal")
NO_APPEAL = ("no_case", "counselling", "upheld", "resolved")  # nothing left for the employee to appeal


class RelationsError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def plan_allows(org):
    return org is not None and org.plan in RELATIONS_PLANS


def employee_of(user):
    from app.services.employees import current_employee_for
    return current_employee_for(user)


def _active_user(emp):
    return emp.user if emp is not None and emp.user is not None and emp.user.active else None


def _text(value, field, label, required=True, limit=MAX_TEXT):
    v = (value or "").strip()
    if required and not v:
        raise RelationsError(f"Enter {label}.", field)
    if len(v) > limit:
        raise RelationsError(f"Keep {label} under {limit:,} characters.", field)
    return v or None


def _add_months(d, months):
    import calendar
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


# ================================================================ access control
def conflicted(user, case):
    """True when the user is the subject or the person complained about."""
    emp = employee_of(user)
    return emp is not None and emp.id in (case.employee_id, case.respondent_id)


def access_role(user, case):
    if case.id is None:
        return None
    return db.session.scalar(select(CaseAccess.role).where(CaseAccess.case_id == case.id,
                                                           CaseAccess.user_id == user.id))


def can_view(user, case):
    if conflicted(user, case):
        return False
    if case.handler_id == user.id or access_role(user, case):
        return True
    return user.has_permission("relations.manage") and not case.restricted


def can_manage(user, case):
    """Run the process: issue letters, schedule hearings, decide, manage access."""
    if conflicted(user, case):
        return False
    role = access_role(user, case)
    if case.handler_id == user.id or role == "handler":
        return True
    return user.has_permission("relations.manage") and not case.restricted


def can_contribute(user, case):
    """Add notes and evidence."""
    return can_manage(user, case) or (not conflicted(user, case) and access_role(user, case) in ("investigator",
                                                                                                    "panel"))


def visible_cases_stmt(user):
    """SELECT of cases the user may see from the HR side (conflicts are filtered afterwards)."""
    granted = select(CaseAccess.case_id).where(CaseAccess.user_id == user.id)
    cond = (ERCase.handler_id == user.id) | ERCase.id.in_(granted)
    if user.has_permission("relations.manage"):
        cond = cond | ERCase.restricted.is_(False)
    stmt = select(ERCase).where(cond)
    emp = employee_of(user)
    if emp is not None:
        stmt = stmt.where(ERCase.employee_id != emp.id,
                          (ERCase.respondent_id.is_(None)) | (ERCase.respondent_id != emp.id))
    return stmt


def visible_cases(user):
    return db.session.scalars(visible_cases_stmt(user).order_by(ERCase.created_at.desc(), ERCase.id.desc())).all()


def subject_can_see(case):
    """The subject sees a disciplinary case only once something has been shared with them."""
    if case.kind == "grievance":
        return True
    return db.session.scalar(select(func.count(CaseEvent.id)).where(CaseEvent.case_id == case.id,
                                                                    CaseEvent.shared.is_(True))) > 0


def my_cases(employee):
    rows = db.session.scalars(select(ERCase).where(ERCase.employee_id == employee.id)
                              .order_by(ERCase.created_at.desc())).all()
    return [c for c in rows if subject_can_see(c)]


def is_subject(user, case):
    emp = employee_of(user)
    return emp is not None and emp.id == case.employee_id and subject_can_see(case)


def hr_team(case=None):
    """Active users who may handle cases, minus anyone the case concerns."""
    users = [u for u in db.session.scalars(select(User).where(User.active.is_(True), User.organization_id.is_not(None))
                                           .order_by(User.full_name))
             if u.has_permission("relations.manage")]
    if case is not None:
        users = [u for u in users if not conflicted(u, case)]
    return users


def assignable_users(case):
    """Anyone in the organization who could be given access (not the people the case concerns)."""
    users = db.session.scalars(select(User).where(User.active.is_(True), User.organization_id.is_not(None))
                               .order_by(User.full_name)).all()
    return [u for u in users if not conflicted(u, case)]


def supervised_by(user):
    me = employee_of(user)
    if me is None:
        return []
    from app.models.employee import CURRENT_STATUSES
    return db.session.scalars(select(Employee).where(Employee.supervisor_id == me.id,
                                                     Employee.employment_status.in_(CURRENT_STATUSES))
                              .order_by(Employee.first_name, Employee.last_name)).all()


# ================================================================ timeline helpers
def _event(case, actor, kind, body=None, *, shared=False, file=None, letter=None):
    e = CaseEvent(organization_id=case.organization_id, case_id=case.id, kind=kind, body=body, shared=shared,
                  author_id=actor.id if actor else None, file_id=file.id if file else None, letter=letter)
    db.session.add(e)
    db.session.flush()
    return e


def _upload(actor, case, upload, field="file"):
    if upload is None or not getattr(upload, "filename", ""):
        return None
    data = upload.read()
    try:
        ctype, _ = sniff_document(data, upload.filename, current_app.config["DOCUMENT_MAX_BYTES"])
    except UploadError as e:
        raise RelationsError(str(e), field)
    return save_file(organization_id=case.organization_id, category="relations", filename=upload.filename,
                     content_type=ctype, data=data, uploaded_by_id=actor.id)


def _audit(action, case, **details):
    # Never put allegation text in the audit log — only the reference and structural facts.
    audit.record(action, target=case.employee, target_label=case.reference, details={"case": case.reference,
                                                                                     **details})


def _tell_subject(case, title, body=None):
    u = _active_user(case.employee)
    if u is not None:
        notify(u, title, body, link=f"/app/me/cases/{case.id}", icon="scale")


def _tell_team(case, title, body=None, exclude=None):
    people = {u.id: u for u in hr_team(case) if not case.restricted}
    if case.handler is not None and case.handler.active:
        people[case.handler.id] = case.handler
    for a in case.access:
        if a.role in ("handler", "investigator") and a.user.active and not conflicted(a.user, case):
            people[a.user_id] = a.user
    for uid, u in people.items():
        if exclude is None or uid != exclude.id:
            notify(u, title, body, link=f"/app/relations/cases/{case.id}", icon="scale")


def letter_count(case):
    return db.session.scalar(select(func.count(CaseEvent.id)).where(CaseEvent.case_id == case.id,
                                                                    CaseEvent.letter.is_not(None)))


def _letter(case, org, kind, *, signatory_name, signatory_title, **fields):
    if not (signatory_name or "").strip() or not (signatory_title or "").strip():
        raise RelationsError("Enter the signatory's name and title.", "signatory_name")
    emp = case.employee
    return {
        "kind": kind, "reference": f"{case.reference}/{letter_count(case) + 1}", "issued": date.today().isoformat(),
        "case_reference": case.reference, "case_kind": case.kind, "case_title": case.title,
        "org_name": org.name, "org_address": org.address, "org_phone": org.phone, "org_email": org.email,
        "employee_name": emp.full_name, "employee_title": emp.title, "employee_number": emp.employee_number,
        "position": emp.position.title if emp.position else None,
        "department": emp.department.name if emp.department else None,
        "signatory_name": signatory_name.strip()[:120], "signatory_title": signatory_title.strip()[:120],
        **fields,
    }


# ================================================================ opening a case
def _next_reference(year):
    prefix = f"ER/{year}/"
    # Counted including any withdrawn cases; cases are never deleted, so references are never reused.
    n = db.session.scalar(select(func.count(ERCase.id)).where(ERCase.reference.like(prefix + "%")))
    return f"{prefix}{n + 1:04d}"


def _involves_hr(*employees):
    return any(e is not None and e.user is not None and e.user.active and e.user.has_permission("relations.manage")
               for e in employees)


def open_case(actor, org, kind, employee, values, *, respondent=None, source="hr"):
    if kind not in ("disciplinary", "grievance"):
        raise RelationsError("Choose disciplinary or grievance.", "kind")
    if employee is None or not employee.is_current:
        raise RelationsError("Choose a current employee.", "employee_id")
    me = employee_of(actor)
    if source != "employee" and me is not None and me.id in (employee.id, getattr(respondent, "id", None)):
        raise RelationsError("You can't open a case that concerns you. Ask another HR colleague.", "employee_id")
    cats = dict(DISCIPLINARY_CATEGORIES if kind == "disciplinary" else GRIEVANCE_CATEGORIES)
    category = values.get("category")
    if category not in cats:
        raise RelationsError("Choose a category.", "category")
    severity = values.get("severity") or None
    if kind == "disciplinary":
        if severity not in dict(SEVERITIES):
            raise RelationsError("Choose how serious the allegation is.", "severity")
        respondent = None
    else:
        severity = None
        if respondent is not None and respondent.id == employee.id:
            raise RelationsError("Someone can't raise a grievance against themselves.", "respondent_id")
    incident = values.get("incident_date")
    if incident is not None and incident > date.today():
        raise RelationsError("The date can't be in the future.", "incident_date")
    title = _text(values.get("title"), "title", "a short title", limit=200)
    summary = _text(values.get("summary"), "summary", "what happened")
    desired = _text(values.get("desired_outcome"), "desired_outcome", "the outcome sought", required=False,
                    limit=2000) if kind == "grievance" else None
    restricted = bool(values.get("restricted")) or _involves_hr(employee, respondent)
    handler = actor if (source == "hr" and actor.has_permission("relations.manage")) else None

    today = date.today()
    for _ in range(3):
        case = ERCase(organization_id=org.id, reference=_next_reference(today.year), kind=kind,
                      employee_id=employee.id, respondent_id=respondent.id if respondent else None,
                      category=category, severity=severity, title=title, summary=summary, desired_outcome=desired,
                      incident_date=incident, source=source, restricted=restricted, status="open",
                      reported_by_id=actor.id, handler_id=handler.id if handler else None)
        db.session.add(case)
        try:
            db.session.flush()
            break
        except IntegrityError:  # two cases opened at the same moment
            db.session.rollback()
    else:
        raise RelationsError("Could not allocate a case reference. Try again.")
    case.employee = employee
    _event(case, actor, "opened", None, shared=(kind == "grievance"))
    if handler is not None:
        db.session.add(CaseAccess(organization_id=org.id, case_id=case.id, user_id=handler.id, role="handler",
                                  granted_by_id=actor.id))
    _audit("relations.case_opened", case, kind=kind, source=source, restricted=restricted)
    if source == "employee":
        _tell_team(case, f"New grievance {case.reference}", "Raised through self-service. Assign a handler.")
    elif source == "manager":
        _tell_team(case, f"Conduct issue reported: {case.reference}", f"Reported by {actor.full_name}.")
    db.session.commit()
    return case


def assign_handler(actor, case, user):
    if not can_manage(actor, case):
        raise RelationsError("You can't manage this case.")
    if user is None or not user.active or conflicted(user, case) or not user.has_permission("relations.manage"):
        raise RelationsError("Choose an HR colleague who isn't involved in the case.", "handler_id")
    case.handler_id = user.id
    _set_access(actor, case, user, "handler", log=False)
    _event(case, actor, "access", f"Case handler: {user.full_name}")
    _audit("relations.handler_assigned", case, handler=user.full_name)
    if user.id != actor.id:
        notify(user, f"You're handling {case.reference}", case.kind_label + " case",
               link=f"/app/relations/cases/{case.id}", icon="scale")
    db.session.commit()


def _set_access(actor, case, user, role, log=True):
    row = db.session.scalar(select(CaseAccess).where(CaseAccess.case_id == case.id, CaseAccess.user_id == user.id))
    if row is None:
        db.session.add(CaseAccess(organization_id=case.organization_id, case_id=case.id, user_id=user.id, role=role,
                                  granted_by_id=actor.id))
    else:
        row.role = role
    if log:
        _event(case, actor, "access", f"{user.full_name}: {dict(ACCESS_ROLES)[role]}")


def grant_access(actor, case, user, role):
    if not can_manage(actor, case):
        raise RelationsError("You can't manage this case.")
    if role not in dict(ACCESS_ROLES):
        raise RelationsError("Choose a role.", "role")
    if user is None or not user.active or user.organization_id != case.organization_id:
        raise RelationsError("Choose a user.", "user_id")
    if conflicted(user, case):
        raise RelationsError("That person is involved in the case and can't be given access.", "user_id")
    _set_access(actor, case, user, role)
    _audit("relations.access_granted", case, user=user.full_name, role=role)
    if user.id != actor.id:
        notify(user, f"You've been added to case {case.reference}", dict(ACCESS_ROLES)[role],
               link=f"/app/relations/cases/{case.id}", icon="scale")
    db.session.commit()


def revoke_access(actor, case, access):
    if not can_manage(actor, case) or access.case_id != case.id:
        raise RelationsError("You can't manage this case.")
    if access.user_id == case.handler_id:
        raise RelationsError("Assign another handler before removing the current one.")
    name = access.user.full_name
    db.session.delete(access)
    _event(case, actor, "access", f"{name}: access removed")
    _audit("relations.access_revoked", case, user=name)
    db.session.commit()


def set_restricted(actor, case, restricted):
    if not can_manage(actor, case):
        raise RelationsError("You can't manage this case.")
    if restricted and not case.handler_id:
        raise RelationsError("Assign a handler before restricting the case.")
    if not restricted and _involves_hr(case.employee, case.respondent):
        raise RelationsError("This case involves a member of the HR team, so it stays restricted.")
    case.restricted = bool(restricted)
    _event(case, actor, "access", "Restricted to the access list" if restricted else "Visible to the HR team")
    _audit("relations.restriction_changed", case, restricted=case.restricted)
    db.session.commit()


# ================================================================ the process
def _require(case, statuses, message="This step isn't available at the case's current stage."):
    if case.status not in statuses:
        raise RelationsError(message)


def add_note(actor, case, text, upload=None):
    if not can_contribute(actor, case):
        raise RelationsError("You can't add to this case.")
    if case.status in ("closed", "withdrawn"):
        raise RelationsError("This case is closed.")
    f = _upload(actor, case, upload)
    body = _text(text, "body", "a note", required=f is None)
    _event(case, actor, "evidence" if f else "note", body, file=f)
    _audit("relations.note_added", case, evidence=bool(f))
    db.session.commit()


def start_investigation(actor, case, note=None):
    if not can_manage(actor, case):
        raise RelationsError("You can't manage this case.")
    _require(case, ("open",))
    case.status = "investigation"
    _event(case, actor, "investigation", _text(note, "note", "a note", required=False))
    _audit("relations.investigation_started", case)
    db.session.commit()


def suspend(actor, case, start, until=None, paid=True, reason=None):
    if not can_manage(actor, case):
        raise RelationsError("You can't manage this case.")
    if case.kind != "disciplinary":
        raise RelationsError("Only disciplinary cases can involve a suspension.")
    _require(case, ("open", "investigation", "query", "hearing"))
    if start is None:
        raise RelationsError("Enter the start date.", "start")
    if until is not None and until < start:
        raise RelationsError("The suspension ends before it starts.", "until")
    reason = _text(reason, "reason", "the reason for suspending", limit=2000)
    case.suspended_from, case.suspended_until, case.suspension_paid = start, until, bool(paid)
    if case.status == "open":
        case.status = "investigation"
    body = (f"Suspended {'on full pay' if paid else 'without pay'} from {start:%d %b %Y}"
            + (f" to {until:%d %b %Y}" if until else " until further notice") + f" pending investigation. {reason}")
    _event(case, actor, "suspended", body, shared=True)
    _audit("relations.suspended", case, paid=bool(paid), start=start.isoformat(),
           until=until.isoformat() if until else None)
    _tell_subject(case, "You have been suspended pending an investigation",
                  f"Case {case.reference}. HR will contact you.")
    db.session.commit()


def _end_suspension(case):
    """End an interim suspension: yesterday becomes its last day."""
    if case.suspended_from and (case.suspended_until is None or case.suspended_until >= date.today()):
        case.suspended_until = date.today() - timedelta(days=1)


def lift_suspension(actor, case):
    if not can_manage(actor, case):
        raise RelationsError("You can't manage this case.")
    if not case.suspended_from:
        raise RelationsError("This case has no suspension.")
    if not case.is_suspended:
        raise RelationsError("The employee isn't currently suspended.")
    _end_suspension(case)
    _event(case, actor, "suspension_lifted", f"Suspension lifted with effect from {date.today():%d %b %Y}. "
                                             "Please report for work.", shared=True)
    _audit("relations.suspension_lifted", case)
    _tell_subject(case, "Your suspension has been lifted", case.reference)
    db.session.commit()


def issue_query(actor, org, case, allegations, due, *, signatory_name, signatory_title):
    if not can_manage(actor, case):
        raise RelationsError("You can't manage this case.")
    if case.kind != "disciplinary":
        raise RelationsError("Queries are part of disciplinary cases.")
    _require(case, ("open", "investigation", "query"))
    allegations = _text(allegations, "allegations", "the allegations")
    if due is None or due <= date.today():
        raise RelationsError("Give the employee at least until tomorrow to respond.", "due")
    letter = _letter(case, org, "query", signatory_name=signatory_name, signatory_title=signatory_title,
                     allegations=allegations, due=due.isoformat(),
                     incident_date=case.incident_date.isoformat() if case.incident_date else None)
    case.status, case.query_due, case.query_responded_at = "query", due, None
    _event(case, actor, "query", allegations, shared=True, letter=letter)
    _audit("relations.query_issued", case, due=due.isoformat(), letter=letter["reference"])
    _tell_subject(case, "You have received a query", f"Reply by {due:%d %b %Y}. Reference {case.reference}.")
    db.session.commit()


def respond(actor, case, text, upload=None, *, on_behalf=False):
    """The employee's written response to a query (or HR recording a paper response)."""
    if on_behalf:
        if not can_manage(actor, case):
            raise RelationsError("You can't manage this case.")
    elif not is_subject(actor, case):
        raise RelationsError("Only the employee can respond.")
    _require(case, ("query",), "There's no open query to respond to.")
    f = _upload(actor, case, upload)
    text = _text(text, "body", "your response", required=f is None)
    late = case.query_due is not None and date.today() > case.query_due
    note = ("Recorded by HR from a written response. " if on_behalf else "") + ("Received after the due date. " if late
                                                                                 else "")
    _event(case, actor, "response", (note + (text or "")).strip() or None, shared=True, file=f)
    case.query_responded_at = utcnow()
    _audit("relations.response_received", case, on_behalf=on_behalf, late=late)
    if on_behalf:
        _tell_subject(case, "Your response to the query has been recorded", case.reference)
    else:
        _tell_team(case, f"Response received on {case.reference}", case.employee.full_name)
    db.session.commit()


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _local_text(org, when):
    from zoneinfo import ZoneInfo
    local = _aware(when).astimezone(ZoneInfo(org.timezone or "Africa/Accra"))
    return local.strftime("%A ") + str(local.day) + local.strftime(" %B %Y at %H:%M")


def schedule_hearing(actor, org, case, when, location, panel, *, signatory_name, signatory_title, note=None):
    if not can_manage(actor, case):
        raise RelationsError("You can't manage this case.")
    _require(case, ("open", "investigation", "query", "hearing"))
    if case.status == "query" and case.query_responded_at is None and case.query_due and \
            case.query_due >= date.today():
        raise RelationsError(f"Wait for the employee's response or for the due date ({case.query_due:%d %b %Y}) "
                             "before scheduling the hearing.")
    if when is None:
        raise RelationsError("Enter the date and time.", "when")
    if _aware(when) <= datetime.now(timezone.utc):
        raise RelationsError("The hearing must be in the future.", "when")
    location = _text(location, "location", "where it will take place", limit=200)
    panel = [u for u in panel if u is not None]
    if not panel:
        raise RelationsError("Choose at least one panel member.", "panel")
    for u in panel:
        if conflicted(u, case) or not u.active:
            raise RelationsError(f"{u.full_name} is involved in the case and can't sit on the panel.", "panel")
    for u in panel:
        if access_role(u, case) not in ("handler",):
            _set_access(actor, case, u, "panel", log=False)
    note = _text(note, "note", "a note", required=False, limit=2000)
    letter = _letter(case, org, "hearing", signatory_name=signatory_name, signatory_title=signatory_title,
                     when=_aware(when).isoformat(), when_text=_local_text(org, when), location=location, panel=[u.full_name for u in panel], note=note,
                     summary=case.title)
    case.status, case.hearing_at, case.hearing_location = "hearing", when, location
    names = ", ".join(u.full_name for u in panel)
    _event(case, actor, "hearing", f"{location}. Panel: {names}." + (f" {note}" if note else ""), shared=True,
           letter=letter)
    _audit("relations.hearing_scheduled", case, when=_aware(when).isoformat(), panel=[u.full_name for u in panel])
    _tell_subject(case, "You're invited to a hearing", f"{_local_text(org, when)}, {location}.")
    for u in panel:
        if u.id != actor.id:
            notify(u, f"Hearing panel: {case.reference}", location, link=f"/app/relations/cases/{case.id}",
                   icon="scale")
    db.session.commit()


def record_hearing(actor, case, minutes, upload=None, *, attended=True):
    if not can_contribute(actor, case):
        raise RelationsError("You can't add to this case.")
    _require(case, ("hearing",), "There's no hearing scheduled.")
    if case.hearing_at and _aware(case.hearing_at) > datetime.now(timezone.utc) + timedelta(minutes=5):
        raise RelationsError("The hearing hasn't taken place yet.")
    f = _upload(actor, case, upload)
    minutes = _text(minutes, "minutes", "the minutes or a summary of the hearing")
    prefix = "" if attended else "The employee did not attend. "
    _event(case, actor, "hearing_held", prefix + minutes, file=f)
    _audit("relations.hearing_held", case, attended=attended)
    db.session.commit()


def _has_event(case, *kinds):
    return db.session.scalar(select(func.count(CaseEvent.id)).where(CaseEvent.case_id == case.id,
                                                                    CaseEvent.kind.in_(kinds))) > 0


def decide(actor, org, case, outcome, reasons, *, effective=None, warning_expires=None, suspension_until=None,
           appeal_days=DEFAULT_APPEAL_DAYS, signatory_name, signatory_title):
    if not can_manage(actor, case):
        raise RelationsError("You can't manage this case.")
    if access_role(actor, case) == "investigator":
        raise RelationsError("The investigator can't decide the case.")
    _require(case, ("open", "investigation", "query", "hearing"))
    allowed = dict(DISCIPLINARY_OUTCOMES if case.kind == "disciplinary" else GRIEVANCE_OUTCOMES)
    if outcome not in allowed:
        raise RelationsError("Choose an outcome.", "outcome")
    if outcome in NEEDS_HEARD and not _has_event(case, "query", "hearing_held"):
        raise RelationsError("Issue a query or hold a hearing first — the employee must be heard before a sanction.",
                             "outcome")
    if outcome in NEEDS_HEARING and not _has_event(case, "hearing_held"):
        raise RelationsError("Hold and record a hearing before demotion or dismissal.", "outcome")
    reasons = _text(reasons, "reasons", "the reasons for the decision")
    effective = effective or date.today()
    if outcome == "suspension":
        if suspension_until is None or suspension_until < effective:
            raise RelationsError("Enter when the unpaid suspension ends.", "suspension_until")
    else:
        suspension_until = None
    if outcome in WARNING_OUTCOMES:
        warning_expires = warning_expires or _add_months(effective, WARNING_MONTHS[outcome])
        if warning_expires <= effective:
            raise RelationsError("The warning must expire after it takes effect.", "warning_expires")
    else:
        warning_expires = None
    try:
        appeal_days = int(appeal_days if appeal_days not in (None, "") else DEFAULT_APPEAL_DAYS)
    except (TypeError, ValueError):
        raise RelationsError("Enter the number of days.", "appeal_days")
    if not 1 <= appeal_days <= 60:
        raise RelationsError("Allow between 1 and 60 days to appeal.", "appeal_days")
    appealable = outcome not in NO_APPEAL
    deadline = date.today() + timedelta(days=appeal_days) if appealable else None
    letter = _letter(case, org, "decision", signatory_name=signatory_name, signatory_title=signatory_title,
                     outcome=outcome, outcome_label=allowed[outcome], reasons=reasons, effective=effective.isoformat(),
                     warning_expires=warning_expires.isoformat() if warning_expires else None,
                     suspension_until=suspension_until.isoformat() if suspension_until else None,
                     appeal_deadline=deadline.isoformat() if deadline else None)
    case.outcome = case.final_outcome = outcome
    case.outcome_reasons, case.sanction_effective = reasons, effective
    case.sanction_until, case.warning_expires_on = suspension_until, warning_expires
    case.decided_at, case.decided_by_id, case.appeal_deadline = utcnow(), actor.id, deadline
    _end_suspension(case)  # an interim suspension ends with the decision
    case.status = "decided" if appealable else "closed"
    if not appealable:
        case.closed_at = utcnow()
    _event(case, actor, "decision", f"{allowed[outcome]}. {reasons}", shared=True, letter=letter)
    _audit("relations.decided", case, outcome=outcome, appealable=appealable)
    _tell_subject(case, f"Decision on case {case.reference}: {allowed[outcome]}",
                  f"You may appeal by {deadline:%d %b %Y}." if deadline else None)
    db.session.commit()


def acknowledge(actor, case):
    if not is_subject(actor, case):
        raise RelationsError("Only the employee can acknowledge the decision.")
    if case.decided_at is None or case.acknowledged_at is not None:
        raise RelationsError("There's nothing to acknowledge.")
    case.acknowledged_at = utcnow()
    _event(case, actor, "acknowledged", "Received the decision letter.", shared=True)
    _audit("relations.acknowledged", case)
    db.session.commit()


def appeal(actor, case, grounds, upload=None, *, on_behalf=False):
    if on_behalf:
        if not can_manage(actor, case):
            raise RelationsError("You can't manage this case.")
        _require(case, ("decided",), "There's no decision to appeal.")
    else:
        if not is_subject(actor, case):
            raise RelationsError("Only the employee can appeal.")
        if not case.can_appeal:
            raise RelationsError("The appeal window has closed or this decision can't be appealed.")
    f = _upload(actor, case, upload)
    grounds = _text(grounds, "grounds", "the grounds of appeal")
    case.status, case.appealed_at, case.appeal_grounds = "appeal", utcnow(), grounds
    _event(case, actor, "appeal", ("Recorded by HR. " if on_behalf else "") + grounds, shared=True, file=f)
    _audit("relations.appealed", case, on_behalf=on_behalf)
    _tell_team(case, f"Appeal lodged on {case.reference}", case.employee.full_name, exclude=actor)
    if on_behalf:
        _tell_subject(case, "Your appeal has been recorded", case.reference)
    db.session.commit()


def decide_appeal(actor, org, case, result, reasons, new_outcome=None, *, signatory_name, signatory_title):
    if not can_manage(actor, case):
        raise RelationsError("You can't manage this case.")
    _require(case, ("appeal",), "There's no appeal to decide.")
    if actor.id == case.decided_by_id:
        raise RelationsError("The appeal must be heard by someone other than the person who made the decision.")
    if access_role(actor, case) == "investigator":
        raise RelationsError("The investigator can't decide the appeal.")
    if result not in dict(APPEAL_OUTCOMES):
        raise RelationsError("Choose the appeal outcome.", "result")
    reasons = _text(reasons, "reasons", "the reasons for the appeal decision")
    allowed = dict(DISCIPLINARY_OUTCOMES if case.kind == "disciplinary" else GRIEVANCE_OUTCOMES)
    if result == "varied":
        if new_outcome not in allowed or new_outcome == case.outcome:
            raise RelationsError("Choose the new outcome.", "new_outcome")
        final = new_outcome
    elif result == "overturned":
        final = "no_case" if case.kind == "disciplinary" else "upheld"
    else:
        final = case.outcome
    if final not in WARNING_OUTCOMES:
        case.warning_expires_on = None
    elif final != case.outcome or case.warning_expires_on is None:
        case.warning_expires_on = _add_months(case.sanction_effective or date.today(), WARNING_MONTHS[final])
    if final != "suspension":
        case.sanction_until = None
    letter = _letter(case, org, "appeal_decision", signatory_name=signatory_name, signatory_title=signatory_title,
                     result=result, result_label=dict(APPEAL_OUTCOMES)[result], reasons=reasons,
                     original_label=allowed[case.outcome], final_label=allowed[final], grounds=case.appeal_grounds,
                     warning_expires=case.warning_expires_on.isoformat() if case.warning_expires_on else None)
    case.final_outcome, case.appeal_outcome, case.appeal_reasons = final, result, reasons
    case.appeal_decided_at, case.appeal_decided_by_id = utcnow(), actor.id
    case.status, case.closed_at = "closed", utcnow()
    _event(case, actor, "appeal_decision", f"{dict(APPEAL_OUTCOMES)[result]}. {reasons}", shared=True, letter=letter)
    _audit("relations.appeal_decided", case, result=result, final=final)
    _tell_subject(case, f"Appeal decision on {case.reference}: {dict(APPEAL_OUTCOMES)[result]}")
    db.session.commit()


def close(actor, case, note=None):
    if not can_manage(actor, case):
        raise RelationsError("You can't manage this case.")
    _require(case, ("decided",), "Only decided cases can be closed.")
    if case.appeal_deadline and case.appeal_deadline >= date.today():
        raise RelationsError(f"The appeal window is open until {case.appeal_deadline:%d %b %Y}.")
    case.status, case.closed_at = "closed", utcnow()
    _event(case, actor, "closed", _text(note, "note", "a note", required=False) or "No appeal was lodged.",
           shared=True)
    _audit("relations.closed", case)
    db.session.commit()


def withdraw(actor, case, reason):
    by_subject = case.kind == "grievance" and is_subject(actor, case)
    if not (by_subject or can_manage(actor, case)):
        raise RelationsError("You can't withdraw this case.")
    _require(case, ("open", "investigation", "query", "hearing"), "Decided cases can't be withdrawn.")
    reason = _text(reason, "reason", "the reason", limit=2000)
    aware = subject_can_see(case)
    case.status, case.closed_at = "withdrawn", utcnow()
    _end_suspension(case)
    _event(case, actor, "withdrawn", ("Withdrawn by the employee. " if by_subject else "") + reason, shared=aware)
    _audit("relations.withdrawn", case, by_subject=by_subject)
    if by_subject:
        _tell_team(case, f"Grievance {case.reference} withdrawn by the employee")
    elif aware:
        _tell_subject(case, f"Case {case.reference} has been withdrawn",
                      "No further action will be taken." if case.kind == "disciplinary" else None)
    db.session.commit()


def record_view(actor, case):
    """Log access to a confidential case — at most once an hour per person and case."""
    since = utcnow() - timedelta(hours=1)
    seen = db.session.scalar(select(func.count(AuditLog.id)).where(
        AuditLog.action == "relations.case_viewed", AuditLog.actor_user_id == actor.id,
        AuditLog.target_label == case.reference, AuditLog.created_at >= since))
    if not seen:
        _audit("relations.case_viewed", case)
        db.session.commit()


# ================================================================ registers & reports
def live_warnings(user=None, employee=None):
    stmt = visible_cases_stmt(user) if user is not None else select(ERCase)
    stmt = stmt.where(ERCase.kind == "disciplinary", ERCase.final_outcome.in_(WARNING_OUTCOMES),
                      ERCase.status.in_(("decided", "appeal", "closed")))
    if employee is not None:
        stmt = stmt.where(ERCase.employee_id == employee.id)
    return [c for c in db.session.scalars(stmt.order_by(ERCase.warning_expires_on)) if c.warning_live]


def overview(user):
    cases = visible_cases(user)
    today = date.today()
    active = [c for c in cases if c.is_active]
    return {
        "active": active,
        "by_status": Counter(c.status for c in active),
        "unassigned": [c for c in active if c.handler_id is None],
        "overdue_queries": [c for c in active if c.status == "query" and c.query_responded_at is None
                            and c.query_due and c.query_due < today],
        "hearings": sorted([c for c in active if c.status == "hearing" and c.hearing_at], key=lambda c: c.hearing_at),
        "appeals": [c for c in active if c.status == "appeal"],
        "closable": [c for c in active if c.status == "decided" and c.appeal_deadline and c.appeal_deadline < today],
        "suspended": [c for c in active if c.is_suspended],
        "warnings": [c for c in cases if c.warning_live],
    }


def report(user, year):
    cases = [c for c in visible_cases(user) if c.created_at and c.created_at.year == year]
    decided = [c for c in cases if c.decided_at]
    days = [(c.decided_at.date() - c.created_at.date()).days for c in decided]
    cats = {}
    for c in cases:
        cats.setdefault((c.kind, c.category_label), 0)
        cats[(c.kind, c.category_label)] += 1
    return {
        "total": len(cases), "disciplinary": sum(c.kind == "disciplinary" for c in cases),
        "grievance": sum(c.kind == "grievance" for c in cases), "decided": len(decided),
        "appealed": sum(1 for c in cases if c.appealed_at),
        "overturned": sum(1 for c in cases if c.appeal_outcome in ("varied", "overturned")),
        "avg_days": round(sum(days) / len(days), 1) if days else None,
        "by_category": sorted(cats.items(), key=lambda kv: (-kv[1], kv[0])),
        "by_outcome": Counter(c.outcome_label for c in decided).most_common(),
        "by_department": Counter((c.employee.department.name if c.employee.department else "No department")
                                 for c in cases).most_common(),
    }


def report_csv(user, year):
    cases = [c for c in visible_cases(user) if c.created_at and c.created_at.year == year]
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Reference", "Type", "Employee number", "Employee", "Department", "Category", "Severity", "Status",
                "Outcome", "Appeal", "Opened", "Decided", "Closed"])
    for c in sorted(cases, key=lambda c: c.reference):
        w.writerow([c.reference, c.kind_label, c.employee.employee_number, c.employee.full_name,
                    c.employee.department.name if c.employee.department else "", c.category_label,
                    c.severity_label or "", c.status_label, c.outcome_label or "", c.appeal_outcome_label or "",
                    c.created_at.date().isoformat(), c.decided_at.date().isoformat() if c.decided_at else "",
                    c.closed_at.date().isoformat() if c.closed_at else ""])
    audit.record("relations.report_exported", details={"year": year, "rows": len(cases)})
    db.session.commit()
    return out.getvalue()
