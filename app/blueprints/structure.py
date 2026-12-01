"""Departments & positions (Stage 4 foundation; hierarchy/organogram extended in Stage 5)."""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.forms import DepartmentForm, EmptyForm, JobGradeForm, PositionForm, _opt
from app.models import Department, Employee, JobGrade, Position, utcnow
from app.services import structure as st
from app.security.decorators import permission_required
from app.services import audit
from app.services.employees import supervisor_candidates
from app.tenancy import current_tenant_id, get_scoped_or_404

bp = Blueprint("structure", __name__, url_prefix="/app")

CURRENT = ("probation", "active", "suspended")


def _int_or_none(v):
    return int(v) if v not in (None, "", "0") else None


# ---------------------------------------------------------------- departments
@bp.get("/departments")
@permission_required("employees.view_all")
def departments():
    status = request.args.get("status") or "active"
    counts = dict(db.session.execute(select(Employee.department_id, func.count(Employee.id))
                                     .where(Employee.employment_status.in_(CURRENT))
                                     .group_by(Employee.department_id)).all())
    stmt = select(Department).order_by(Department.name)
    if status in ("active", "closed"):
        stmt = stmt.where(Department.status == status)
    return render_template("structure/departments.html", departments=db.session.scalars(stmt).all(),
                           counts=counts, status=status, unassigned=counts.get(None, 0))


def _dept_form(dept=None, formdata=None):
    form = DepartmentForm(formdata=formdata, obj=dept) if formdata is not None else DepartmentForm(obj=dept)
    others = [d for d in db.session.scalars(select(Department).where(Department.status == "active")
                                            .order_by(Department.name)) if not dept or d.id != dept.id]
    form.parent_id.choices = _opt(((d.id, d.name) for d in others), "None (top level)")
    form.head_employee_id.choices = _opt(((e.id, f"{e.full_name} ({e.employee_number})")
                                          for e in supervisor_candidates()), "No head assigned")
    if formdata is None and dept is not None:
        form.parent_id.data = str(dept.parent_id or "")
        form.head_employee_id.data = str(dept.head_employee_id or "")
    return form


def _save_department(form, dept=None):
    parent_id = _int_or_none(form.parent_id.data)
    if dept is not None and parent_id:
        cur = parent_id  # prevent hierarchy cycles
        while cur:
            if cur == dept.id:
                form.parent_id.errors = list(form.parent_id.errors) + ["A department cannot sit under itself."]
                return None
            cur = db.session.scalar(select(Department.parent_id).where(Department.id == cur))
    creating = dept is None
    dept = dept or Department(organization_id=current_tenant_id())
    dept.name = form.name.data.strip()
    dept.code = (form.code.data or "").strip().upper() or None
    dept.description = form.description.data or None
    dept.parent_id = parent_id
    dept.head_employee_id = _int_or_none(form.head_employee_id.data)
    db.session.add(dept)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        form.name.errors = list(form.name.errors) + ["A department with this name or code already exists."]
        return None
    audit.record("department.created" if creating else "department.updated", target=dept)
    db.session.commit()
    return dept


@bp.route("/departments/new", methods=["GET", "POST"])
@permission_required("structure.manage")
def new_department():
    form = _dept_form(formdata=request.form if request.method == "POST" else None)
    if form.validate_on_submit() and _save_department(form):
        flash("Department created.", "success")
        return redirect(url_for("structure.departments"))
    return render_template("structure/department_form.html", form=form, department=None)


@bp.route("/departments/<int:dept_id>/edit", methods=["GET", "POST"])
@permission_required("structure.manage")
def edit_department(dept_id):
    dept = get_scoped_or_404(Department, dept_id)
    form = _dept_form(dept, formdata=request.form if request.method == "POST" else None)
    if form.validate_on_submit() and _save_department(form, dept):
        flash("Department updated.", "success")
        return redirect(url_for("structure.departments"))
    return render_template("structure/department_form.html", form=form, department=dept)


@bp.post("/departments/<int:dept_id>/close")
@permission_required("structure.manage")
def close_department(dept_id):
    dept = get_scoped_or_404(Department, dept_id)
    if not EmptyForm().validate_on_submit():
        abort(400)
    staff = db.session.scalar(select(func.count(Employee.id)).where(Employee.department_id == dept.id,
                                                                   Employee.employment_status.in_(CURRENT)))
    if staff:
        flash(f"Transfer the {staff} current employee(s) out of {dept.name} before closing it.", "danger")
        return redirect(url_for("structure.departments"))
    children = db.session.scalar(select(func.count(Department.id)).where(Department.parent_id == dept.id,
                                                                        Department.status == "active"))
    if children:
        flash("Close or move its sub-departments first.", "danger")
        return redirect(url_for("structure.departments"))
    dept.status, dept.closed_at = "closed", utcnow()
    audit.record("department.closed", target=dept)
    db.session.commit()
    flash(f"{dept.name} closed. Its history is kept.", "success")
    return redirect(url_for("structure.departments"))


@bp.post("/departments/<int:dept_id>/reopen")
@permission_required("structure.manage")
def reopen_department(dept_id):
    dept = get_scoped_or_404(Department, dept_id)
    if not EmptyForm().validate_on_submit():
        abort(400)
    dept.status, dept.closed_at = "active", None
    audit.record("department.reopened", target=dept)
    db.session.commit()
    flash(f"{dept.name} reopened.", "success")
    return redirect(url_for("structure.departments", status="active"))


# ---------------------------------------------------------------- positions
@bp.get("/positions")
@permission_required("employees.view_all")
def positions():
    status = request.args.get("status") or "active"
    counts = dict(db.session.execute(select(Employee.position_id, func.count(Employee.id))
                                     .where(Employee.employment_status.in_(CURRENT))
                                     .group_by(Employee.position_id)).all())
    stmt = select(Position).outerjoin(Department, Position.department_id == Department.id).order_by(
        Department.name, Position.title)
    if status in ("active", "archived"):
        stmt = stmt.where(Position.status == status)
    positions = db.session.scalars(stmt).all()
    vac = {p.id: st.vacancies(p, counts) for p in positions}
    if request.args.get("vacant") == "1":
        positions = [p for p in positions if (vac[p.id] or 0) > 0]
    totals = {"establishment": sum(p.establishment or 0 for p in positions),
              "filled": sum(min(counts.get(p.id, 0), p.establishment) for p in positions if p.establishment is not None),
              "vacant": sum(max(v, 0) for v in vac.values() if v is not None and v > 0),
              "over": sum(-v for v in vac.values() if v is not None and v < 0)}
    return render_template("structure/positions.html", positions=positions, counts=counts, vac=vac,
                           status=status, totals=totals, vacant=request.args.get("vacant") == "1")


def _pos_form(pos=None, formdata=None):
    form = PositionForm(formdata=formdata, obj=pos) if formdata is not None else PositionForm(obj=pos)
    form.department_id.choices = _opt(((d.id, d.name) for d in db.session.scalars(
        select(Department).where(Department.status == "active").order_by(Department.name))), "Any department")
    grades = db.session.scalars(select(JobGrade).where(
        (JobGrade.status == "active") | (JobGrade.id == (pos.grade_id if pos else -1)))
        .order_by(JobGrade.level.desc(), JobGrade.code)).all()
    form.grade_id.choices = _opt(((g.id, g.label) for g in grades), "No grade")
    if formdata is None and pos is not None:
        form.department_id.data = str(pos.department_id or "")
        form.grade_id.data = str(pos.grade_id or "")
    return form


def _save_position(form, pos=None):
    creating = pos is None
    pos = pos or Position(organization_id=current_tenant_id())
    pos.title = form.title.data.strip()
    pos.department_id = _int_or_none(form.department_id.data)
    pos.grade_id = _int_or_none(form.grade_id.data)
    pos.establishment = form.establishment.data
    pos.description = form.description.data or None
    db.session.add(pos)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        form.title.errors = list(form.title.errors) + ["This position already exists in that department."]
        return None
    audit.record("position.created" if creating else "position.updated", target=pos, target_label=pos.title)
    db.session.commit()
    return pos


@bp.route("/positions/new", methods=["GET", "POST"])
@permission_required("structure.manage")
def new_position():
    form = _pos_form(formdata=request.form if request.method == "POST" else None)
    if request.method == "GET" and request.args.get("department", "").isdigit():
        form.department_id.data = request.args["department"]
    if form.validate_on_submit() and _save_position(form):
        flash("Position created.", "success")
        return redirect(url_for("structure.positions"))
    return render_template("structure/position_form.html", form=form, position=None)


@bp.route("/positions/<int:pos_id>/edit", methods=["GET", "POST"])
@permission_required("structure.manage")
def edit_position(pos_id):
    pos = get_scoped_or_404(Position, pos_id)
    form = _pos_form(pos, formdata=request.form if request.method == "POST" else None)
    if form.validate_on_submit() and _save_position(form, pos):
        flash("Position updated.", "success")
        return redirect(url_for("structure.positions"))
    return render_template("structure/position_form.html", form=form, position=pos)


@bp.post("/positions/<int:pos_id>/<any(archive, restore):action>")
@permission_required("structure.manage")
def archive_position(pos_id, action):
    pos = get_scoped_or_404(Position, pos_id)
    if not EmptyForm().validate_on_submit():
        abort(400)
    pos.status = "archived" if action == "archive" else "active"
    audit.record(f"position.{action}d", target=pos, target_label=pos.title)
    db.session.commit()
    flash(f"{pos.title} {'archived' if action == 'archive' else 'restored'}.", "success")
    return redirect(url_for("structure.positions"))


# ---------------------------------------------------------------- department detail
@bp.get("/departments/<int:dept_id>")
@permission_required("employees.view")
def department(dept_id):
    dept = get_scoped_or_404(Department, dept_id)
    if not st.can_view_department(current_user, dept):
        abort(404)
    children = st.department_children_map()
    subs = db.session.scalars(select(Department).where(Department.parent_id == dept.id, Department.status == "active")
                              .order_by(Department.name)).all()
    counts = st.headcounts_by_department()
    branch = st.descendant_ids([dept.id], children)
    staff = db.session.scalars(select(Employee).where(Employee.department_id == dept.id,
                                                      Employee.employment_status.in_(CURRENT))
                               .order_by(Employee.first_name, Employee.last_name)).all()
    holders = st.holders_by_position()
    positions = db.session.scalars(select(Position).where(Position.department_id == dept.id,
                                                          Position.status == "active").order_by(Position.title)).all()
    return render_template("structure/department.html", dept=dept, subs=subs, counts=counts, staff=staff,
                           positions=positions, holders=holders, vac={p.id: st.vacancies(p, holders) for p in positions},
                           trail=st.ancestors(dept), branch_total=sum(counts.get(d, 0) for d in branch))


# ---------------------------------------------------------------- organogram
@bp.get("/org-chart")
@permission_required("employees.view")
def org_chart():
    view = request.args.get("view") if request.args.get("view") in ("departments", "people") else "departments"
    layout = "list" if request.args.get("layout") == "list" else "chart"
    view_all = current_user.has_permission("employees.view_all")
    ctx = {"view": view, "layout": layout, "view_all": view_all}
    if view == "departments":
        visible = None if view_all else st.headed_department_ids(current_user)
        if not view_all and not visible:
            view = ctx["view"] = "people"  # supervisors without departments see their reporting line
        else:
            ctx["roots"], ctx["unassigned_count"] = st.department_tree(visible)
    if view == "people":
        root = request.args.get("root", "")
        dept = request.args.get("department", "")
        leaders, unassigned = st.reporting_tree(current_user, root_id=int(root) if root.isdigit() else None,
                                                department_id=int(dept) if dept.isdigit() else None)
        ctx.update(leaders=leaders, unassigned=unassigned, root=root, dept=dept,
                   focus=db.session.get(Employee, int(root)) if root.isdigit() else None,
                   departments=db.session.scalars(select(Department).where(Department.status == "active")
                                                  .order_by(Department.name)).all() if view_all else [])
    return render_template("structure/org_chart.html", **ctx)


# ---------------------------------------------------------------- job grades
@bp.get("/grades")
@permission_required("employees.view_all")
def grades():
    status = request.args.get("status") or "active"
    rows = db.session.scalars(select(JobGrade).where(JobGrade.status == status)
                              .order_by(JobGrade.level.desc(), JobGrade.code)).all()
    pos_counts = dict(db.session.execute(select(Position.grade_id, func.count(Position.id))
                                         .where(Position.status == "active").group_by(Position.grade_id)).all())
    emp_counts = dict(db.session.execute(
        select(Position.grade_id, func.count(Employee.id)).join(Employee, Employee.position_id == Position.id)
        .where(Employee.employment_status.in_(CURRENT)).group_by(Position.grade_id)).all())
    return render_template("structure/grades.html", grades=rows, status=status, pos_counts=pos_counts,
                           emp_counts=emp_counts, sensitive=current_user.has_permission("employees.sensitive"))


def _grade_form(grade=None):
    form = JobGradeForm(obj=grade)
    if not current_user.has_permission("employees.sensitive"):
        del form.min_salary
        del form.max_salary
    return form


def _save_grade(form, grade=None):
    creating = grade is None
    grade = grade or JobGrade(organization_id=current_tenant_id())
    grade.code = form.code.data.strip().upper()
    grade.name = form.name.data.strip()
    grade.level = form.level.data
    grade.description = form.description.data or None
    changes_band = False
    if "min_salary" in form:
        changes_band = (grade.min_salary, grade.max_salary) != (form.min_salary.data, form.max_salary.data)
        grade.min_salary, grade.max_salary = form.min_salary.data, form.max_salary.data
    db.session.add(grade)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        form.code.errors = list(form.code.errors) + ["A grade with this code already exists."]
        return None
    audit.record("grade.created" if creating else "grade.updated", target=grade, target_label=grade.label,
                 details={"salary_band_changed": True} if changes_band and not creating else None)
    db.session.commit()
    return grade


@bp.route("/grades/new", methods=["GET", "POST"])
@permission_required("structure.manage")
def new_grade():
    form = _grade_form()
    if form.validate_on_submit() and _save_grade(form):
        flash("Job grade created.", "success")
        return redirect(url_for("structure.grades"))
    return render_template("structure/grade_form.html", form=form, grade=None)


@bp.route("/grades/<int:grade_id>/edit", methods=["GET", "POST"])
@permission_required("structure.manage")
def edit_grade(grade_id):
    grade = get_scoped_or_404(JobGrade, grade_id)
    form = _grade_form(grade)
    if form.validate_on_submit() and _save_grade(form, grade):
        flash("Job grade updated.", "success")
        return redirect(url_for("structure.grades"))
    return render_template("structure/grade_form.html", form=form, grade=grade)


@bp.post("/grades/<int:grade_id>/<any(archive, restore):action>")
@permission_required("structure.manage")
def archive_grade(grade_id, action):
    grade = get_scoped_or_404(JobGrade, grade_id)
    if not EmptyForm().validate_on_submit():
        abort(400)
    grade.status = "archived" if action == "archive" else "active"
    audit.record(f"grade.{action}d", target=grade, target_label=grade.label)
    db.session.commit()
    flash(f"Grade {grade.code} {'archived' if action == 'archive' else 'restored'}.", "success")
    return redirect(url_for("structure.grades"))
