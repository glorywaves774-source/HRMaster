"""Attendance engine (Stage 6).

Calculation rules (per record, recomputed whenever times change):

* The employee's schedule for the date is the latest ScheduleAssignment covering it,
  otherwise the organization's default schedule, otherwise none (no expectations).
* A day is a *workday* if the schedule includes that weekday and it is not a holiday.
* Late minutes = minutes after scheduled start, counted only when clock-in is later than
  start + late grace. Early minutes = minutes before scheduled end, counted only when
  clock-out is earlier than end − early grace.
* Worked minutes = (clock-out − clock-in) − breaks. Breaks = recorded breaks, or the
  schedule's unpaid break when none were recorded and the span exceeds it.
* Overtime = worked − scheduled minutes on a workday (all worked time on a rest day or
  holiday), counted only when it reaches the schedule's overtime threshold.
* Overnight shifts (end ≤ start) end on the next calendar day.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import current_app, has_request_context, request
from sqlalchemy import and_, or_, select

from app.extensions import db
from app.models import (AttendanceBreak, AttendanceCorrection, AttendancePunch, AttendanceRecord, Employee, Holiday,
                        ScheduleAssignment, WorkSchedule, utcnow)
from app.services import audit
from app.services import employees as emp_svc
from app.services.notifications import notify
from app.tenancy import current_tenant_id

CURRENT = ("probation", "active", "suspended")


class AttendanceError(ValueError):
    pass


# ---------------------------------------------------------------- time helpers
def org_tz(org):
    try:
        return ZoneInfo(org.timezone or "Africa/Accra")
    except Exception:
        return ZoneInfo("UTC")


def aware(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def local_now(org):
    return datetime.now(org_tz(org))


def local_dt(org, d: date, t: time):
    return datetime.combine(d, t, tzinfo=org_tz(org))


def minutes(delta):
    return int(delta.total_seconds() // 60)


def fmt_minutes(m):
    if not m:
        return "0m"
    h, mm = divmod(int(m), 60)
    return f"{h}h {mm:02d}m" if h else f"{mm}m"


# ---------------------------------------------------------------- schedules & holidays
def default_schedule():
    return db.session.scalar(select(WorkSchedule).where(WorkSchedule.is_default.is_(True),
                                                        WorkSchedule.status == "active"))


class Calendar:
    """Pre-loaded schedules/holidays for a date range (avoids per-day queries)."""

    def __init__(self, start: date, end: date, employee_ids=None):
        self.default = default_schedule()
        stmt = select(ScheduleAssignment).where(ScheduleAssignment.start_date <= end, or_(
            ScheduleAssignment.end_date.is_(None), ScheduleAssignment.end_date >= start))
        if employee_ids is not None:
            stmt = stmt.where(ScheduleAssignment.employee_id.in_(employee_ids))
        self.assignments = defaultdict(list)
        for a in db.session.scalars(stmt.order_by(ScheduleAssignment.start_date, ScheduleAssignment.id)):
            self.assignments[a.employee_id].append(a)
        self.holidays = {}
        for h in db.session.scalars(select(Holiday).where(Holiday.date >= start, Holiday.date <= end)):
            self.holidays.setdefault(h.date, h)
        from app.services.leave import leave_map  # approved leave (Stage 7)
        self.leaves = leave_map(list(employee_ids) if employee_ids is not None else [], start, end) \
            if employee_ids is not None else {}

    def leave(self, employee_id, d):
        return self.leaves.get((employee_id, d))

    def schedule_for(self, employee_id, d):
        chosen = None
        for a in self.assignments.get(employee_id, ()):
            if a.start_date <= d and (a.end_date is None or a.end_date >= d):
                chosen = a  # latest start wins (ordered)
        return chosen.schedule if chosen else self.default

    def holiday(self, d):
        return self.holidays.get(d)


def is_workday(schedule, d, holiday):
    return bool(schedule) and d.weekday() in schedule.days and holiday is None


def expected_window(org, schedule, d):
    start = local_dt(org, d, schedule.start_time)
    end = local_dt(org, d + timedelta(days=1) if schedule.overnight else d, schedule.end_time)
    return start, end


# ---------------------------------------------------------------- calculation
def recalculate(record, org, cal=None):
    cal = cal or Calendar(record.work_date, record.work_date, [record.employee_id])
    sched = cal.schedule_for(record.employee_id, record.work_date)
    hol = cal.holiday(record.work_date)
    workday = is_workday(sched, record.work_date, hol)
    record.schedule_id = sched.id if sched else None
    record.is_workday = workday
    cin, cout = aware(record.clock_in_at), aware(record.clock_out_at)
    late = early = worked = overtime = brk = 0
    if sched and workday and cin:
        start, end = expected_window(org, sched, record.work_date)
        if cin > start + timedelta(minutes=sched.late_grace_minutes):
            late = minutes(cin - start)
        if cout and cout < end - timedelta(minutes=sched.early_grace_minutes):
            early = minutes(end - cout)
    if cin and cout:
        span = minutes(cout - cin)
        recorded = sum(minutes(aware(b.end_at) - aware(b.start_at)) for b in record.breaks if b.end_at)
        if recorded:
            brk = recorded
        elif sched and span > sched.break_minutes and span >= 300:  # unrecorded break on a 5h+ day
            brk = sched.break_minutes
        worked = max(0, span - brk)
        extra = worked - (sched.scheduled_minutes if (sched and workday) else 0)
        threshold = sched.overtime_threshold_minutes if sched else 30
        overtime = extra if extra >= max(threshold, 1) else 0
    record.late_minutes, record.early_minutes = late, early
    record.break_minutes, record.worked_minutes, record.overtime_minutes = brk, worked, overtime
    if hol is not None:
        record.status = "holiday_work"
    elif not workday:
        record.status = "rest_day_work"
    elif cin and not cout:
        record.status = "late" if late else "in"
    else:
        record.status = "late" if late else "present"
    return record


# ---------------------------------------------------------------- self-service clocking
def _ip():
    return (request.remote_addr or "")[:45] if has_request_context() else None


def open_record(employee):
    """The record the employee is currently clocked into (handles overnight shifts)."""
    since = utcnow() - timedelta(hours=20)
    return db.session.scalar(select(AttendanceRecord).where(
        AttendanceRecord.employee_id == employee.id, AttendanceRecord.clock_in_at >= since,
        AttendanceRecord.clock_out_at.is_(None)).order_by(AttendanceRecord.clock_in_at.desc()))


def clock(actor, employee, action, org, at=None, source="web"):
    """action: in | out | break_start | break_end.

    ``at`` (Stage 19): the time an offline punch was made on the phone (UTC); defaults to now."""
    if not employee.is_current or employee.employment_status == "suspended":
        raise AttendanceError("Clocking is not available for your current employment status.")
    now = at or utcnow()
    today = now.astimezone(org_tz(org)).date() if at else local_now(org).date()
    rec = open_record(employee)
    if action == "in":
        if rec:
            raise AttendanceError("You are already clocked in.")
        rec = db.session.scalar(select(AttendanceRecord).where(AttendanceRecord.employee_id == employee.id,
                                                               AttendanceRecord.work_date == today))
        if rec and rec.clock_out_at:
            raise AttendanceError("You have already clocked out today. Submit a correction if this is wrong.")
        if rec is None:
            rec = AttendanceRecord(employee_id=employee.id, work_date=today, source=source)
            db.session.add(rec)
        rec.clock_in_at, rec.clock_in_ip = now, _ip()
    elif action == "out":
        if not rec:
            raise AttendanceError("You are not clocked in.")
        if at is not None and rec.clock_in_at and now < _aware(rec.clock_in_at):
            raise AttendanceError("That clock-out is earlier than the clock-in.")
        if rec.open_break:
            rec.open_break.end_at = now
        rec.clock_out_at, rec.clock_out_ip = now, _ip()
    elif action == "break_start":
        if not rec:
            raise AttendanceError("Clock in before starting a break.")
        if rec.open_break:
            raise AttendanceError("You are already on a break.")
        rec.breaks.append(AttendanceBreak(organization_id=rec.organization_id or current_tenant_id(), start_at=now))
    elif action == "break_end":
        if not rec or not rec.open_break:
            raise AttendanceError("You are not on a break.")
        rec.open_break.end_at = now
    else:
        raise AttendanceError("Unknown action.")
    db.session.flush()
    recalculate(rec, org)
    audit.record(f"attendance.{action}", target=employee, target_label=employee.full_name,
                 details={"work_date": rec.work_date.isoformat(), **({"offline_at": now.isoformat()} if at else {})})
    db.session.commit()
    return rec


# ---------------------------------------------------------------- manual entry / corrections
def to_utc(org, d: date, t: time | None, overnight_ref: time | None = None):
    if t is None:
        return None
    day = d
    if overnight_ref is not None and t < overnight_ref:  # clock-out after midnight
        day = d + timedelta(days=1)
    return local_dt(org, day, t).astimezone(timezone.utc)


def set_times(actor, employee, work_date, clock_in: time | None, clock_out: time | None, org, *, source="manual",
              notes=None):
    if clock_in is None and clock_out is None:
        raise AttendanceError("Enter a clock-in or clock-out time.")
    if work_date > local_now(org).date():
        raise AttendanceError("You cannot record attendance for a future date.")
    if work_date < employee.hire_date or (employee.exit_date and work_date > employee.exit_date):
        raise AttendanceError("The date is outside this person's employment period.")
    rec = db.session.scalar(select(AttendanceRecord).where(AttendanceRecord.employee_id == employee.id,
                                                           AttendanceRecord.work_date == work_date))
    before = None
    if rec is None:
        rec = AttendanceRecord(employee_id=employee.id, work_date=work_date)
        db.session.add(rec)
    else:
        before = {"in": rec.clock_in_at.isoformat() if rec.clock_in_at else None,
                  "out": rec.clock_out_at.isoformat() if rec.clock_out_at else None}
    cin = to_utc(org, work_date, clock_in) if clock_in else aware(rec.clock_in_at)
    cin_local_t = clock_in or (aware(rec.clock_in_at).astimezone(org_tz(org)).time() if rec.clock_in_at else None)
    cout = to_utc(org, work_date, clock_out, overnight_ref=cin_local_t) if clock_out else aware(rec.clock_out_at)
    if cin and cout and cout <= cin:
        raise AttendanceError("Clock-out must be after clock-in.")
    if cout and cin and (cout - cin) > timedelta(hours=20):
        raise AttendanceError("A shift cannot be longer than 20 hours.")
    rec.clock_in_at, rec.clock_out_at = cin, cout
    rec.source, rec.updated_by_id = source, actor.id
    if notes:
        rec.notes = notes[:500]
    for b in list(rec.breaks):  # recorded breaks outside the new window are dropped
        if (cin and aware(b.start_at) < cin) or (cout and aware(b.start_at) > cout):
            rec.breaks.remove(b)
    db.session.flush()
    recalculate(rec, org)
    audit.record("attendance.edited" if before else "attendance.recorded", target=employee,
                 target_label=employee.full_name, details={"work_date": work_date.isoformat(), "before": before,
                                                           "after": {"in": cin.isoformat() if cin else None,
                                                                     "out": cout.isoformat() if cout else None},
                                                           "source": source})
    return rec


def request_correction(actor, employee, work_date, clock_in, clock_out, reason, org):
    if clock_in is None and clock_out is None:
        raise AttendanceError("Enter the correct clock-in and/or clock-out time.")
    if work_date > local_now(org).date():
        raise AttendanceError("You cannot request a correction for a future date.")
    if work_date < local_now(org).date() - timedelta(days=60):
        raise AttendanceError("Corrections can only be requested for the last 60 days. Contact HR.")
    pending = db.session.scalar(select(AttendanceCorrection).where(
        AttendanceCorrection.employee_id == employee.id, AttendanceCorrection.work_date == work_date,
        AttendanceCorrection.status == "pending"))
    if pending:
        raise AttendanceError("You already have a pending correction for this date.")
    cin = to_utc(org, work_date, clock_in)
    cout = to_utc(org, work_date, clock_out, overnight_ref=clock_in)
    if cin and cout and cout <= cin:
        raise AttendanceError("Clock-out must be after clock-in.")
    c = AttendanceCorrection(employee_id=employee.id, work_date=work_date, clock_in_at=cin, clock_out_at=cout,
                             reason=reason.strip(), requested_by_id=actor.id)
    db.session.add(c)
    db.session.flush()
    audit.record("attendance.correction_requested", target=employee, target_label=employee.full_name,
                 details={"correction_id": c.id, "work_date": work_date.isoformat()})
    if employee.supervisor and employee.supervisor.user and employee.supervisor.user.active:
        notify(employee.supervisor.user, f"Attendance correction from {employee.display_name}",
               f"For {work_date:%d %b %Y}: {c.reason[:120]}", link="/app/attendance/corrections", icon="clock",
               category="approvals")
    db.session.commit()
    return c


def can_review(user, correction):
    if correction.employee.user_id == user.id:
        return False  # never approve your own request
    if user.has_permission("attendance.manage"):
        return True
    return user.has_permission("attendance.team") and emp_svc.can_view(user, correction.employee)


def review_correction(actor, correction, approve: bool, note, org):
    if correction.status != "pending":
        raise AttendanceError("This request has already been reviewed.")
    if not can_review(actor, correction):
        raise AttendanceError("You cannot review this request.")
    emp = correction.employee
    if approve:
        tz = org_tz(org)
        set_times(actor, emp, correction.work_date,
                  aware(correction.clock_in_at).astimezone(tz).time() if correction.clock_in_at else None,
                  aware(correction.clock_out_at).astimezone(tz).time() if correction.clock_out_at else None,
                  org, source="correction", notes=f"Correction #{correction.id}: {correction.reason}")
    correction.status = "approved" if approve else "rejected"
    correction.reviewed_by_id, correction.reviewed_at = actor.id, utcnow()
    correction.review_note = (note or "").strip()[:500] or None
    audit.record(f"attendance.correction_{correction.status}", target=emp, target_label=emp.full_name,
                 details={"correction_id": correction.id})
    if correction.requested_by and correction.requested_by.active and correction.requested_by_id != actor.id:
        notify(correction.requested_by, f"Attendance correction {correction.status}",
               f"{correction.work_date:%d %b %Y}" + (f" — {correction.review_note}" if correction.review_note else ""),
               link="/app/attendance/me", icon="clock")
    db.session.commit()


# ---------------------------------------------------------------- register & reports
@dataclass
class DayRow:
    employee: Employee
    record: AttendanceRecord | None
    schedule: WorkSchedule | None
    holiday: Holiday | None
    state: str  # present | late | in | absent | not_yet | rest_day | holiday | on_leave | no_schedule | not_employed
    leave: object = None


def employees_in_scope(user, d_from, d_to, department_id=None):
    stmt = emp_svc.scoped_employees(user).where(
        Employee.hire_date <= d_to, or_(Employee.exit_date.is_(None), Employee.exit_date >= d_from),
        Employee.employment_status.in_(CURRENT + ("resigned", "terminated", "retired", "deceased")))
    if department_id:
        from app.services.structure import descendant_ids
        stmt = stmt.where(Employee.department_id.in_(descendant_ids([department_id])))
    return list(db.session.scalars(stmt.order_by(Employee.first_name, Employee.last_name)))


def day_state(org, emp, d, rec, sched, hol, now_local, leave=None):
    if d < emp.hire_date or (emp.exit_date and d > emp.exit_date):
        return "not_employed"
    if rec and rec.clock_in_at:
        return rec.status if rec.status in ("late", "in") else ("present" if rec.is_workday else rec.status)
    if hol is not None:
        return "holiday"
    if leave is not None and (not sched or d.weekday() in sched.days):
        return "on_leave"
    if not sched:
        return "no_schedule"
    if d.weekday() not in sched.days:
        return "rest_day"
    if emp.employment_status == "suspended":
        return "suspended"
    if d == now_local.date():
        start, _ = expected_window(org, sched, d)
        if now_local < start + timedelta(minutes=sched.late_grace_minutes):
            return "not_yet"
    if d > now_local.date():
        return "upcoming"
    return "absent"


def daily_register(user, org, d, department_id=None):
    emps = employees_in_scope(user, d, d, department_id)
    ids = [e.id for e in emps]
    cal = Calendar(d, d, ids)
    recs = {r.employee_id: r for r in db.session.scalars(select(AttendanceRecord).where(
        AttendanceRecord.work_date == d, AttendanceRecord.employee_id.in_(ids)))} if ids else {}
    now_local = local_now(org)
    rows = []
    for e in emps:
        sched, hol, lv = cal.schedule_for(e.id, d), cal.holiday(d), cal.leave(e.id, d)
        state = day_state(org, e, d, recs.get(e.id), sched, hol, now_local, lv)
        if state != "not_employed":
            rows.append(DayRow(e, recs.get(e.id), sched, hol, state, lv))
    return rows, cal.holiday(d)


def period_summary(user, org, d_from, d_to, department_id=None, employees=None):
    """Per-employee totals for the period. ``employees`` (Stage 16 analytics) overrides the user's scope."""
    emps = employees if employees is not None else employees_in_scope(user, d_from, d_to, department_id)
    ids = [e.id for e in emps]
    cal = Calendar(d_from, d_to, ids)
    recs = defaultdict(dict)
    if ids:
        for r in db.session.scalars(select(AttendanceRecord).where(
                AttendanceRecord.work_date >= d_from, AttendanceRecord.work_date <= d_to,
                AttendanceRecord.employee_id.in_(ids))):
            recs[r.employee_id][r.work_date] = r
    now_local = local_now(org)
    out = []
    for e in emps:
        s = {"employee": e, "scheduled": 0, "present": 0, "late": 0, "late_minutes": 0, "absent": 0, "early": 0,
             "early_minutes": 0, "worked_minutes": 0, "overtime_minutes": 0, "rest_day_work": 0, "holidays": 0,
             "incomplete": 0, "leave": 0, "unpaid_leave": 0}
        d = d_from
        while d <= d_to:
            r = recs[e.id].get(d)
            sched, hol, lv = cal.schedule_for(e.id, d), cal.holiday(d), cal.leave(e.id, d)
            state = day_state(org, e, d, r, sched, hol, now_local, lv)
            if state != "not_employed":
                if is_workday(sched, d, hol) and d <= now_local.date() and state != "on_leave":
                    s["scheduled"] += 1
                if state == "holiday":
                    s["holidays"] += 1
                if state == "on_leave":
                    s["leave"] += 1
                    if not lv.leave_type.paid:
                        s["unpaid_leave"] += 1
                if state == "absent":
                    s["absent"] += 1
                if r and r.clock_in_at:
                    if r.is_workday:
                        s["present"] += 1
                    else:
                        s["rest_day_work"] += 1
                    if r.late_minutes:
                        s["late"] += 1
                        s["late_minutes"] += r.late_minutes
                    if r.early_minutes:
                        s["early"] += 1
                        s["early_minutes"] += r.early_minutes
                    if not r.clock_out_at and d < now_local.date():
                        s["incomplete"] += 1
                    s["worked_minutes"] += r.worked_minutes
                    s["overtime_minutes"] += r.overtime_minutes
            d += timedelta(days=1)
        s["rate"] = round(100 * s["present"] / s["scheduled"]) if s["scheduled"] else None
        out.append(s)
    return out


# ---------------------------------------------------------------- holidays
def load_statutory_holidays(actor, org, year):
    from app.holidays import provider_for
    provider = provider_for(org.country_code)
    if provider is None:
        raise AttendanceError("No built-in public-holiday calendar for your country yet. Add holidays manually.")
    added = 0
    for h in provider.proposed_holidays(year):
        exists = db.session.scalar(select(Holiday).where(Holiday.name == h["name"], Holiday.date.between(
            date(year, 1, 1), date(year, 12, 31))))
        if exists:
            continue
        moved = h["observed"] != h["actual"]
        db.session.add(Holiday(date=h["observed"], name=h["name"], kind="statutory",
                               statutory_date=h["actual"] if moved else None,
                               notes=f"Falls on {h['actual']:%a %d %b}; observed {h['observed']:%a %d %b}" if moved else None))
        added += 1
    audit.record("holiday.loaded", details={"year": year, "added": added, "country": org.country_code})
    db.session.flush()
    _recalculate_range(org, date(year, 1, 1), date(year, 12, 31))
    db.session.commit()
    return added


def _recalculate_range(org, d_from, d_to, employee_ids=None):
    """Re-run calculations after holiday/schedule changes so stored results stay accurate."""
    stmt = select(AttendanceRecord).where(AttendanceRecord.work_date >= d_from, AttendanceRecord.work_date <= d_to)
    if employee_ids is not None:
        stmt = stmt.where(AttendanceRecord.employee_id.in_(employee_ids))
    recs = db.session.scalars(stmt).all()
    if not recs:
        return 0
    cal = Calendar(d_from, d_to, employee_ids)
    for r in recs:
        recalculate(r, org, cal)
    return len(recs)


def recalculate_range(org, d_from, d_to, employee_ids=None):
    return _recalculate_range(org, d_from, d_to, employee_ids)


# ---------------------------------------------------------------- schedules
def assign_schedule(actor, org, schedule, employees, start_date, end_date=None):
    if end_date and end_date < start_date:
        raise AttendanceError("The end date must be after the start date.")
    for e in employees:
        # Close any open-ended assignment that would overlap
        for a in db.session.scalars(select(ScheduleAssignment).where(
                ScheduleAssignment.employee_id == e.id, ScheduleAssignment.start_date < start_date,
                or_(ScheduleAssignment.end_date.is_(None), ScheduleAssignment.end_date >= start_date))):
            a.end_date = start_date - timedelta(days=1)
        db.session.add(ScheduleAssignment(employee_id=e.id, schedule_id=schedule.id, start_date=start_date,
                                          end_date=end_date, created_by_id=actor.id))
    db.session.flush()
    _recalculate_range(org, start_date, min(end_date or local_now(org).date(), local_now(org).date()),
                       [e.id for e in employees])
    audit.record("attendance.schedule_assigned", target=schedule, target_label=schedule.name,
                 details={"employees": len(employees), "start": start_date.isoformat(),
                          "end": end_date.isoformat() if end_date else None})
    db.session.commit()


# ---------------------------------------------------------------- device punches
DIRECTION_RANK = {"in": 0, "unknown": 1, "break_out": 1, "break_in": 1, "out": 2}


def ingest_punches(org, items, *, device=None, source="device", batch=None, extra_ids=None):
    """items: iterable of (biometric_id, aware_datetime, direction, raw). Deduplicates,
    maps biometric ids to employees, then builds/updates attendance records."""
    org_id = org.id
    emp_map = {e.biometric_id: e for e in db.session.scalars(
        select(Employee).where(Employee.biometric_id.is_not(None)))}
    emp_map.update(extra_ids or {})
    seen = set()
    new_punches = []
    stats = {"received": 0, "duplicates": 0, "unmatched": 0, "stored": 0}
    for bio, ts, direction, raw in items:
        stats["received"] += 1
        key = (bio, ts)
        if key in seen or db.session.scalar(select(AttendancePunch.id).where(
                AttendancePunch.biometric_id == bio, AttendancePunch.punched_at == ts)):
            stats["duplicates"] += 1
            continue
        seen.add(key)
        emp = emp_map.get(bio)
        p = AttendancePunch(organization_id=org_id, device_id=device.id if device else None, biometric_id=bio,
                            punched_at=ts, direction=direction, employee_id=emp.id if emp else None,
                            source=source, batch=batch, raw=(raw or "")[:255])
        db.session.add(p)
        new_punches.append(p)
        stats["stored"] += 1
        if emp is None:
            stats["unmatched"] += 1
    db.session.flush()
    stats["records"] = process_punches(org, [p for p in new_punches if p.employee_id])
    return stats


def process_punches(org, punches):
    """Fold punches into attendance records: earliest IN → clock-in, latest OUT → clock-out.
    Punches without direction: first of the day is IN, last is OUT. Existing manual
    corrections are respected (device data only widens the day)."""
    tz = org_tz(org)
    groups = defaultdict(list)
    for p in punches:
        local = aware(p.punched_at).astimezone(tz)
        groups[(p.employee_id, local.date())].append(p)
    touched = 0
    for (emp_id, d), ps in groups.items():
        ps.sort(key=lambda p: p.punched_at)
        ins = [p for p in ps if p.direction == "in"] or [ps[0]]
        outs = [p for p in ps if p.direction == "out"] or ([ps[-1]] if len(ps) > 1 else [])
        rec = db.session.scalar(select(AttendanceRecord).where(AttendanceRecord.employee_id == emp_id,
                                                               AttendanceRecord.work_date == d))
        if rec is None:
            rec = AttendanceRecord(employee_id=emp_id, work_date=d,
                                   source="api" if all(p.source == "api" and p.device_id is None for p in ps)
                                   else "device")
            db.session.add(rec)
        first_in, last_out = aware(ins[0].punched_at), aware(outs[-1].punched_at) if outs else None
        if rec.source in ("manual", "correction"):
            pass  # human-verified times win; punches remain stored for audit
        else:
            if rec.clock_in_at is None or first_in < aware(rec.clock_in_at):
                rec.clock_in_at = first_in
            if last_out and last_out > aware(rec.clock_in_at) and (rec.clock_out_at is None or last_out > aware(rec.clock_out_at)):
                rec.clock_out_at = last_out
            rec.source = rec.source if rec.source in ("device", "import", "api") else "device"
        now = utcnow()
        for p in ps:
            p.processed_at = now
        db.session.flush()
        recalculate(rec, org)
        touched += 1
    return touched


def reprocess_unmatched(org):
    """After biometric ids are added to employees, attach earlier unmatched punches."""
    emp_map = {e.biometric_id: e.id for e in db.session.scalars(
        select(Employee).where(Employee.biometric_id.is_not(None)))}
    pending = db.session.scalars(select(AttendancePunch).where(AttendancePunch.employee_id.is_(None))).all()
    fixed = []
    for p in pending:
        if p.biometric_id in emp_map:
            p.employee_id = emp_map[p.biometric_id]
            fixed.append(p)
    n = process_punches(org, fixed) if fixed else 0
    db.session.commit()
    return len(fixed), n


# ---------------------------------------------------------------- offline clocking (Stage 19)
OFFLINE_MAX_AGE_HOURS = 72
OFFLINE_MAX_BATCH = 20


def sync_offline(actor, employee, org, punches):
    """Apply punches recorded offline on a phone. Idempotent per punch ``id``. Returns per-punch results.

    Each punch: {"id": uuid, "action": in|out|break_start|break_end, "at": ISO-8601 time on the device}.
    Punches older than 72 hours, in the future (beyond 2 minutes of clock skew) or out of sequence are
    rejected with a reason; the employee can then ask for a correction."""
    import re
    from datetime import datetime as _dt

    from app.models import OfflinePunch
    results = []
    now = utcnow()
    clean = []
    for p in (punches or [])[:OFFLINE_MAX_BATCH]:
        pid = str(p.get("id") or "")
        if not re.fullmatch(r"[0-9a-fA-F-]{8,36}", pid):
            continue
        try:
            at = _dt.fromisoformat(str(p.get("at") or "").replace("Z", "+00:00"))
        except ValueError:
            results.append({"id": pid, "status": "rejected", "message": "Unreadable time."})
            continue
        clean.append((_aware(at).astimezone(timezone.utc), pid, p.get("action")))
    for at, pid, action in sorted(clean):
        existing = db.session.scalar(select(OfflinePunch).where(OfflinePunch.uuid == pid)
                                     .execution_options(skip_tenant_filter=True))
        if existing is not None:
            if existing.employee_id != employee.id:
                results.append({"id": pid, "status": "rejected", "message": "Not your punch."})
            else:
                results.append({"id": pid, "status": existing.status, "message": existing.message})
            continue
        status, message, rec_id = "applied", None, None
        if action not in ("in", "out", "break_start", "break_end"):
            status, message = "rejected", "Unknown action."
        elif at > now + timedelta(minutes=2):
            status, message = "rejected", "The phone's clock is ahead of the real time."
        elif at < now - timedelta(hours=OFFLINE_MAX_AGE_HOURS):
            status, message = "rejected", "Too old to sync (more than 72 hours). Ask for a correction instead."
        else:
            try:
                rec = clock(actor, employee, action, org, at=at, source="offline")
                rec_id = rec.id
            except AttendanceError as e:
                db.session.rollback()
                status, message = "rejected", str(e)
        db.session.add(OfflinePunch(organization_id=employee.organization_id, uuid=pid, employee_id=employee.id,
                                    action=action if action in ("in", "out", "break_start", "break_end") else "in",
                                    punched_at=at, status=status, message=message, record_id=rec_id))
        db.session.commit()
        results.append({"id": pid, "status": status, "message": message})
    return results
