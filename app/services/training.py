"""Training & development (Stage 12).

Nomination lifecycle::

    self-request ──▶ pending ──manager/HR approves──▶ approved (or waitlisted when the session is full)
    manager / HR nomination ───────────────────────▶ approved / waitlisted
    approved ──session completed──▶ completed (attended) | did_not_attend
    pending/approved/waitlisted ──▶ withdrawn (employee) · pending ──▶ rejected (approver, with reason)

Completing a session (HR) records attendance and results, issues certificates (with expiry when the
programme's certificate is time-limited), adds the programme's skills to each passing participant's
skills inventory, and closes the linked development-plan action from Stage 11.
"""
import csv
import io
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from flask import current_app
from sqlalchemy import func, select

from app.extensions import db
from app.models import (Certificate, Employee, EmployeeSkill, Nomination, TrainingProgramme,
                        TrainingSession, User, utcnow)
from app.models.employee import CURRENT_STATUSES
from app.models.training import RESULTS, SKILL_LEVELS
from app.services import audit
from app.services.notifications import notify
from app.storage import UploadError, save_file, sniff_document

TRAINING_PLANS = ("business", "enterprise")
ACTIVE_NOMINATIONS = ("pending", "approved", "waitlisted")
EXPIRY_WARNING_DAYS = 60


class TrainingError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def plan_allows(org):
    return org is not None and org.plan in TRAINING_PLANS


def employee_of(user):
    from app.services.employees import current_employee_for
    return current_employee_for(user)


def managers(org):
    return [u for u in db.session.scalars(select(User).where(User.organization_id == org.id, User.active.is_(True)))
            if u.has_permission("training.manage")]


def _user(emp):
    return emp.user if emp is not None and emp.user is not None and emp.user.active else None


def add_months(d, months):
    import calendar
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


# ================================================================ programmes & sessions
def parse_skills(text):
    seen, out = set(), []
    for part in (text or "").replace("\n", ",").split(","):
        s = part.strip()[:80]
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out[:12]


def save_programme(actor, p, *, new):
    if p.issues_certificate is False:
        p.certificate_valid_months = None
    if new:
        db.session.add(p)
    db.session.flush()
    audit.record("training.programme_saved", target=p, target_label=f"{p.code} {p.title}", details={"new": new})
    db.session.commit()


def save_session(actor, s, *, new):
    if s.end_date < s.start_date:
        raise TrainingError("The session ends before it starts.", "end_date")
    if s.programme is None or s.programme.status != "active":
        raise TrainingError("Choose an active programme.", "programme_id")
    if not new and s.status != "planned":
        raise TrainingError("Only planned sessions can be changed.")
    if not new and s.capacity is not None and confirmed_count(s) > s.capacity:
        raise TrainingError(f"{confirmed_count(s)} people are already confirmed; capacity can't be lower.", "capacity")
    if new:
        db.session.add(s)
    db.session.flush()
    audit.record("training.session_saved", target=s, target_label=s.label, details={"new": new})
    db.session.commit()


def confirmed_count(s):
    return db.session.scalar(select(func.count(Nomination.id)).where(Nomination.session_id == s.id,
                                                                     Nomination.status == "approved"))


def seats_left(s):
    return None if s.capacity is None else max(s.capacity - confirmed_count(s), 0)


def upcoming_sessions(today=None, only_open=False):
    today = today or date.today()
    stmt = select(TrainingSession).join(TrainingProgramme).where(
        TrainingSession.status == "planned", TrainingSession.end_date >= today, TrainingProgramme.status == "active")
    if only_open:
        stmt = stmt.where(TrainingSession.open_for_requests.is_(True))
    return list(db.session.scalars(stmt.order_by(TrainingSession.start_date)))


def cancel_session(actor, s, reason):
    if s.status != "planned":
        raise TrainingError("Only planned sessions can be cancelled.")
    if not (reason or "").strip():
        raise TrainingError("Give a reason.", "reason")
    s.status, s.notes = "cancelled", (reason.strip()[:500])
    for n in s.nominations.filter(Nomination.status.in_(ACTIVE_NOMINATIONS)):
        n.status = "withdrawn"
        n.decision_note = "Session cancelled: " + reason.strip()[:400]
        u = _user(n.employee)
        if u:
            notify(u, f"Training cancelled: {s.programme.title}", reason.strip()[:200],
                   link="/app/training/me", icon="x")
    audit.record("training.session_cancelled", target=s, target_label=s.label)
    db.session.commit()


# ================================================================ nominations
def _confirm_or_waitlist(n, s):
    left = seats_left(s)
    if left is not None and left <= 0:
        n.status = "waitlisted"
    else:
        n.status = "approved"
        n.cost = s.programme.cost_per_participant


def nominate(actor, org, s, employee, *, source, reason=None, development_action=None):
    """Create a nomination. Self-requests wait for the line manager; nominations by a manager or HR
    are confirmed straight away (or waitlisted if the session is full)."""
    from app.services.leave import line_manager
    if s.status != "planned" or s.end_date < date.today():
        raise TrainingError("This session is no longer taking nominations.")
    if employee.employment_status not in CURRENT_STATUSES:
        raise TrainingError("Only current employees can be nominated.")
    existing = db.session.scalar(select(Nomination).where(Nomination.session_id == s.id,
                                                          Nomination.employee_id == employee.id))
    if existing is not None and existing.status in ACTIVE_NOMINATIONS + ("completed",):
        raise TrainingError(f"{employee.full_name} is already on this session.")
    if source == "self" and not s.open_for_requests:
        raise TrainingError("This session is by nomination only.")
    approver, _ = line_manager(employee)
    n = existing or Nomination(session_id=s.id, employee_id=employee.id, organization_id=s.organization_id)
    n.source, n.reason = source, (reason or "").strip()[:500] or None
    n.approver_id = approver.id if approver else None
    n.requested_by_id = actor.id
    n.development_action_id = development_action.id if development_action else None
    n.decision_note = n.decided_at = n.decided_by_id = None
    n.attendance = n.result = n.score = n.completed_at = None
    if existing is None:
        db.session.add(n)
    if source == "self":
        n.status = "pending"
        target = _user(approver) if approver else None
        for u in ([target] if target else managers(org)):
            notify(u, f"{employee.full_name} requested training", s.label, link="/app/training/approvals",
                   icon="graduation-cap", category="approvals")
    else:
        _confirm_or_waitlist(n, s)
        n.decided_by_id, n.decided_at = actor.id, utcnow()
        u = _user(employee)
        if u and u.id != actor.id:
            notify(u, f"You've been nominated: {s.programme.title}",
                   f"{s.start_date:%d %b %Y}" + (" (waitlisted)" if n.status == "waitlisted" else ""),
                   link="/app/training/me", icon="graduation-cap")
    db.session.flush()
    audit.record("training.nominated", target=s, target_label=f"{employee.full_name} → {s.label}",
                 details={"source": source, "status": n.status})
    db.session.commit()
    return n


def can_decide(user, n):
    if n.status != "pending":
        return False
    me = employee_of(user)
    if me is not None and me.id == n.employee_id:
        return False
    if (me is not None and n.approver_id == me.id) or user.has_permission("training.manage"):
        return True
    # Stage 17: a colleague the line manager delegated approvals to
    if n.approver is not None and n.approver.user_id and user.has_permission("leave.approve"):
        from app.services.delegation import acting_for
        return n.approver.user_id in acting_for(user.id)
    return False


def decide(actor, n, approve, note=None):
    if not can_decide(actor, n):
        raise TrainingError("You can't decide this request.")
    note = (note or "").strip()[:500] or None
    if not approve and not note:
        raise TrainingError("Give a reason.", "note")
    if approve:
        _confirm_or_waitlist(n, n.session)
    else:
        n.status = "rejected"
    n.decided_by_id, n.decided_at, n.decision_note = actor.id, utcnow(), note
    u = _user(n.employee)
    if u:
        msg = {"approved": "approved", "waitlisted": "approved — you're on the waiting list",
               "rejected": "not approved"}[n.status]
        notify(u, f"Training request {msg}: {n.session.programme.title}", note, link="/app/training/me",
               icon="check" if approve else "x")
    audit.record(f"training.request_{'approved' if approve else 'rejected'}", target=n.session,
                 target_label=f"{n.employee.full_name} → {n.session.label}", details={"status": n.status})
    db.session.commit()


def withdraw(actor, n):
    me = employee_of(actor)
    is_self = me is not None and me.id == n.employee_id
    if not (is_self or actor.has_permission("training.manage")):
        raise TrainingError("You can't withdraw this nomination.")
    if n.status not in ACTIVE_NOMINATIONS or n.session.status != "planned":
        raise TrainingError("This nomination can't be withdrawn.")
    freed = n.status == "approved"
    n.status = "withdrawn"
    audit.record("training.withdrawn", target=n.session, target_label=f"{n.employee.full_name} → {n.session.label}")
    if freed:
        _promote_waitlist(n.session)
    db.session.commit()


def _promote_waitlist(s):
    db.session.flush()
    for w in s.nominations.filter(Nomination.status == "waitlisted").order_by(Nomination.created_at):
        if seats_left(s) in (None,) or seats_left(s) > 0:
            w.status, w.cost = "approved", s.programme.cost_per_participant
            db.session.flush()
            u = _user(w.employee)
            if u:
                notify(u, f"A place opened up: {s.programme.title}", f"You're confirmed for {s.start_date:%d %b %Y}.",
                       link="/app/training/me", icon="check")
        else:
            break


def pending_for(user):
    employee_of(user)
    stmt = select(Nomination).where(Nomination.status == "pending")
    rows = db.session.scalars(stmt.order_by(Nomination.created_at)).all()
    return [n for n in rows if can_decide(user, n)]


# ================================================================ completion
def complete_session(actor, org, s, records):
    """records: {nomination_id: {"attendance": "attended"|"absent", "result": ..., "score": ...}}"""
    if s.status != "planned":
        raise TrainingError("This session is already closed.")
    if s.start_date > date.today():
        raise TrainingError("A session can be completed once it has started.")
    confirmed = s.nominations.filter(Nomination.status == "approved").all()
    if not confirmed:
        raise TrainingError("Nobody is confirmed on this session.")
    for n in confirmed:
        r = records.get(n.id) or {}
        att = r.get("attendance")
        if att not in ("attended", "absent"):
            raise TrainingError(f"Record attendance for {n.employee.full_name}.")
        if att == "attended" and r.get("result") not in dict(RESULTS):
            raise TrainingError(f"Record a result for {n.employee.full_name}.")
    issued = 0
    for n in confirmed:
        r = records[n.id]
        n.attendance = r["attendance"]
        n.completed_at = utcnow()
        if n.attendance == "absent":
            n.status, n.result = "did_not_attend", None
            continue
        n.status, n.result = "completed", r["result"]
        try:
            n.score = Decimal(str(r.get("score"))) if r.get("score") not in (None, "") else None
        except Exception:
            raise TrainingError(f"Score for {n.employee.full_name} must be a number.")
        if n.result == "failed":
            continue
        p = s.programme
        if p.issues_certificate:
            db.session.add(Certificate(
                employee_id=n.employee_id, organization_id=s.organization_id, name=p.title,
                issuer=p.provider.name if p.provider else org.name, issued_on=s.end_date,
                expires_on=add_months(s.end_date, p.certificate_valid_months) if p.certificate_valid_months else None,
                nomination_id=n.id, verified=True, verified_by_id=actor.id, added_by_id=actor.id))
            issued += 1
        for skill in p.skills or []:
            _upgrade_skill(n.employee_id, s.organization_id, skill, 2, "training", f"{p.title} ({s.end_date:%b %Y})")
        if n.development_action is not None:
            n.development_action.status = "done"
    for n in s.nominations.filter(Nomination.status.in_(("pending", "waitlisted"))):
        n.status, n.decision_note = "withdrawn", "Session completed before a place was confirmed."
    s.status, s.completed_at = "completed", utcnow()
    audit.record("training.session_completed", target=s, target_label=s.label,
                 details={"attended": sum(1 for n in confirmed if n.attendance == "attended"), "certificates": issued})
    for n in confirmed:
        u = _user(n.employee)
        if u and n.status == "completed":
            notify(u, f"Training completed: {s.programme.title}", "Please tell us how it went.",
                   link="/app/training/me", icon="graduation-cap")
    db.session.commit()
    return issued


def _upgrade_skill(employee_id, org_id, skill, level, source, note):
    existing = db.session.scalar(select(EmployeeSkill).where(EmployeeSkill.employee_id == employee_id,
                                                             func.lower(EmployeeSkill.skill) == skill.lower()))
    if existing is None:
        db.session.add(EmployeeSkill(employee_id=employee_id, organization_id=org_id, skill=skill, level=level,
                                     source=source, note=note))
    elif existing.level < level:
        existing.level, existing.source, existing.note = level, source, note


def evaluate(actor, n, rating, comment):
    me = employee_of(actor)
    if me is None or me.id != n.employee_id or n.status != "completed":
        raise TrainingError("Only participants who completed the training can evaluate it.")
    try:
        rating = int(rating)
    except (TypeError, ValueError):
        rating = 0
    if not 1 <= rating <= 5:
        raise TrainingError("Choose a rating from 1 to 5.", "rating")
    n.evaluation_rating, n.evaluated_at = rating, utcnow()
    n.evaluation_comment = (comment or "").strip()[:2000] or None
    audit.record("training.evaluated", target=n.session, target_label=n.session.label, details={"rating": rating})
    db.session.commit()


def evaluation_summary(s):
    rows = [n for n in s.nominations if n.evaluation_rating]
    if not rows:
        return None
    return {"count": len(rows), "average": round(sum(n.evaluation_rating for n in rows) / len(rows), 1),
            "comments": [n.evaluation_comment for n in rows if n.evaluation_comment]}


# ================================================================ certificates
def add_certificate(actor, employee, values, upload=None, *, verified):
    name = (values.get("name") or "").strip()
    if not name:
        raise TrainingError("Enter the certificate name.", "name")
    issued, expires = values.get("issued_on"), values.get("expires_on")
    if issued is None:
        raise TrainingError("Enter the date issued.", "issued_on")
    if expires is not None and expires < issued:
        raise TrainingError("It expires before it was issued.", "expires_on")
    f = None
    if upload is not None and getattr(upload, "filename", ""):
        data = upload.read()
        try:
            ctype, _ = sniff_document(data, upload.filename, current_app.config["DOCUMENT_MAX_BYTES"])
        except UploadError as e:
            raise TrainingError(str(e), "file")
        f = save_file(organization_id=employee.organization_id, category="certificate", filename=upload.filename,
                      content_type=ctype, data=data, uploaded_by_id=actor.id)
    c = Certificate(employee_id=employee.id, organization_id=employee.organization_id, name=name[:200],
                    issuer=(values.get("issuer") or "").strip()[:160] or None,
                    number=(values.get("number") or "").strip()[:80] or None, issued_on=issued, expires_on=expires,
                    file_id=f.id if f else None, verified=verified, verified_by_id=actor.id if verified else None,
                    added_by_id=actor.id)
    db.session.add(c)
    db.session.flush()
    audit.record("training.certificate_added", target=employee, target_label=employee.full_name,
                 details={"certificate_id": c.id, "verified": verified})
    if not verified:
        for u in managers(_org(employee)):
            notify(u, f"{employee.full_name} added a certificate to verify", c.name,
                   link="/app/training/certificates?show=unverified", icon="badge-check")
    db.session.commit()
    return c


def _org(employee):
    from app.models import Organization
    return db.session.get(Organization, employee.organization_id)


def verify_certificate(actor, c):
    c.verified, c.verified_by_id = True, actor.id
    audit.record("training.certificate_verified", target=c.employee, target_label=c.employee.full_name,
                 details={"certificate_id": c.id})
    db.session.commit()


def expiring_certificates(within_days=EXPIRY_WARNING_DAYS, today=None):
    today = today or date.today()
    rows = db.session.scalars(select(Certificate).join(Employee).where(
        Certificate.expires_on.is_not(None), Certificate.expires_on <= today + timedelta(days=within_days),
        Employee.employment_status.in_(CURRENT_STATUSES)).order_by(Certificate.expires_on))
    return list(rows)


def cert_state(c, today=None):
    today = today or date.today()
    if c.expires_on is None:
        return "valid"
    if c.expires_on < today:
        return "expired"
    if c.expires_on <= today + timedelta(days=EXPIRY_WARNING_DAYS):
        return "expiring"
    return "valid"


# ================================================================ skills
def set_skill(actor, employee, skill, level, note=None, source="manager"):
    skill = (skill or "").strip()[:80]
    if not skill:
        raise TrainingError("Enter a skill.", "skill")
    try:
        level = int(level)
    except (TypeError, ValueError):
        level = 0
    if level not in dict(SKILL_LEVELS):
        raise TrainingError("Choose a level.", "level")
    existing = db.session.scalar(select(EmployeeSkill).where(EmployeeSkill.employee_id == employee.id,
                                                             func.lower(EmployeeSkill.skill) == skill.lower()))
    if existing is None:
        existing = EmployeeSkill(employee_id=employee.id, organization_id=employee.organization_id, skill=skill)
        db.session.add(existing)
    existing.level, existing.source, existing.note = level, source, (note or "").strip()[:200] or None
    audit.record("training.skill_set", target=employee, target_label=employee.full_name,
                 details={"skill": skill, "level": level, "source": source})
    db.session.commit()
    return existing


def skill_search(q=None, min_level=1):
    stmt = select(EmployeeSkill).join(Employee).where(EmployeeSkill.level >= min_level,
                                                     Employee.employment_status.in_(CURRENT_STATUSES))
    if q:
        stmt = stmt.where(func.lower(EmployeeSkill.skill).like(f"%{q.lower()}%"))
    return list(db.session.scalars(stmt.order_by(EmployeeSkill.skill, EmployeeSkill.level.desc())))


def skill_catalogue():
    rows = db.session.execute(select(EmployeeSkill.skill, func.count(EmployeeSkill.id)).group_by(EmployeeSkill.skill)
                              .order_by(func.count(EmployeeSkill.id).desc()).limit(40)).all()
    return rows


# ================================================================ reporting
def cost_report(year):
    """Spend for completed sessions ending in the year: per-participant costs of people who attended
    plus each session's fixed cost."""
    sessions = db.session.scalars(select(TrainingSession).where(
        TrainingSession.status == "completed", TrainingSession.end_date >= date(year, 1, 1),
        TrainingSession.end_date <= date(year, 12, 31))).all()
    by_prog, by_dept = defaultdict(lambda: {"sessions": 0, "participants": 0, "hours": Decimal(0), "cost": Decimal(0)}), \
        defaultdict(lambda: {"participants": 0, "cost": Decimal(0)})
    total = Decimal(0)
    for s in sessions:
        attended = [n for n in s.nominations if n.attendance == "attended"]
        fixed = Decimal(s.fixed_cost or 0)
        share = fixed / len(attended) if attended else Decimal(0)
        row = by_prog[s.programme.title]
        row["sessions"] += 1
        row["cost"] += fixed
        total += fixed
        for n in attended:
            c = Decimal(n.cost or 0)
            row["participants"] += 1
            row["cost"] += c
            row["hours"] += Decimal(s.programme.duration_hours or 0)
            total += c
            dept = n.employee.department.name if n.employee.department else "No department"
            by_dept[dept]["participants"] += 1
            by_dept[dept]["cost"] += c + share
    return {"total": total.quantize(Decimal("0.01")), "sessions": len(sessions),
            "participants": sum(r["participants"] for r in by_prog.values()),
            "hours": sum((r["hours"] for r in by_prog.values()), Decimal(0)),
            "by_programme": sorted(by_prog.items(), key=lambda kv: -kv[1]["cost"]),
            "by_department": sorted(by_dept.items(), key=lambda kv: -kv[1]["cost"])}


def cost_csv(year):
    rep = cost_report(year)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Programme", "Sessions", "Participants", "Training hours", "Cost"])
    for name, r in rep["by_programme"]:
        w.writerow([name, r["sessions"], r["participants"], r["hours"], r["cost"].quantize(Decimal("0.01"))])
    w.writerow([])
    w.writerow(["Department", "", "Participants", "", "Cost (incl. share of session costs)"])
    for name, r in rep["by_department"]:
        w.writerow([name, "", r["participants"], "", r["cost"].quantize(Decimal("0.01"))])
    w.writerow(["TOTAL", rep["sessions"], rep["participants"], rep["hours"], rep["total"]])
    audit.record("training.report_exported", details={"year": year}, commit=True)
    return buf.getvalue()


def history(employee):
    noms = db.session.scalars(select(Nomination).join(TrainingSession).where(Nomination.employee_id == employee.id)
                              .order_by(TrainingSession.start_date.desc())).all()
    certs = db.session.scalars(select(Certificate).where(Certificate.employee_id == employee.id)
                               .order_by(Certificate.issued_on.desc())).all()
    skills = db.session.scalars(select(EmployeeSkill).where(EmployeeSkill.employee_id == employee.id)
                                .order_by(EmployeeSkill.skill)).all()
    return noms, certs, skills


def overview(today=None):
    today = today or date.today()
    year_start = date(today.year, 1, 1)
    return {
        "upcoming": upcoming_sessions(today)[:8],
        "pending": db.session.scalar(select(func.count(Nomination.id)).where(Nomination.status == "pending")),
        "expiring": expiring_certificates(today=today)[:8],
        "unverified": db.session.scalar(select(func.count(Certificate.id)).where(Certificate.verified.is_(False))),
        "completed_ytd": db.session.scalar(select(func.count(Nomination.id)).join(TrainingSession).where(
            Nomination.status == "completed", TrainingSession.end_date >= year_start)),
        "cost_ytd": cost_report(today.year)["total"],
    }
