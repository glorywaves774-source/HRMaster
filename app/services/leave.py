"""Leave engine (Stage 7).

Balances are *derived*, never stored as a running number, so they cannot drift:

    available = entitlement(year) + adjustments(year) − approved days(year) − pending days(year)

* entitlement(year): the type's annual entitlement; pro-rated by whole months for the
  year the employee joined; zero until ``eligible_after_months`` of service; for
  ``monthly`` accrual only the months elapsed so far count in the current year.
* adjustments: opening balances, carry-over from the previous year and manual changes,
  each an audited LeaveAdjustment row.
* Days of a request are counted per the type's unit: working days use the employee's
  own schedule and the organization's holidays (Stage 6); calendar days count every day.
  A request spanning two years is split between them.

Workflow: step 1 is the line manager (supervisor, else head of the employee's
department); step 2 is HR when the leave type requires it. Anyone with
``leave.manage`` can decide any step. Nobody can decide their own request.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from flask import current_app
from sqlalchemy import func, or_, select

from app.extensions import db
from app.models import (Department, Employee, LeaveAdjustment, LeaveApproval, LeaveRequest, LeaveType, User, utcnow)
from app.services import audit
from app.services import employees as emp_svc
from app.services.notifications import notify

ZERO = Decimal("0")

# Ghana defaults — Labour Act, 2003 (Act 651). Verified Nov 2026: the Labour Bill that would
# raise maternity leave to 14 weeks and add statutory paternity/compassionate leave has not
# been passed; update these types if it is enacted.
GHANA_DEFAULTS = [
    dict(code="ANNUAL", name="Annual leave", color="#2563eb", unit="working_days", paid=True, accrual="upfront",
         annual_entitlement=15, max_carry_over=5, eligible_after_months=0, min_notice_days=7, sort_order=10,
         legal_note="Act 651 s.20: at least 15 working days with full pay after 12 months' continuous service.",
         description="Pro-rated in the year of joining. Up to 5 unused days carry over (organization policy)."),
    dict(code="SICK", name="Sick leave", color="#dc2626", unit="working_days", paid=True, accrual="upfront",
         annual_entitlement=10, max_carry_over=0, requires_attachment=True, sort_order=20,
         legal_note="Organization policy. Attach a medical certificate.",
         description="Medical certificate from a recognised medical practitioner required."),
    dict(code="MATERNITY", name="Maternity leave", color="#db2777", unit="calendar_days", paid=True,
         accrual="per_request", max_days_per_request=98, gender="female", requires_attachment=True,
         requires_hr_approval=True, sort_order=30,
         legal_note="Act 651 s.57: at least 12 weeks with full pay, +2 weeks for abnormal or multiple births.",
         description="84 calendar days (12 weeks); up to 98 days where the extension applies. Attach the medical certificate."),
    dict(code="PATERNITY", name="Paternity leave", color="#0d9488", unit="working_days", paid=True,
         accrual="per_request", max_days_per_request=5, gender="male", sort_order=40,
         legal_note="Not yet statutory in Ghana (proposed in the Labour Bill). Organization policy.",
         description="Up to 5 working days within three months of the birth."),
    dict(code="COMPASSIONATE", name="Compassionate leave", color="#7c3aed", unit="working_days", paid=True,
         accrual="per_request", max_days_per_request=5, sort_order=50,
         legal_note="Organization policy (the Labour Bill proposes up to 5 days).",
         description="Bereavement of a close relative or a serious emergency."),
    dict(code="STUDY", name="Study leave", color="#ca8a04", unit="working_days", paid=True, accrual="per_request",
         max_days_per_request=30, requires_attachment=True, requires_hr_approval=True, min_notice_days=14,
         sort_order=60, legal_note="Organization policy.", description="Examinations and approved courses."),
    dict(code="UNPAID", name="Unpaid leave", color="#64748b", unit="working_days", paid=False,
         accrual="per_request", max_days_per_request=60, requires_hr_approval=True, sort_order=70,
         legal_note="Organization policy. Deducted from pay (Stage 8).", description="Leave without pay."),
]


class LeaveError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def d1(x):
    return Decimal(str(x or 0)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def half(x):
    """Round to the nearest half day."""
    return (Decimal(str(x)) * 2).quantize(Decimal("1"), rounding=ROUND_HALF_UP) / 2


# ---------------------------------------------------------------- policy
def load_defaults(actor, country_code):
    if (country_code or "").upper() != "GH":
        raise LeaveError("Built-in defaults are available for Ghana. Create your leave types manually.")
    existing = set(db.session.scalars(select(LeaveType.code)))
    added = 0
    for spec in GHANA_DEFAULTS:
        if spec["code"] in existing:
            continue
        db.session.add(LeaveType(**spec))
        added += 1
    db.session.flush()
    audit.record("leave.types_loaded", details={"added": added, "country": "GH"})
    db.session.commit()
    return added


def types_for(employee, include_archived=False):
    stmt = select(LeaveType).order_by(LeaveType.sort_order, LeaveType.name)
    if not include_archived:
        stmt = stmt.where(LeaveType.status == "active")
    out = []
    for t in db.session.scalars(stmt):
        if t.gender != "any" and employee.gender != t.gender:
            continue
        out.append(t)
    return out


# ---------------------------------------------------------------- day counting
def count_days(employee, leave_type, start, end, org):
    """Days charged per year: {year: Decimal}. Working-day types skip the employee's rest
    days and public holidays."""
    if end < start:
        raise LeaveError("The end date must be on or after the start date.", "end_date")
    if (end - start).days > 366:
        raise LeaveError("A single request cannot exceed one year.", "end_date")
    per_year = defaultdict(lambda: ZERO)
    if leave_type.unit == "calendar_days":
        d = start
        while d <= end:
            per_year[d.year] += 1
            d += timedelta(days=1)
        return dict(per_year)
    from app.services.attendance import Calendar
    cal = Calendar(start, end, [employee.id])
    d = start
    while d <= end:
        sched = cal.schedule_for(employee.id, d)
        workday = (d.weekday() in sched.days) if sched else d.weekday() < 5
        if workday and cal.holiday(d) is None:
            per_year[d.year] += 1
        d += timedelta(days=1)
    return {y: Decimal(v) for y, v in per_year.items()}


# ---------------------------------------------------------------- balances
def months_between(a: date, b: date):
    return (b.year - a.year) * 12 + (b.month - a.month)


def entitlement(employee, leave_type, year, today=None):
    if not leave_type.tracks_balance:
        return ZERO
    today = today or date.today()
    base = Decimal(leave_type.annual_entitlement)
    year_start, year_end = date(year, 1, 1), date(year, 12, 31)
    hire = employee.hire_date
    if hire > year_end:
        return ZERO
    if employee.exit_date and employee.exit_date < year_start:
        return ZERO
    eligible_from = hire
    if leave_type.eligible_after_months:
        m = hire.month - 1 + leave_type.eligible_after_months
        eligible_from = date(hire.year + m // 12, m % 12 + 1, min(hire.day, 28))
        if eligible_from > year_end:
            return ZERO
    first = max(year_start, eligible_from)          # first day leave accrues in this year
    months = 12 - (first.month - 1)                   # whole months from that month to December
    if leave_type.accrual == "monthly" and year == today.year:
        elapsed = today.month - first.month + 1       # months accrued so far this year
        months = max(0, min(months, elapsed))
    elif leave_type.accrual == "monthly" and year > today.year:
        months = 0
    return half(base * months / 12)


@dataclass
class Balance:
    leave_type: LeaveType
    year: int
    entitled: Decimal
    adjustments: Decimal
    taken: Decimal
    pending: Decimal

    @property
    def available(self):
        return self.entitled + self.adjustments - self.taken - self.pending

    @property
    def remaining_after_taken(self):
        return self.entitled + self.adjustments - self.taken


def _used(employee_id, type_id, year, status, exclude_request_id=None):
    """Days charged to ``year`` by requests in ``status`` (requests spanning years are split)."""
    stmt = select(LeaveRequest).where(LeaveRequest.employee_id == employee_id, LeaveRequest.leave_type_id == type_id,
                                      LeaveRequest.status == status, LeaveRequest.start_date <= date(year, 12, 31),
                                      LeaveRequest.end_date >= date(year, 1, 1))
    if exclude_request_id:
        stmt = stmt.where(LeaveRequest.id != exclude_request_id)
    total = ZERO
    for r in db.session.scalars(stmt):
        if r.start_date.year == r.end_date.year:
            total += Decimal(r.days)
        else:  # spans New Year: charge only this year's share
            total += count_days(r.employee, r.leave_type, r.start_date, r.end_date, None).get(year, ZERO)
    return total


def balance(employee, leave_type, year, exclude_request_id=None):
    adj = db.session.scalar(select(func.coalesce(func.sum(LeaveAdjustment.days), 0)).where(
        LeaveAdjustment.employee_id == employee.id, LeaveAdjustment.leave_type_id == leave_type.id,
        LeaveAdjustment.year == year)) or 0
    return Balance(leave_type, year, entitlement(employee, leave_type, year), d1(adj),
                   _used(employee.id, leave_type.id, year, "approved", exclude_request_id),
                   _used(employee.id, leave_type.id, year, "pending", exclude_request_id))


def balances(employee, year):
    return [balance(employee, t, year) for t in types_for(employee) if t.tracks_balance]


# ---------------------------------------------------------------- validation & submission
def overlapping(employee_id, start, end, exclude_id=None):
    stmt = select(LeaveRequest).where(LeaveRequest.employee_id == employee_id,
                                      LeaveRequest.status.in_(("pending", "approved")),
                                      LeaveRequest.start_date <= end, LeaveRequest.end_date >= start)
    if exclude_id:
        stmt = stmt.where(LeaveRequest.id != exclude_id)
    return db.session.scalar(stmt)


def validate_request(employee, leave_type, start, end, org, *, attachment=None, by_hr=False, today=None,
                     exclude_id=None):
    today = today or date.today()
    if not employee.is_current or employee.employment_status == "suspended":
        raise LeaveError("Leave cannot be requested for this employee's current status.")
    if leave_type.status != "active":
        raise LeaveError("This leave type is no longer available.", "leave_type_id")
    if leave_type.gender != "any" and employee.gender != leave_type.gender:
        raise LeaveError(f"{leave_type.name} is only available to {leave_type.gender} employees "
                         "(check the gender on the employee record).", "leave_type_id")
    if start < employee.hire_date:
        raise LeaveError("Leave cannot start before the employment date.", "start_date")
    if not by_hr:
        if start < today - timedelta(days=7):
            raise LeaveError("Leave that started more than 7 days ago must be recorded by HR.", "start_date")
        if leave_type.min_notice_days and (start - today).days < leave_type.min_notice_days:
            raise LeaveError(f"{leave_type.name} needs at least {leave_type.min_notice_days} days' notice. "
                             "Speak to your manager if this is urgent.", "start_date")
    if leave_type.requires_attachment and not attachment and not by_hr:
        raise LeaveError(f"{leave_type.name} requires a supporting document (e.g. medical certificate).", "attachment")
    per_year = count_days(employee, leave_type, start, end, org)
    total = sum(per_year.values(), ZERO)
    if total <= 0:
        raise LeaveError("The selected dates contain no working days (weekends and public holidays are not counted).",
                         "end_date")
    if leave_type.max_days_per_request and total > Decimal(leave_type.max_days_per_request):
        raise LeaveError(f"{leave_type.name} is limited to {d1(leave_type.max_days_per_request)} "
                         f"{leave_type.unit_label} per request.", "end_date")
    clash = overlapping(employee.id, start, end, exclude_id)
    if clash:
        raise LeaveError(f"These dates overlap another {clash.status} request "
                         f"({clash.start_date:%d %b}–{clash.end_date:%d %b}).", "start_date")
    if leave_type.tracks_balance and not leave_type.allow_negative:
        for year, days in per_year.items():
            bal = balance(employee, leave_type, year, exclude_request_id=exclude_id)
            if days > bal.available:
                raise LeaveError(f"Not enough {leave_type.name.lower()} for {year}: {d1(bal.available)} "
                                 f"{leave_type.unit_label} available, {d1(days)} requested.", "end_date")
    return total


def line_manager(employee):
    """(employee, user) of the person who approves step 1, or (None, None)."""
    if employee.supervisor and employee.supervisor.is_current and employee.supervisor.user and \
            employee.supervisor.user.active:
        return employee.supervisor, employee.supervisor.user
    dept = employee.department
    seen = set()
    while dept is not None and dept.id not in seen:  # nearest head up the hierarchy
        seen.add(dept.id)
        head = dept.head
        if head and head.id != employee.id and head.is_current and head.user and head.user.active:
            return head, head.user
        dept = dept.parent
    return None, None


def hr_users():
    return [u for u in db.session.scalars(select(User).where(User.active.is_(True), User.organization_id.is_not(None)))
            if u.has_permission("leave.manage")]


def submit(actor, employee, leave_type, start, end, org, *, reason=None, relief_id=None, contact=None,
           attachment_upload=None, record_as_approved=False):
    by_hr = record_as_approved
    total = validate_request(employee, leave_type, start, end, org, attachment=attachment_upload, by_hr=by_hr)
    if relief_id:
        relief = db.session.get(Employee, relief_id)
        if relief is None or relief.organization_id != employee.organization_id or relief.id == employee.id:
            raise LeaveError("Choose a valid colleague to cover.", "relief_employee_id")
    req = LeaveRequest(employee_id=employee.id, leave_type_id=leave_type.id, start_date=start, end_date=end,
                       days=total, reason=(reason or "").strip()[:500] or None, relief_employee_id=relief_id or None,
                       contact_during_leave=(contact or "").strip()[:120] or None, submitted_by_id=actor.id)
    if attachment_upload is not None and getattr(attachment_upload, "filename", ""):
        from app.storage import save_file, sniff_document
        data = attachment_upload.read()
        ctype, _ = sniff_document(data, attachment_upload.filename, current_app.config["DOCUMENT_MAX_BYTES"])
        f = save_file(organization_id=employee.organization_id, category="leave_attachment",
                      filename=attachment_upload.filename, content_type=ctype, data=data, uploaded_by_id=actor.id)
        req.attachment_file_id = f.id
    db.session.add(req)
    db.session.flush()
    if record_as_approved:
        req.status, req.total_steps, req.current_step, req.decided_at = "approved", 1, 1, utcnow()
        db.session.add(LeaveApproval(request_id=req.id, step=1, role="hr", decision="approved", decided_by_id=actor.id,
                                     decided_at=utcnow(), note="Recorded by HR"))
        audit.record("leave.recorded", target=employee, target_label=employee.full_name, details=_details(req))
        _notify_employee(req, "Leave recorded",
                         f"{leave_type.name}: {start:%d %b} – {end:%d %b} ({d1(total)} {leave_type.unit_label}).")
        db.session.commit()
        return req
    manager_emp, manager_user = line_manager(employee)
    steps = []
    if manager_user is not None and manager_user.id != actor.id:
        steps.append(("manager", manager_emp.id))
    if leave_type.requires_hr_approval or not steps:
        steps.append(("hr", None))
    for i, (role, emp_id) in enumerate(steps, 1):
        db.session.add(LeaveApproval(request_id=req.id, step=i, role=role, approver_employee_id=emp_id))
    req.total_steps, req.current_step = len(steps), 1
    db.session.flush()
    audit.record("leave.requested", target=employee, target_label=employee.full_name, details=_details(req))
    _notify_approvers(req)
    db.session.commit()
    return req


def _details(req):
    return {"request_id": req.id, "type": req.leave_type.code if req.leave_type else req.leave_type_id,
            "start": req.start_date.isoformat(), "end": req.end_date.isoformat(), "days": str(d1(req.days))}


# ---------------------------------------------------------------- approvals
def current_approval(req):
    return next((a for a in req.approvals if a.step == req.current_step), None)


def approvers_for(req):
    step = current_approval(req)
    if step is None:
        return []
    if step.role == "manager" and step.approver_employee and step.approver_employee.user:
        from app.services.delegation import delegates_of
        manager = step.approver_employee.user
        users = [manager] + [d for d in delegates_of(manager.id) if d.id != manager.id]  # Stage 17 delegation
    else:
        users = hr_users()
    return [u for u in users if u.active and u.id != req.employee.user_id]


def acting_for_manager(user, req):
    """The manager on whose behalf ``user`` would decide the current step through a delegation, else None."""
    step = current_approval(req)
    if step is None or step.role != "manager" or step.approver_employee is None:
        return None
    mgr_user_id = step.approver_employee.user_id
    if mgr_user_id is None or mgr_user_id == user.id or not user.has_permission("leave.approve"):
        return None
    from app.services.delegation import acting_for
    return step.approver_employee.user if mgr_user_id in acting_for(user.id) else None


def can_decide(user, req):
    if req.status != "pending" or req.employee.user_id == user.id:
        return False
    step = current_approval(req)
    if step is None:
        return False
    if user.has_permission("leave.manage"):
        return True
    if (step.role == "manager" and user.has_permission("leave.approve") and step.approver_employee is not None
            and step.approver_employee.user_id == user.id):
        return True
    return acting_for_manager(user, req) is not None


def can_view(user, req):
    if req.employee.user_id == user.id or user.has_permission("leave.manage"):
        return True
    if any(a.approver_employee and a.approver_employee.user_id == user.id for a in req.approvals):
        return True
    if req.status == "pending" and acting_for_manager(user, req) is not None:
        return True
    if any(a.decided_by_id == user.id for a in req.approvals):  # e.g. a delegate who decided it
        return True
    return user.has_permission("leave.approve") and emp_svc.can_view(user, req.employee)


def decide(actor, req, approve: bool, note, org):
    if not can_decide(actor, req):
        raise LeaveError("You cannot decide on this request.")
    step = current_approval(req)
    on_behalf = acting_for_manager(actor, req) if not actor.has_permission("leave.manage") else None
    note = (note or "").strip()[:500] or None
    if not approve and not note:
        raise LeaveError("Please give a reason when declining a request.", "note")
    if on_behalf is not None:  # Stage 17: record who decided and for whom
        note = (f"{note} — " if note else "") + f"decided by {actor.full_name} on behalf of {on_behalf.full_name}"
        note = note[:500]
    step.decision, step.decided_by_id, step.decided_at, step.note = ("approved" if approve else "rejected"), actor.id, \
        utcnow(), note
    if approve:
        # Re-check the balance at approval time (another request may have been approved meanwhile)
        if req.leave_type.tracks_balance and not req.leave_type.allow_negative:
            for year, days in count_days(req.employee, req.leave_type, req.start_date, req.end_date, org).items():
                bal = balance(req.employee, req.leave_type, year, exclude_request_id=req.id)
                if days > bal.remaining_after_taken - (bal.pending):
                    raise LeaveError(f"Approving would exceed the {year} balance "
                                     f"({d1(bal.remaining_after_taken - bal.pending)} available).")
        if req.current_step < req.total_steps:
            req.current_step += 1
            audit.record("leave.step_approved", target=req.employee, target_label=req.employee.full_name,
                         details={**_details(req), "step": step.step})
            _notify_approvers(req)
        else:
            req.status, req.decided_at = "approved", utcnow()
            audit.record("leave.approved", target=req.employee, target_label=req.employee.full_name, details=_details(req))
            _notify_employee(req, "Leave approved",
                             f"{req.leave_type.name}: {req.start_date:%d %b} – {req.end_date:%d %b}"
                             + (f". Note: {note}" if note else ""))
            if req.relief_employee and req.relief_employee.user and req.relief_employee.user.active:
                notify(req.relief_employee.user, f"You are covering for {req.employee.display_name}",
                       f"{req.start_date:%d %b} – {req.end_date:%d %b}", link="/app/leave/me", icon="users")
    else:
        req.status, req.decided_at = "rejected", utcnow()
        audit.record("leave.rejected", target=req.employee, target_label=req.employee.full_name,
                     details={**_details(req), "note": note})
        _notify_employee(req, "Leave request declined", f"{req.leave_type.name}: {note}")
    db.session.commit()


def cancel(actor, req, reason, org, today=None):
    today = today or date.today()
    is_owner = req.employee.user_id == actor.id
    is_hr = actor.has_permission("leave.manage")
    if req.status not in ("pending", "approved"):
        raise LeaveError("Only pending or approved requests can be cancelled.")
    if not (is_owner or is_hr):
        raise LeaveError("You cannot cancel this request.")
    if req.status == "approved" and not is_hr and req.start_date <= today:
        raise LeaveError("Leave that has started can only be cancelled by HR.")
    was = req.status
    req.status, req.cancelled_by_id = "cancelled", actor.id
    req.cancel_reason = (reason or "").strip()[:255] or None
    audit.record("leave.cancelled", target=req.employee, target_label=req.employee.full_name,
                 details={**_details(req), "was": was, "reason": req.cancel_reason})
    if not is_owner:
        _notify_employee(req, "Leave cancelled by HR", req.cancel_reason or "")
    elif was == "pending":
        for u in approvers_for(req):
            notify(u, f"{req.employee.display_name} cancelled a leave request",
                   f"{req.leave_type.name}: {req.start_date:%d %b} – {req.end_date:%d %b}", link="/app/leave/approvals",
                   icon="calendar-days")
    db.session.commit()


def _notify_approvers(req):
    for u in approvers_for(req):
        notify(u, f"Leave request from {req.employee.display_name}",
               f"{req.leave_type.name}: {req.start_date:%d %b} – {req.end_date:%d %b} ({d1(req.days)} days)",
               link=f"/app/leave/requests/{req.id}", icon="calendar-days", category="approvals")


def _notify_employee(req, title, body):
    u = req.employee.user
    if u is not None and u.active:
        notify(u, title, body, link=f"/app/leave/requests/{req.id}", icon="calendar-check")


# ---------------------------------------------------------------- queries for views
def leave_map(employee_ids, start, end, statuses=("approved",)):
    """{(employee_id, date): LeaveRequest} for approved leave in a range."""
    out = {}
    if not employee_ids:
        return out
    for r in db.session.scalars(select(LeaveRequest).where(
            LeaveRequest.employee_id.in_(employee_ids), LeaveRequest.status.in_(statuses),
            LeaveRequest.start_date <= end, LeaveRequest.end_date >= start)):
        d = max(r.start_date, start)
        while d <= min(r.end_date, end):
            out[(r.employee_id, d)] = r
            d += timedelta(days=1)
    return out


def pending_for(user):
    reqs = db.session.scalars(select(LeaveRequest).where(LeaveRequest.status == "pending")
                              .order_by(LeaveRequest.start_date)).all()
    return [r for r in reqs if can_decide(user, r)]


def carry_over(actor, year, org):
    """Move unused balance (capped by each type's max_carry_over) from ``year`` into
    ``year + 1`` as carry_over adjustments. Idempotent per employee/type."""
    moved = 0
    types = [t for t in db.session.scalars(select(LeaveType).where(LeaveType.status == "active")) if t.tracks_balance]
    emps = db.session.scalars(select(Employee).where(Employee.employment_status.in_(("probation", "active", "suspended")))).all()
    for e in emps:
        for t in types:
            if t.gender != "any" and e.gender != t.gender:
                continue
            exists = db.session.scalar(select(LeaveAdjustment.id).where(
                LeaveAdjustment.employee_id == e.id, LeaveAdjustment.leave_type_id == t.id,
                LeaveAdjustment.year == year + 1, LeaveAdjustment.kind == "carry_over"))
            if exists:
                continue
            bal = balance(e, t, year)
            amount = min(max(bal.remaining_after_taken, ZERO), Decimal(t.max_carry_over or 0))
            if amount > 0:
                db.session.add(LeaveAdjustment(employee_id=e.id, leave_type_id=t.id, year=year + 1, days=amount,
                                               kind="carry_over", reason=f"Carried over from {year}",
                                               created_by_id=actor.id))
                moved += 1
    audit.record("leave.carried_over", details={"from_year": year, "entries": moved})
    db.session.commit()
    return moved


def adjust(actor, employee, leave_type, year, days, reason, kind="adjustment"):
    days = d1(days)
    if days == 0:
        raise LeaveError("Enter a non-zero number of days.", "days")
    db.session.add(LeaveAdjustment(employee_id=employee.id, leave_type_id=leave_type.id, year=year, days=days,
                                   kind=kind, reason=reason.strip()[:255], created_by_id=actor.id))
    audit.record("leave.balance_adjusted", target=employee, target_label=employee.full_name,
                 details={"type": leave_type.code, "year": year, "days": str(days), "reason": reason[:255]})
    db.session.commit()
