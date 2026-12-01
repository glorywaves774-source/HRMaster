"""Attendance & time management routes (Stage 6). Rules live in app.services.attendance."""
import csv
import hashlib
import io
import secrets
from datetime import date, timedelta

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.blueprints.utils import page_arg
from app.extensions import db
from app.forms import (AssignScheduleForm, AttendanceTimesForm, CorrectionForm, DeviceForm, EmptyForm, HolidayForm,
                       LoadHolidaysForm, PunchImportForm, ReviewForm, ScheduleForm, _opt)
from app.integrations.biometric import AdapterError, CSVAdapter
from app.models import (AttendanceCorrection, AttendancePunch, AttendanceRecord, BiometricDevice, Department, Employee,
                        Holiday, ScheduleAssignment, WorkSchedule)
from app.models.attendance import DEVICE_VENDORS
from app.security.decorators import org_required, permission_required
from app.services import attendance as svc
from app.services import audit
from app.services import employees as emp_svc
from app.tenancy import current_tenant_id, get_scoped_or_404

bp = Blueprint("attendance", __name__, url_prefix="/app/attendance")

STATE_LABELS = {
    "present": ("Present", "success"), "late": ("Late", "warning"), "in": ("Clocked in", "info"),
    "absent": ("Absent", "danger"), "not_yet": ("Not yet in", "neutral"), "rest_day": ("Rest day", "neutral"),
    "holiday": ("Holiday", "info"), "no_schedule": ("No schedule", "neutral"), "suspended": ("Suspended", "neutral"),
    "rest_day_work": ("Worked rest day", "info"), "holiday_work": ("Worked holiday", "info"),
    "upcoming": ("—", "neutral"), "on_leave": ("On leave", "info"),
}


def _org():
    return current_user.organization


def _parse_date(value, default):
    try:
        return date.fromisoformat(value) if value else default
    except ValueError:
        return default


def _can_team():
    return current_user.has_any_permission("attendance.team", "attendance.manage")


def _require_team():
    if not _can_team():
        abort(403)


def _visible_employee(emp_id):
    emp = emp_svc.get_visible_or_404(current_user, emp_id)
    return emp


@bp.app_context_processor
def _ctx():
    return {"att_state": STATE_LABELS, "fmt_minutes": svc.fmt_minutes}


@bp.app_template_filter("localtime")
def localtime_filter(value, fmt="%H:%M"):
    if not value:
        return "—"
    org = current_user.organization if current_user.is_authenticated else None
    v = svc.aware(value)
    return v.astimezone(svc.org_tz(org)).strftime(fmt) if org else v.strftime(fmt)


# ---------------------------------------------------------------- my attendance (self-service)
@bp.get("/me")
@permission_required("attendance.self")
def me():
    emp = emp_svc.current_employee_for(current_user)
    org = _org()
    ctx = {"employee": emp, "now": svc.local_now(org)}
    if emp:
        today = ctx["now"].date()
        ctx["open"] = svc.open_record(emp)
        ctx["today"] = db.session.scalar(select(AttendanceRecord).where(AttendanceRecord.employee_id == emp.id,
                                                                        AttendanceRecord.work_date == today))
        cal = svc.Calendar(today, today, [emp.id])
        ctx["schedule"], ctx["holiday"] = cal.schedule_for(emp.id, today), cal.holiday(today)
        month_start = today.replace(day=1)
        ctx["history"] = db.session.scalars(select(AttendanceRecord).where(
            AttendanceRecord.employee_id == emp.id, AttendanceRecord.work_date >= month_start - timedelta(days=31))
            .order_by(AttendanceRecord.work_date.desc()).limit(40)).all()
        ctx["month"] = _self_month(emp, org, month_start, today)
        ctx["corrections"] = db.session.scalars(select(AttendanceCorrection).where(
            AttendanceCorrection.employee_id == emp.id).order_by(AttendanceCorrection.created_at.desc()).limit(10)).all()
        ctx["correction_form"] = CorrectionForm(work_date=today)
    return render_template("attendance/me.html", **ctx)


def _self_month(emp, org, d_from, d_to):
    """Month-to-date summary for one employee (independent of directory scope)."""
    cal = svc.Calendar(d_from, d_to, [emp.id])
    recs = {r.work_date: r for r in db.session.scalars(select(AttendanceRecord).where(
        AttendanceRecord.employee_id == emp.id, AttendanceRecord.work_date >= d_from, AttendanceRecord.work_date <= d_to))}
    now_local = svc.local_now(org)
    s = {"present": 0, "late": 0, "absent": 0, "worked": 0, "overtime": 0, "leave": 0}
    d = d_from
    while d <= d_to:
        r = recs.get(d)
        st = svc.day_state(org, emp, d, r, cal.schedule_for(emp.id, d), cal.holiday(d), now_local, cal.leave(emp.id, d))
        if r and r.clock_in_at:
            s["present"] += 1
            s["late"] += 1 if r.late_minutes else 0
            s["worked"] += r.worked_minutes
            s["overtime"] += r.overtime_minutes
        elif st == "absent":
            s["absent"] += 1
        elif st == "on_leave":
            s["leave"] += 1
        d += timedelta(days=1)
    return s


@bp.post("/me/clock")
@permission_required("attendance.self")
def clock():
    emp = emp_svc.current_employee_for(current_user)
    if emp is None:
        abort(403)
    action = request.form.get("action", "")
    if not EmptyForm().validate_on_submit() or action not in ("in", "out", "break_start", "break_end"):
        abort(400)
    try:
        rec = svc.clock(current_user, emp, action, _org())
    except svc.AttendanceError as e:
        db.session.rollback()
        flash(str(e), "warning")
    else:
        msgs = {"in": "Clocked in at {t}.", "out": "Clocked out at {t}. Have a good evening!",
                "break_start": "Break started at {t}.", "break_end": "Welcome back — break ended at {t}."}
        t = svc.local_now(_org()).strftime("%H:%M")
        flash(msgs[action].format(t=t) + (f" You were {svc.fmt_minutes(rec.late_minutes)} late." if action == "in" and rec.late_minutes else ""),
              "success")
    if request.form.get("back") == "home":  # clock card on the self-service home
        return redirect(url_for("ess.home"))
    return redirect(url_for("attendance.me"))


@bp.post("/me/clock/sync")
@permission_required("attendance.self")
def clock_sync():
    """Stage 19: punches made offline on the installed app, sent as JSON once the phone is back online."""
    from app.blueprints.pwa import user_ref
    emp = emp_svc.current_employee_for(current_user)
    data = request.get_json(silent=True) or {}
    if emp is None:
        return {"error": "No employee record linked to your account."}, 403
    if data.get("user") != user_ref(current_user):
        return {"error": "These punches belong to another account on this device."}, 409
    results = svc.sync_offline(current_user, emp, _org(), data.get("punches") or [])
    return {"results": results}


@bp.post("/me/corrections")
@permission_required("attendance.self")
def request_correction():
    emp = emp_svc.current_employee_for(current_user)
    if emp is None:
        abort(403)
    form = CorrectionForm()
    if form.validate_on_submit():
        try:
            svc.request_correction(current_user, emp, form.work_date.data, form.clock_in.data, form.clock_out.data,
                                   form.reason.data, _org())
            flash("Correction request sent for approval.", "success")
        except svc.AttendanceError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        flash(_first_error(form), "danger")
    return redirect(url_for("attendance.me"))


@bp.post("/me/corrections/<int:cid>/cancel")
@permission_required("attendance.self")
def cancel_correction(cid):
    c = get_scoped_or_404(AttendanceCorrection, cid)
    emp = emp_svc.current_employee_for(current_user)
    if emp is None or c.employee_id != emp.id or not EmptyForm().validate_on_submit():
        abort(404)
    if c.status == "pending":
        c.status = "cancelled"
        audit.record("attendance.correction_cancelled", target=emp, target_label=emp.full_name,
                     details={"correction_id": c.id})
        db.session.commit()
        flash("Correction request cancelled.", "success")
    return redirect(url_for("attendance.me"))


def _first_error(form):
    for name, errs in form.errors.items():
        if errs:
            label = getattr(form, name).label.text if hasattr(form, name) else name
            return f"{label}: {errs[0]}"
    return "Please check the form and try again."


# ---------------------------------------------------------------- daily register
@bp.get("/")
@org_required
def register():
    _require_team()
    org = _org()
    today = svc.local_now(org).date()
    d = _parse_date(request.args.get("date"), today)
    dept = request.args.get("department", "")
    state = request.args.get("state", "")
    rows, holiday = svc.daily_register(current_user, org, d, int(dept) if dept.isdigit() else None)
    counts = {}
    for r in rows:
        counts[r.state] = counts.get(r.state, 0) + 1
    if state:
        rows = [r for r in rows if r.state == state or (state == "present" and r.state in ("present", "late", "in"))]
    departments = db.session.scalars(select(Department).where(Department.status == "active")
                                     .order_by(Department.name)).all() if current_user.has_permission("employees.view_all") else []
    pending = db.session.scalar(select(func.count(AttendanceCorrection.id)).where(AttendanceCorrection.status == "pending"))
    return render_template("attendance/register.html", rows=rows, d=d, today=today, holiday=holiday, counts=counts,
                           dept=dept, state=state, departments=departments, pending=pending,
                           can_edit=current_user.has_permission("attendance.manage"),
                           prev=d - timedelta(days=1), next=d + timedelta(days=1))


@bp.route("/employees/<int:employee_id>/edit", methods=["GET", "POST"])
@permission_required("attendance.manage")
def edit_record(employee_id):
    emp = _visible_employee(employee_id)
    org = _org()
    d = _parse_date(request.values.get("date") or request.form.get("work_date"), svc.local_now(org).date())
    rec = db.session.scalar(select(AttendanceRecord).where(AttendanceRecord.employee_id == emp.id,
                                                           AttendanceRecord.work_date == d))
    form = AttendanceTimesForm()
    if request.method == "GET":
        form.work_date.data = d
        if rec:
            tz = svc.org_tz(org)
            form.clock_in.data = svc.aware(rec.clock_in_at).astimezone(tz).time() if rec.clock_in_at else None
            form.clock_out.data = svc.aware(rec.clock_out_at).astimezone(tz).time() if rec.clock_out_at else None
            form.notes.data = rec.notes
    if form.validate_on_submit():
        try:
            svc.set_times(current_user, emp, form.work_date.data, form.clock_in.data, form.clock_out.data, org,
                          source="manual", notes=form.notes.data)
            db.session.commit()
            flash(f"Attendance saved for {emp.full_name}.", "success")
            return redirect(url_for("attendance.register", date=form.work_date.data.isoformat()))
        except svc.AttendanceError as e:
            db.session.rollback()
            flash(str(e), "danger")
    return render_template("attendance/edit.html", form=form, employee=emp, record=rec, d=d)


@bp.post("/employees/<int:employee_id>/delete")
@permission_required("attendance.manage")
def delete_record(employee_id):
    emp = _visible_employee(employee_id)
    d = _parse_date(request.form.get("date"), None)
    rec = db.session.scalar(select(AttendanceRecord).where(AttendanceRecord.employee_id == emp.id,
                                                           AttendanceRecord.work_date == d)) if d else None
    if rec is None or not EmptyForm().validate_on_submit():
        abort(404)
    audit.record("attendance.deleted", target=emp, target_label=emp.full_name,
                 details={"work_date": d.isoformat(), "in": rec.clock_in_at.isoformat() if rec.clock_in_at else None,
                          "out": rec.clock_out_at.isoformat() if rec.clock_out_at else None})
    db.session.delete(rec)
    db.session.commit()
    flash("Attendance record removed.", "success")
    return redirect(url_for("attendance.register", date=d.isoformat()))


@bp.get("/employees/<int:employee_id>")
@org_required
def employee_history(employee_id):
    _require_team()
    emp = _visible_employee(employee_id)
    org = _org()
    today = svc.local_now(org).date()
    month = request.args.get("month") or today.strftime("%Y-%m")
    try:
        d_from = date.fromisoformat(month + "-01")
    except ValueError:
        d_from = today.replace(day=1)
    d_to = (d_from.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    cal = svc.Calendar(d_from, d_to, [emp.id])
    recs = {r.work_date: r for r in db.session.scalars(select(AttendanceRecord).where(
        AttendanceRecord.employee_id == emp.id, AttendanceRecord.work_date.between(d_from, d_to)))}
    now_local = svc.local_now(org)
    days = []
    d = d_from
    while d <= d_to:
        sched, hol = cal.schedule_for(emp.id, d), cal.holiday(d)
        days.append((d, recs.get(d), svc.day_state(org, emp, d, recs.get(d), sched, hol, now_local, cal.leave(emp.id, d)), hol))
        d += timedelta(days=1)
    prev_m = (d_from - timedelta(days=1)).strftime("%Y-%m")
    next_m = (d_to + timedelta(days=1)).strftime("%Y-%m")
    return render_template("attendance/employee.html", employee=emp, days=days, d_from=d_from, prev_m=prev_m,
                           next_m=next_m, today=today, can_edit=current_user.has_permission("attendance.manage"))


# ---------------------------------------------------------------- corrections (review)
@bp.get("/corrections")
@org_required
def corrections():
    _require_team()
    status = request.args.get("status") or "pending"
    stmt = select(AttendanceCorrection).join(Employee, AttendanceCorrection.employee_id == Employee.id)
    if not current_user.has_permission("attendance.manage"):
        visible = emp_svc.scoped_employees(current_user).with_only_columns(Employee.id)
        stmt = stmt.where(AttendanceCorrection.employee_id.in_(visible))
    if status in ("pending", "approved", "rejected", "cancelled"):
        stmt = stmt.where(AttendanceCorrection.status == status)
    page = db.paginate(stmt.order_by(AttendanceCorrection.created_at.desc()), page=page_arg(), per_page=25,
                       error_out=False)
    return render_template("attendance/corrections.html", page=page, status=status, review_form=ReviewForm(),
                           can_review=lambda c: svc.can_review(current_user, c))


@bp.post("/corrections/<int:cid>/<any(approve, reject):decision>")
@org_required
def review(cid, decision):
    _require_team()
    c = get_scoped_or_404(AttendanceCorrection, cid)
    if not emp_svc.can_view(current_user, c.employee) and not current_user.has_permission("attendance.manage"):
        abort(404)
    form = ReviewForm()
    if not form.validate_on_submit():
        abort(400)
    try:
        svc.review_correction(current_user, c, decision == "approve", form.note.data, _org())
        flash(f"Correction {'approved and applied' if decision == 'approve' else 'rejected'}.", "success")
    except svc.AttendanceError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(url_for("attendance.corrections"))


# ---------------------------------------------------------------- reports
@bp.get("/reports")
@org_required
def reports():
    _require_team()
    org = _org()
    today = svc.local_now(org).date()
    d_from = _parse_date(request.args.get("from"), today.replace(day=1))
    d_to = _parse_date(request.args.get("to"), today)
    if d_to < d_from:
        d_from, d_to = d_to, d_from
    if (d_to - d_from).days > 366:
        d_to = d_from + timedelta(days=366)
        flash("Reports are limited to one year; the period was shortened.", "info")
    dept = request.args.get("department", "")
    rows = svc.period_summary(current_user, org, d_from, d_to, int(dept) if dept.isdigit() else None)
    totals = {k: sum(r[k] for r in rows) for k in ("scheduled", "present", "late", "late_minutes", "absent", "early",
                                                   "worked_minutes", "overtime_minutes", "incomplete", "leave")}
    totals["rate"] = round(100 * totals["present"] / totals["scheduled"]) if totals["scheduled"] else None
    if request.args.get("format") == "csv":
        return _report_csv(rows, d_from, d_to)
    departments = db.session.scalars(select(Department).where(Department.status == "active")
                                     .order_by(Department.name)).all() if current_user.has_permission("employees.view_all") else []
    return render_template("attendance/reports.html", rows=rows, totals=totals, d_from=d_from, d_to=d_to, dept=dept,
                           departments=departments)


def _report_csv(rows, d_from, d_to):
    from app.services.employees import _csv_safe
    buf = io.StringIO()
    buf.write("﻿")
    w = csv.writer(buf)
    w.writerow(["Employee number", "Name", "Department", "Scheduled days", "Days present", "Attendance rate %",
                "Days late", "Late minutes", "Days absent", "Early departures", "Early minutes", "Hours worked",
                "Overtime hours", "Rest/holiday days worked", "Missing clock-outs", "Leave days", "Unpaid leave days"])
    for r in rows:
        e = r["employee"]
        w.writerow([_csv_safe(v) for v in (e.employee_number, e.full_name, e.department.name if e.department else "",
                                           r["scheduled"], r["present"], r["rate"] if r["rate"] is not None else "",
                                           r["late"], r["late_minutes"], r["absent"], r["early"], r["early_minutes"],
                                           round(r["worked_minutes"] / 60, 2), round(r["overtime_minutes"] / 60, 2),
                                           r["rest_day_work"], r["incomplete"], r["leave"], r["unpaid_leave"])])
    audit.record("attendance.exported", details={"from": d_from.isoformat(), "to": d_to.isoformat(), "rows": len(rows)})
    db.session.commit()
    return Response(buf.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="attendance-{d_from}-to-{d_to}.csv"'})


# ---------------------------------------------------------------- schedules & shift assignment
@bp.get("/schedules")
@permission_required("attendance.manage")
def schedules():
    rows = db.session.scalars(select(WorkSchedule).order_by(WorkSchedule.status, WorkSchedule.name)).all()
    today = svc.local_now(_org()).date()
    counts = dict(db.session.execute(select(ScheduleAssignment.schedule_id, func.count(func.distinct(ScheduleAssignment.employee_id)))
                                     .where(ScheduleAssignment.start_date <= today,
                                            (ScheduleAssignment.end_date.is_(None)) | (ScheduleAssignment.end_date >= today))
                                     .group_by(ScheduleAssignment.schedule_id)).all())
    return render_template("attendance/schedules.html", schedules=rows, counts=counts, assign_form=_assign_form(),
                           today=today)


def _assign_form(formdata=None):
    f = AssignScheduleForm(formdata=formdata) if formdata is not None else AssignScheduleForm(
        start_date=svc.local_now(_org()).date())
    f.schedule_id.choices = _opt((s.id, f"{s.name} ({s.hours_label}, {s.days_label})") for s in db.session.scalars(
        select(WorkSchedule).where(WorkSchedule.status == "active").order_by(WorkSchedule.name)))
    f.department_id.choices = _opt(((d.id, d.name) for d in emp_svc.active_departments()), "—")
    f.employee_id.choices = _opt(((e.id, f"{e.full_name} ({e.employee_number})") for e in emp_svc.supervisor_candidates()), "—")
    return f


def _schedule_form(sched=None):
    f = ScheduleForm(obj=sched)
    if request.method == "GET" and sched is not None:
        f.working_days.data = [str(d) for d in sorted(sched.days)]
    return f


def _save_schedule(form, sched=None):
    creating = sched is None
    sched = sched or WorkSchedule(organization_id=current_tenant_id())
    for f in ("name", "start_time", "end_time", "break_minutes", "late_grace_minutes", "early_grace_minutes",
              "overtime_threshold_minutes"):
        setattr(sched, f, getattr(form, f).data)
    sched.name = sched.name.strip()
    sched.working_days = ",".join(sorted(form.working_days.data))
    if sched.break_minutes >= sched.span_minutes:
        form.break_minutes.errors = list(form.break_minutes.errors) + ["The break must be shorter than the shift."]
        return None
    if form.is_default.data:
        for other in db.session.scalars(select(WorkSchedule).where(WorkSchedule.is_default.is_(True))):
            other.is_default = False
    sched.is_default = bool(form.is_default.data)
    db.session.add(sched)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        form.name.errors = list(form.name.errors) + ["A schedule with this name already exists."]
        return None
    audit.record("attendance.schedule_created" if creating else "attendance.schedule_updated", target=sched)
    if not creating:  # keep stored results consistent with the new rules (last 62 days)
        today = svc.local_now(_org()).date()
        svc.recalculate_range(_org(), today - timedelta(days=62), today)
    db.session.commit()
    return sched


@bp.route("/schedules/new", methods=["GET", "POST"])
@permission_required("attendance.manage")
def new_schedule():
    form = _schedule_form()
    if form.validate_on_submit() and _save_schedule(form):
        flash("Schedule created.", "success")
        return redirect(url_for("attendance.schedules"))
    return render_template("attendance/schedule_form.html", form=form, schedule=None)


@bp.route("/schedules/<int:sid>/edit", methods=["GET", "POST"])
@permission_required("attendance.manage")
def edit_schedule(sid):
    sched = get_scoped_or_404(WorkSchedule, sid)
    form = _schedule_form(sched)
    if form.validate_on_submit() and _save_schedule(form, sched):
        flash("Schedule updated. Recent attendance was recalculated.", "success")
        return redirect(url_for("attendance.schedules"))
    return render_template("attendance/schedule_form.html", form=form, schedule=sched)


@bp.post("/schedules/<int:sid>/<any(archive, restore):action>")
@permission_required("attendance.manage")
def archive_schedule(sid, action):
    sched = get_scoped_or_404(WorkSchedule, sid)
    if not EmptyForm().validate_on_submit():
        abort(400)
    sched.status = "archived" if action == "archive" else "active"
    if action == "archive":
        sched.is_default = False
    audit.record(f"attendance.schedule_{action}d", target=sched)
    db.session.commit()
    flash(f"{sched.name} {'archived' if action == 'archive' else 'restored'}.", "success")
    return redirect(url_for("attendance.schedules"))


@bp.post("/schedules/assign")
@permission_required("attendance.manage")
def assign_schedule():
    form = _assign_form(request.form)
    if not form.validate_on_submit():
        flash(_first_error(form), "danger")
        return redirect(url_for("attendance.schedules"))
    sched = get_scoped_or_404(WorkSchedule, form.schedule_id.data)
    if form.employee_id.data:
        emps = [get_scoped_or_404(Employee, form.employee_id.data)]
    elif form.department_id.data:
        from app.services.structure import descendant_ids
        emps = db.session.scalars(select(Employee).where(
            Employee.department_id.in_(descendant_ids([int(form.department_id.data)])),
            Employee.employment_status.in_(svc.CURRENT))).all()
    else:
        flash("Choose a department or an employee.", "danger")
        return redirect(url_for("attendance.schedules"))
    if not emps:
        flash("No current employees matched.", "warning")
        return redirect(url_for("attendance.schedules"))
    try:
        svc.assign_schedule(current_user, _org(), sched, emps, form.start_date.data, form.end_date.data)
        flash(f"{sched.name} assigned to {len(emps)} employee(s) from {form.start_date.data:%d %b %Y}.", "success")
    except svc.AttendanceError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(url_for("attendance.schedules"))


# ---------------------------------------------------------------- holidays
@bp.get("/holidays")
@permission_required("attendance.manage")
def holidays():
    today = svc.local_now(_org()).date()
    try:
        year = int(request.args.get("year", today.year))
    except ValueError:
        year = today.year
    rows = db.session.scalars(select(Holiday).where(Holiday.date.between(date(year, 1, 1), date(year, 12, 31)))
                              .order_by(Holiday.date)).all()
    from app.holidays import provider_for
    provider = provider_for(_org().country_code)
    return render_template("attendance/holidays.html", holidays=rows, year=year, today=today,
                           form=HolidayForm(), load_form=LoadHolidaysForm(year=year), provider=provider)


@bp.post("/holidays")
@permission_required("attendance.manage")
def add_holiday():
    form = HolidayForm()
    if form.validate_on_submit():
        db.session.add(Holiday(date=form.date.data, name=form.name.data.strip(), kind=form.kind.data))
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            flash("That holiday already exists on this date.", "warning")
            return redirect(url_for("attendance.holidays", year=form.date.data.year))
        audit.record("holiday.added", details={"date": form.date.data.isoformat(), "name": form.name.data})
        svc.recalculate_range(_org(), form.date.data, form.date.data)
        db.session.commit()
        flash(f"{form.name.data} added.", "success")
        return redirect(url_for("attendance.holidays", year=form.date.data.year))
    flash(_first_error(form), "danger")
    return redirect(url_for("attendance.holidays"))


@bp.post("/holidays/load")
@permission_required("attendance.manage")
def load_holidays():
    form = LoadHolidaysForm()
    if not form.validate_on_submit():
        flash(_first_error(form), "danger")
        return redirect(url_for("attendance.holidays"))
    try:
        n = svc.load_statutory_holidays(current_user, _org(), form.year.data)
        flash(f"{n} public holiday(s) added for {form.year.data}. Review the dates and add the Eid holidays when "
              "the Ministry of the Interior announces them." if n else "These holidays are already loaded.",
              "success" if n else "info")
    except svc.AttendanceError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(url_for("attendance.holidays", year=form.year.data))


@bp.post("/holidays/<int:hid>/delete")
@permission_required("attendance.manage")
def delete_holiday(hid):
    h = get_scoped_or_404(Holiday, hid)
    if not EmptyForm().validate_on_submit():
        abort(400)
    d, year = h.date, h.date.year
    audit.record("holiday.deleted", details={"date": d.isoformat(), "name": h.name})
    db.session.delete(h)
    db.session.flush()
    svc.recalculate_range(_org(), d, d)
    db.session.commit()
    flash(f"{h.name} removed.", "success")
    return redirect(url_for("attendance.holidays", year=year))


# ---------------------------------------------------------------- devices & imports
@bp.get("/devices")
@permission_required("attendance.manage")
def devices():
    rows = db.session.scalars(select(BiometricDevice).order_by(BiometricDevice.name)).all()
    unmatched = db.session.execute(select(AttendancePunch.biometric_id, func.count(AttendancePunch.id),
                                          func.max(AttendancePunch.punched_at))
                                   .where(AttendancePunch.employee_id.is_(None))
                                   .group_by(AttendancePunch.biometric_id).order_by(func.count(AttendancePunch.id).desc())
                                   .limit(50)).all()
    recent = db.session.scalars(select(AttendancePunch).order_by(AttendancePunch.created_at.desc()).limit(15)).all()
    import_form = PunchImportForm()
    import_form.device_id.choices = _opt(((d.id, d.name) for d in rows), "No specific device")
    return render_template("attendance/devices.html", devices=rows, unmatched=unmatched, recent=recent,
                           import_form=import_form, vendors=dict(DEVICE_VENDORS),
                           base_url=request.host_url.rstrip("/"))


@bp.route("/devices/new", methods=["GET", "POST"])
@permission_required("attendance.manage")
def new_device():
    form = DeviceForm()
    if form.validate_on_submit():
        token = secrets.token_urlsafe(32) if form.vendor.data == "api" else None
        dev = BiometricDevice(organization_id=current_tenant_id(), name=form.name.data.strip(),
                              vendor=form.vendor.data, serial_number=(form.serial_number.data or "").strip() or None,
                              location=form.location.data or None, allowed_ips=form.allowed_ips.data or None,
                              token_hash=hashlib.sha256(token.encode()).hexdigest() if token else None)
        db.session.add(dev)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            form.serial_number.errors = list(form.serial_number.errors) + ["This serial number is already registered."]
            return render_template("attendance/device_form.html", form=form)
        audit.record("device.registered", target=dev, details={"vendor": dev.vendor})
        db.session.commit()
        return render_template("attendance/device_created.html", device=dev, token=token,
                               base_url=request.host_url.rstrip("/"))
    return render_template("attendance/device_form.html", form=form)


@bp.post("/devices/<int:did>/<any(disable, enable, rotate):action>")
@permission_required("attendance.manage")
def device_action(did, action):
    dev = get_scoped_or_404(BiometricDevice, did)
    if not EmptyForm().validate_on_submit():
        abort(400)
    if action == "rotate":
        if dev.vendor != "api":
            abort(400)
        token = secrets.token_urlsafe(32)
        dev.token_hash = hashlib.sha256(token.encode()).hexdigest()
        audit.record("device.token_rotated", target=dev)
        db.session.commit()
        return render_template("attendance/device_created.html", device=dev, token=token,
                               base_url=request.host_url.rstrip("/"), rotated=True)
    dev.status = "disabled" if action == "disable" else "active"
    audit.record(f"device.{action}d", target=dev)
    db.session.commit()
    flash(f"{dev.name} {dev.status}.", "success")
    return redirect(url_for("attendance.devices"))


@bp.post("/devices/import")
@permission_required("attendance.manage")
def import_punches():
    form = PunchImportForm()
    form.device_id.choices = _opt((d.id, d.name) for d in db.session.scalars(select(BiometricDevice)))
    if not form.validate_on_submit():
        flash(_first_error(form), "danger")
        return redirect(url_for("attendance.devices"))
    data = form.file.data.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        flash("The file is larger than 10 MB. Split it into smaller periods.", "danger")
        return redirect(url_for("attendance.devices"))
    org = _org()
    # Files keyed by employee number resolve through "EMPNO:<number>" ids (no employee data is changed)
    employees = db.session.scalars(select(Employee)).all()
    number_map = {e.employee_number.upper(): f"EMPNO:{e.employee_number.upper()}" for e in employees}
    extra_ids = {f"EMPNO:{e.employee_number.upper()}": e for e in employees}
    try:
        punches, errors = CSVAdapter.parse(data, svc.org_tz(org), number_map)
    except AdapterError as e:
        flash(str(e), "danger")
        return redirect(url_for("attendance.devices"))
    device = get_scoped_or_404(BiometricDevice, form.device_id.data) if form.device_id.data else None
    stats = svc.ingest_punches(org, punches, device=device, source="import", extra_ids=extra_ids,
                               batch=f"import:{svc.local_now(org):%Y%m%d%H%M%S}")
    audit.record("attendance.imported", details={**stats, "errors": len(errors), "file": form.file.data.filename[:100]})
    db.session.commit()
    msg = (f"Imported {stats['stored']} punch(es) into {stats['records']} attendance record(s). "
           f"{stats['duplicates']} duplicate(s) skipped, {stats['unmatched']} unmatched.")
    if errors:
        msg += f" {len(errors)} row(s) had problems (first: {errors[0]})."
    flash(msg, "success" if not errors else "warning")
    return redirect(url_for("attendance.devices"))


@bp.post("/devices/reprocess")
@permission_required("attendance.manage")
def reprocess():
    if not EmptyForm().validate_on_submit():
        abort(400)
    matched, records = svc.reprocess_unmatched(_org())
    flash(f"{matched} previously unmatched punch(es) linked; {records} attendance record(s) updated.", "success")
    return redirect(url_for("attendance.devices"))
