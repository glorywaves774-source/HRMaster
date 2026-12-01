"""Leave management routes (Stage 7). Rules live in app.services.leave."""
import csv
import io
from datetime import date, timedelta

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from werkzeug.datastructures import CombinedMultiDict
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from app.blueprints.utils import page_arg
from app.extensions import db
from app.forms import (CarryOverForm, EmptyForm, HRLeaveRecordForm, LeaveAdjustmentForm, LeaveCancelForm,
                       LeaveDecisionForm, LeaveRequestForm, LeaveTypeForm, _opt, opts)
from app.models import Department, Employee, LeaveAdjustment, LeaveRequest, LeaveType
from app.security.decorators import org_required, permission_required
from app.services import audit
from app.services import employees as emp_svc
from app.services import leave as svc
from app.services.attendance import local_now
from app.storage import UploadError, read_file
from app.tenancy import current_tenant_id, get_scoped_or_404

bp = Blueprint("leave", __name__, url_prefix="/app/leave")

STATUS_TONES = {"pending": "warning", "approved": "success", "rejected": "danger", "cancelled": "neutral"}


@bp.app_context_processor
def _ctx():
    return {"leave_tones": STATUS_TONES, "d1": svc.d1}


def _org():
    return current_user.organization


def _today():
    return local_now(_org()).date()


def _first_error(form):
    for name, errs in form.errors.items():
        if errs:
            label = getattr(form, name).label.text if hasattr(form, name) else name
            return f"{label}: {errs[0]}"
    return "Please check the form and try again."


def _apply_error(form, e):
    f = getattr(form, e.field, None) if e.field else None
    if f is not None:
        f.errors = list(f.errors) + [str(e)]
    else:
        flash(str(e), "danger")


def _request_form(employee, form_cls=LeaveRequestForm, formdata=None):
    if formdata is not None:  # include uploaded files (request.form alone drops them)
        formdata = CombinedMultiDict((request.files, request.form))
    f = form_cls(formdata=formdata) if formdata is not None else form_cls()
    types = svc.types_for(employee) if employee else db.session.scalars(
        select(LeaveType).where(LeaveType.status == "active").order_by(LeaveType.sort_order)).all()
    f.leave_type_id.choices = _opt((t.id, t.name) for t in types)
    colleagues = emp_svc.supervisor_candidates(exclude_id=employee.id if employee else None)
    f.relief_employee_id.choices = _opt(((e.id, e.full_name) for e in colleagues), "Nobody")
    return f


# ---------------------------------------------------------------- self-service
@bp.route("/me", methods=["GET", "POST"])
@permission_required("leave.apply")
def me():
    emp = emp_svc.current_employee_for(current_user)
    year = _today().year
    if emp is None:
        return render_template("leave/me.html", employee=None)
    form = _request_form(emp, formdata=request.form if request.method == "POST" else None)
    if request.method == "GET":
        form.start_date.data = form.end_date.data = _today() + timedelta(days=1)
    if form.validate_on_submit():
        lt = get_scoped_or_404(LeaveType, form.leave_type_id.data)
        try:
            req = svc.submit(current_user, emp, lt, form.start_date.data, form.end_date.data, _org(),
                             reason=form.reason.data, relief_id=int(form.relief_employee_id.data) if form.relief_employee_id.data else None,
                             contact=form.contact_during_leave.data,
                             attachment_upload=form.attachment.data if form.attachment.data and form.attachment.data.filename else None)
            flash(f"{lt.name} request sent ({svc.d1(req.days)} {lt.unit_label}). You'll be notified of the decision.", "success")
            return redirect(url_for("leave.me"))
        except (svc.LeaveError, UploadError) as e:
            db.session.rollback()
            _apply_error(form, e if isinstance(e, svc.LeaveError) else svc.LeaveError(str(e), "attachment"))
    requests_ = db.session.scalars(select(LeaveRequest).where(LeaveRequest.employee_id == emp.id)
                                   .order_by(LeaveRequest.start_date.desc()).limit(30)).all()
    types = svc.types_for(emp)
    return render_template("leave/me.html", employee=emp, form=form, balances=svc.balances(emp, year), year=year,
                           requests=requests_, types=types, cancel_form=LeaveCancelForm())


@bp.post("/requests/<int:rid>/cancel")
@org_required
def cancel(rid):
    req = get_scoped_or_404(LeaveRequest, rid)
    if not svc.can_view(current_user, req):
        abort(404)
    form = LeaveCancelForm()
    if not form.validate_on_submit():
        abort(400)
    try:
        svc.cancel(current_user, req, form.reason.data, _org(), today=_today())
        flash("Leave request cancelled.", "success")
    except svc.LeaveError as e:
        db.session.rollback()
        flash(str(e), "danger")
    nxt = request.form.get("next", "")
    return redirect(nxt if nxt.startswith("/app/leave") else url_for("leave.request_detail", rid=req.id))


@bp.get("/requests/<int:rid>")
@org_required
def request_detail(rid):
    req = get_scoped_or_404(LeaveRequest, rid)
    if not svc.can_view(current_user, req):
        abort(404)
    year_bal = svc.balance(req.employee, req.leave_type, req.start_date.year) if req.leave_type.tracks_balance else None
    team_overlap = []
    if svc.can_decide(current_user, req) and req.employee.department_id:
        team_overlap = db.session.scalars(select(LeaveRequest).join(Employee, LeaveRequest.employee_id == Employee.id).where(
            Employee.department_id == req.employee.department_id, LeaveRequest.id != req.id,
            LeaveRequest.status.in_(("pending", "approved")), LeaveRequest.start_date <= req.end_date,
            LeaveRequest.end_date >= req.start_date)).all()
    return render_template("leave/request.html", req=req, can_decide=svc.can_decide(current_user, req),
                           decision_form=LeaveDecisionForm(), cancel_form=LeaveCancelForm(), year_bal=year_bal,
                           team_overlap=team_overlap, today=_today(),
                           can_cancel=req.status in ("pending", "approved") and (
                               current_user.has_permission("leave.manage") or (
                                   req.employee.user_id == current_user.id and (req.status == "pending" or req.start_date > _today()))))


@bp.get("/requests/<int:rid>/attachment")
@org_required
def attachment(rid):
    req = get_scoped_or_404(LeaveRequest, rid)
    if not svc.can_view(current_user, req) or not req.attachment:
        abort(404)
    f = req.attachment
    audit.record("leave.attachment_viewed", target=req.employee, target_label=req.employee.full_name,
                 details={"request_id": req.id})
    db.session.commit()
    resp = Response(read_file(f), mimetype=f.content_type)
    resp.headers["Content-Disposition"] = f'attachment; filename="{f.filename}"'
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.post("/requests/<int:rid>/<any(approve, reject):decision>")
@org_required
def decide(rid, decision):
    req = get_scoped_or_404(LeaveRequest, rid)
    if not svc.can_view(current_user, req):
        abort(404)
    form = LeaveDecisionForm()
    if not form.validate_on_submit():
        abort(400)
    try:
        svc.decide(current_user, req, decision == "approve", form.note.data, _org())
        if decision == "approve":
            flash("Approved." + (" Sent to HR for final approval." if req.status == "pending" else ""), "success")
        else:
            flash("Request declined.", "success")
    except svc.LeaveError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(request.form.get("next") if (request.form.get("next") or "").startswith("/app/leave")
                    else url_for("leave.request_detail", rid=req.id))


# ---------------------------------------------------------------- approvals & overview
@bp.get("/approvals")
@org_required
def approvals():
    if not current_user.has_any_permission("leave.approve", "leave.manage"):
        abort(403)
    pending = svc.pending_for(current_user)
    return render_template("leave/approvals.html", pending=pending, form=LeaveDecisionForm())


def _scoped_employee_ids():
    stmt = emp_svc.scoped_employees(current_user) if not current_user.has_permission("leave.manage") else select(Employee)
    return [e.id for e in db.session.scalars(stmt.where(Employee.employment_status.in_(("probation", "active", "suspended"))))]


@bp.get("/")
@org_required
def overview():
    if not current_user.has_any_permission("leave.approve", "leave.manage"):
        abort(403)
    today = _today()
    ids = _scoped_employee_ids()
    base = select(LeaveRequest).where(LeaveRequest.employee_id.in_(ids)) if ids else None
    on_leave = db.session.scalars(base.where(LeaveRequest.status == "approved", LeaveRequest.start_date <= today,
                                             LeaveRequest.end_date >= today).order_by(LeaveRequest.end_date)).all() if ids else []
    upcoming = db.session.scalars(base.where(LeaveRequest.status == "approved", LeaveRequest.start_date > today,
                                             LeaveRequest.start_date <= today + timedelta(days=30))
                                  .order_by(LeaveRequest.start_date)).all() if ids else []
    status = request.args.get("status", "")
    stmt = base.order_by(LeaveRequest.created_at.desc()) if ids else None
    if stmt is not None and status in STATUS_TONES:
        stmt = stmt.where(LeaveRequest.status == status)
    page = db.paginate(stmt, page=page_arg(), per_page=20, error_out=False) if stmt is not None else None
    return render_template("leave/overview.html", on_leave=on_leave, upcoming=upcoming, page=page, status=status,
                           pending=len(svc.pending_for(current_user)), today=today)


@bp.get("/calendar")
@org_required
def calendar():
    if not current_user.has_any_permission("leave.approve", "leave.manage"):
        abort(403)
    today = _today()
    try:
        first = date.fromisoformat((request.args.get("month") or today.strftime("%Y-%m")) + "-01")
    except ValueError:
        first = today.replace(day=1)
    last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    dept = request.args.get("department", "")
    stmt = emp_svc.scoped_employees(current_user) if not current_user.has_permission("leave.manage") else select(Employee)
    stmt = stmt.where(Employee.employment_status.in_(("probation", "active", "suspended")))
    if dept.isdigit():
        from app.services.structure import descendant_ids
        stmt = stmt.where(Employee.department_id.in_(descendant_ids([int(dept)])))
    emps = db.session.scalars(stmt.order_by(Employee.first_name, Employee.last_name)).all()
    lmap = svc.leave_map([e.id for e in emps], first, last, statuses=("approved", "pending"))
    with_leave = sorted({k[0] for k in lmap})
    show_all = request.args.get("all") == "1"
    rows = [e for e in emps if show_all or e.id in with_leave]
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    from app.services.attendance import Calendar
    hol = Calendar(first, last, []).holidays
    departments = db.session.scalars(select(Department).where(Department.status == "active").order_by(Department.name)).all() \
        if current_user.has_permission("employees.view_all") else []
    return render_template("leave/calendar.html", rows=rows, days=days, lmap=lmap, first=first, today=today,
                           prev_m=(first - timedelta(days=1)).strftime("%Y-%m"),
                           next_m=(last + timedelta(days=1)).strftime("%Y-%m"), holidays=hol, dept=dept,
                           departments=departments, show_all=show_all, types=db.session.scalars(
                               select(LeaveType).where(LeaveType.status == "active").order_by(LeaveType.sort_order)).all())


# ---------------------------------------------------------------- balances (HR)
@bp.get("/balances")
@permission_required("leave.manage")
def balances():
    year = request.args.get("year", type=int) or _today().year
    q = (request.args.get("q") or "").strip()[:80]
    types = [t for t in db.session.scalars(select(LeaveType).where(LeaveType.status == "active")
                                           .order_by(LeaveType.sort_order)) if t.tracks_balance]
    stmt = select(Employee).where(Employee.employment_status.in_(("probation", "active", "suspended")))
    if q:
        stmt = stmt.where(or_(Employee.first_name.ilike(f"%{q}%"), Employee.last_name.ilike(f"%{q}%"),
                              Employee.employee_number.ilike(f"%{q}%")))
    emps = db.session.scalars(stmt.order_by(Employee.first_name, Employee.last_name)).all()
    grid = {(e.id, t.id): svc.balance(e, t, year) for e in emps for t in types
            if t.gender == "any" or e.gender == t.gender}
    if request.args.get("format") == "csv":
        return _balances_csv(emps, types, grid, year)
    return render_template("leave/balances.html", emps=emps, types=types, grid=grid, year=year, q=q,
                           carry_form=CarryOverForm(year=year - 1))


def _balances_csv(emps, types, grid, year):
    from app.services.employees import _csv_safe
    buf = io.StringIO()
    buf.write("﻿")
    w = csv.writer(buf)
    header = ["Employee number", "Name", "Department"]
    for t in types:
        header += [f"{t.name} entitled", f"{t.name} adjustments", f"{t.name} taken", f"{t.name} pending", f"{t.name} available"]
    w.writerow(header)
    for e in emps:
        row = [e.employee_number, e.full_name, e.department.name if e.department else ""]
        for t in types:
            b = grid.get((e.id, t.id))
            row += [b.entitled, b.adjustments, b.taken, b.pending, b.available] if b else ["", "", "", "", ""]
        w.writerow([_csv_safe(v) for v in row])
    audit.record("leave.balances_exported", details={"year": year, "rows": len(emps)})
    db.session.commit()
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="leave-balances-{year}.csv"'})


@bp.route("/balances/<int:employee_id>", methods=["GET", "POST"])
@permission_required("leave.manage")
def employee_balance(employee_id):
    emp = get_scoped_or_404(Employee, employee_id)
    year = request.values.get("year", type=int) or _today().year
    form = LeaveAdjustmentForm(year=year)
    tracked = [t for t in svc.types_for(emp) if t.tracks_balance]
    form.leave_type_id.choices = _opt((t.id, t.name) for t in tracked)
    if form.validate_on_submit():
        lt = get_scoped_or_404(LeaveType, form.leave_type_id.data)
        try:
            svc.adjust(current_user, emp, lt, form.year.data, form.days.data, form.reason.data, kind=form.kind.data)
            flash(f"{lt.name} balance adjusted by {svc.d1(form.days.data)} day(s).", "success")
            return redirect(url_for("leave.employee_balance", employee_id=emp.id, year=form.year.data))
        except svc.LeaveError as e:
            db.session.rollback()
            _apply_error(form, e)
    adjustments = db.session.scalars(select(LeaveAdjustment).where(LeaveAdjustment.employee_id == emp.id)
                                     .order_by(LeaveAdjustment.created_at.desc())).all()
    reqs = db.session.scalars(select(LeaveRequest).where(LeaveRequest.employee_id == emp.id)
                              .order_by(LeaveRequest.start_date.desc())).all()
    return render_template("leave/employee_balance.html", employee=emp, year=year, form=form,
                           balances=svc.balances(emp, year), adjustments=adjustments, requests=reqs)


@bp.post("/carry-over")
@permission_required("leave.manage")
def carry_over():
    form = CarryOverForm()
    if not form.validate_on_submit():
        flash(_first_error(form), "danger")
        return redirect(url_for("leave.balances"))
    if form.year.data >= _today().year:
        flash("You can only close a year that has ended.", "danger")
        return redirect(url_for("leave.balances"))
    n = svc.carry_over(current_user, form.year.data, _org())
    flash(f"Carried unused leave from {form.year.data} into {form.year.data + 1} for {n} balance(s). "
          "Running it again will not duplicate entries.", "success")
    return redirect(url_for("leave.balances", year=form.year.data + 1))


@bp.route("/record", methods=["GET", "POST"])
@permission_required("leave.manage")
def record():
    """HR records leave on someone's behalf (paper form, past leave) — approved immediately."""
    emp = None
    emp_id = request.values.get("employee_id")
    if emp_id and str(emp_id).isdigit():
        emp = get_scoped_or_404(Employee, emp_id)
    form = _request_form(emp, HRLeaveRecordForm, formdata=request.form if request.method == "POST" else None)
    form.employee_id.choices = _opt((e.id, f"{e.full_name} ({e.employee_number})") for e in emp_svc.supervisor_candidates())
    if request.method == "GET":
        form.employee_id.data = str(emp.id) if emp else ""
        form.start_date.data = form.end_date.data = _today()
    if form.validate_on_submit():
        emp = get_scoped_or_404(Employee, form.employee_id.data)
        lt = get_scoped_or_404(LeaveType, form.leave_type_id.data)
        try:
            req = svc.submit(current_user, emp, lt, form.start_date.data, form.end_date.data, _org(),
                             reason=form.reason.data, relief_id=int(form.relief_employee_id.data) if form.relief_employee_id.data else None,
                             attachment_upload=form.attachment.data if form.attachment.data and form.attachment.data.filename else None,
                             record_as_approved=True)
            flash(f"{lt.name} recorded for {emp.full_name} ({svc.d1(req.days)} {lt.unit_label}).", "success")
            return redirect(url_for("leave.request_detail", rid=req.id))
        except (svc.LeaveError, UploadError) as e:
            db.session.rollback()
            _apply_error(form, e if isinstance(e, svc.LeaveError) else svc.LeaveError(str(e), "attachment"))
    return render_template("leave/record.html", form=form)


# ---------------------------------------------------------------- leave types (policy)
@bp.get("/types")
@permission_required("leave.manage")
def types():
    rows = db.session.scalars(select(LeaveType).order_by(LeaveType.status, LeaveType.sort_order, LeaveType.name)).all()
    return render_template("leave/types.html", types=rows, can_load=_org().country_code == "GH")


@bp.post("/types/load-defaults")
@permission_required("leave.manage")
def load_defaults():
    if not EmptyForm().validate_on_submit():
        abort(400)
    try:
        n = svc.load_defaults(current_user, _org().country_code)
        flash(f"{n} leave type(s) added from Ghana defaults. Review them against your policies and contracts."
              if n else "The default leave types are already set up.", "success" if n else "info")
    except svc.LeaveError as e:
        flash(str(e), "danger")
    return redirect(url_for("leave.types"))


def _save_type(form, lt=None):
    creating = lt is None
    lt = lt or LeaveType(organization_id=current_tenant_id())
    for f in ("name", "unit", "accrual", "gender", "description"):
        setattr(lt, f, getattr(form, f).data or (None if f == "description" else getattr(form, f).data))
    lt.code = form.code.data.strip().upper()
    lt.color = form.color.data.lower()
    lt.paid = bool(form.paid.data)
    lt.annual_entitlement = form.annual_entitlement.data if form.accrual.data != "per_request" else None
    lt.max_days_per_request = form.max_days_per_request.data
    lt.max_carry_over = form.max_carry_over.data or 0
    lt.eligible_after_months = form.eligible_after_months.data or 0
    lt.min_notice_days = form.min_notice_days.data or 0
    lt.requires_attachment = bool(form.requires_attachment.data)
    lt.requires_hr_approval = bool(form.requires_hr_approval.data)
    lt.allow_negative = bool(form.allow_negative.data)
    db.session.add(lt)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        form.code.errors = list(form.code.errors) + ["A leave type with this code already exists."]
        return None
    audit.record("leave.type_created" if creating else "leave.type_updated", target=lt)
    db.session.commit()
    return lt


@bp.route("/types/new", methods=["GET", "POST"])
@permission_required("leave.manage")
def new_type():
    form = LeaveTypeForm()
    if form.validate_on_submit() and _save_type(form):
        flash("Leave type created.", "success")
        return redirect(url_for("leave.types"))
    return render_template("leave/type_form.html", form=form, leave_type=None)


@bp.route("/types/<int:tid>/edit", methods=["GET", "POST"])
@permission_required("leave.manage")
def edit_type(tid):
    lt = get_scoped_or_404(LeaveType, tid)
    form = LeaveTypeForm(obj=lt)
    if form.validate_on_submit() and _save_type(form, lt):
        flash("Leave type updated. Balances are recalculated automatically.", "success")
        return redirect(url_for("leave.types"))
    return render_template("leave/type_form.html", form=form, leave_type=lt)


@bp.post("/types/<int:tid>/<any(archive, restore):action>")
@permission_required("leave.manage")
def archive_type(tid, action):
    lt = get_scoped_or_404(LeaveType, tid)
    if not EmptyForm().validate_on_submit():
        abort(400)
    lt.status = "archived" if action == "archive" else "active"
    audit.record(f"leave.type_{action}d", target=lt)
    db.session.commit()
    flash(f"{lt.name} {'archived' if action == 'archive' else 'restored'}.", "success")
    return redirect(url_for("leave.types"))
