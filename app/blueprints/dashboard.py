from flask import Blueprint, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, or_, select

from app.extensions import db
from app.models import AuditLog, Department, Employee, Invitation, Notification, Role, User, utcnow
from app.security.decorators import org_required, permission_required
from app.services.notifications import mark_all_read

bp = Blueprint("dashboard", __name__, url_prefix="/app")

NEXT_MODULES = [
    ("globe", "Multi-country & localisation", "More countries' payroll rules, currencies and languages", "Stage 21"),
    ("shield-check", "Security & data protection", "2-step sign-in, retention rules and data-subject requests",
     "Stage 22"),
]


@bp.get("/")
@permission_required("org.dashboard")
def index():
    from app.blueprints.ess import home_context, is_self_service_only
    if is_self_service_only(current_user):
        return render_template("ess/home.html", **home_context())
    org = current_user.organization
    stats = {}
    checklist = []
    activity = []
    if current_user.has_permission("users.view"):
        stats["active_users"] = db.session.scalar(select(func.count(User.id)).where(User.active.is_(True)))
        stats["inactive_users"] = db.session.scalar(select(func.count(User.id)).where(User.active.is_(False)))
        stats["pending_invites"] = db.session.scalar(
            select(func.count(Invitation.id)).where(Invitation.accepted_at.is_(None), Invitation.revoked_at.is_(None),
                                                    Invitation.expires_at > utcnow()))
        stats["roles_in_use"] = db.session.scalar(select(func.count(func.distinct(User.role_id))))
        role_rows = db.session.execute(
            select(Role.name, func.count(User.id)).join(User, User.role_id == Role.id)
            .where(User.active.is_(True)).group_by(Role.name, Role.rank).order_by(Role.rank)
        ).all()
        stats["by_role"] = role_rows
    people = None
    if current_user.has_permission("employees.view_all"):
        from app.services.employees import headcount_stats
        people = headcount_stats()
    if current_user.has_permission("org.settings"):
        team_size = (stats.get("active_users") or 0) + (stats.get("pending_invites") or 0)
        has_depts = db.session.scalar(select(func.count(Department.id))) > 0
        has_emps = db.session.scalar(select(func.count(Employee.id))) > 0
        checklist = [
            ("Create your workspace", True, None),
            ("Complete the organization profile", bool(org.address and org.phone), url_for("organization.settings")),
            ("Upload your logo and brand colour", bool(org.logo_file_id), url_for("organization.branding")),
            ("Invite your HR and finance team", team_size > 1, url_for("team.invite")),
            ("Create departments", has_depts, url_for("structure.new_department")),
            ("Add your employees", has_emps, url_for("employees.create")),
        ]
    if current_user.has_permission("audit.view"):
        activity = db.session.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(7)).all()
    attendance = None
    if current_user.has_any_permission("attendance.team", "attendance.manage"):
        from app.services.attendance import daily_register, local_now
        rows, holiday = daily_register(current_user, org, local_now(org).date())
        tally = {}
        for r in rows:
            tally[r.state] = tally.get(r.state, 0) + 1
        attendance = {"present": tally.get("present", 0) + tally.get("late", 0) + tally.get("in", 0),
                      "late": tally.get("late", 0), "absent": tally.get("absent", 0),
                      "not_yet": tally.get("not_yet", 0), "expected": sum(v for k, v in tally.items() if k not in (
                          "rest_day", "holiday", "no_schedule", "suspended", "upcoming", "rest_day_work", "holiday_work")),
                      "holiday": holiday}
    leave = {}
    from app.services import leave as leave_svc
    if current_user.has_any_permission("leave.approve", "leave.manage"):
        leave["to_approve"] = len(leave_svc.pending_for(current_user))
    if current_user.has_permission("leave.apply"):
        from app.services.employees import current_employee_for
        me = current_employee_for(current_user)
        if me is not None:
            from datetime import date as _date
            leave["mine"] = leave_svc.balances(me, _date.today().year)[:2]
    payroll = {}
    from app.services import ess as ess_svc
    from app.services import payroll as pay_svc
    if pay_svc.plan_allows_payroll(org):
        if current_user.has_permission("payroll.view"):
            runs = pay_svc.runs()
            payroll["run"] = next((r for r in runs if r.status != "reversed"), None)
        if current_user.has_permission("payroll.self"):
            from app.services.employees import current_employee_for
            me = current_employee_for(current_user)
            slips = pay_svc.payslips_for(me) if me is not None else []
            payroll["slip"] = slips[0] if slips else None
    return render_template("dashboard/index.html", org=org, stats=stats, checklist=checklist,
                           activity=activity, next_modules=NEXT_MODULES, people=people, attendance=attendance,
                           leave=leave, payroll=payroll, announcements=ess_svc.visible_announcements(current_user)[:3],
                           desk=ess_svc.desk_counts(current_user))


@bp.get("/suspended")
@login_required
def suspended():
    org = current_user.organization
    if org is None or not org.is_suspended:
        return redirect(url_for("dashboard.index"))
    return render_template("dashboard/suspended.html", org=org), 403


@bp.route("/notifications", methods=["GET", "POST"])
@org_required
def notifications():
    if request.method == "POST":
        from app.forms import EmptyForm
        if EmptyForm().validate_on_submit():
            mark_all_read(current_user)
            db.session.commit()
        return redirect(request.referrer or url_for("dashboard.notifications"))
    items = db.session.scalars(
        select(Notification).where(Notification.user_id == current_user.id)
        .order_by(Notification.created_at.desc()).limit(100)
    ).all()
    return render_template("dashboard/notifications.html", items=items)


@bp.get("/search")
@org_required
def search():
    q = (request.args.get("q") or "").strip()[:100]
    users, employees = [], []
    if q and current_user.has_permission("employees.view"):
        from app.services.employees import scoped_employees
        like = f"%{q.lower()}%"
        employees = db.session.scalars(scoped_employees(current_user).where(or_(
            func.lower(func.concat(Employee.first_name, " ", Employee.last_name)).like(like),
            func.lower(Employee.employee_number).like(like), func.lower(func.coalesce(Employee.email, "")).like(like)))
            .order_by(Employee.first_name).limit(25)).all()
    if q and current_user.has_permission("users.view"):
        like = f"%{q.lower()}%"
        users = db.session.scalars(
            select(User).where(or_(func.lower(User.full_name).like(like), func.lower(User.email).like(like),
                                   func.lower(User.job_title).like(like)))
            .order_by(User.full_name).limit(25)
        ).all()
    return render_template("dashboard/search.html", q=q, users=users, employees=employees)
