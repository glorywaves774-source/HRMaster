"""Reports & analytics (Stage 16) at /app/reports."""
from datetime import date, datetime, timezone

import click
from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import select

from app.extensions import db
from app.forms import EmptyForm, ReportScheduleForm, opts
from app.models import ReportRun, ReportSchedule
from app.models.employee import EMPLOYMENT_TYPES
from app.security.decorators import org_required, permission_required
from app.services import audit
from app.services import reports as svc
from app.tenancy import get_scoped_or_404

bp = Blueprint("reports", __name__, url_prefix="/app/reports")


@bp.app_context_processor
def _ctx():
    def analytics_enabled():
        if not current_user.is_authenticated or current_user.organization_id is None:
            return False
        return svc.plan_allows(current_user.organization) and current_user.has_permission("reports.view")

    def reports_delivered_unread():
        if not analytics_enabled():
            return 0
        return len(db.session.scalars(select(ReportRun.id).where(
            ReportRun.user_id == current_user.id, ReportRun.status == "ok", ReportRun.read_at.is_(None))).all())
    return {"analytics_enabled": analytics_enabled, "reports_delivered_unread": reports_delivered_unread,
            "report_fmt": report_fmt}


def report_fmt(v, fmt="int"):
    """Display formatting shared by the screen and print views ("—" = none or suppressed)."""
    if v is None or v == "":
        return "—"
    try:
        if fmt == "money":
            return f"GH₵ {float(v):,.2f}"
        if fmt == "money_kpi":  # headline tiles: shorter so large sums fit on one line
            x = float(v)
            if abs(x) >= 1_000_000:
                return f"GH₵ {x / 1_000_000:,.2f}m"
            return f"GH₵ {x:,.0f}" if abs(x) >= 10_000 else f"GH₵ {x:,.2f}"
        if fmt == "pct":
            return f"{float(v):,.1f}%"
        if fmt == "num":
            return f"{float(v):,.1f}"
        if fmt == "rating":
            return f"{float(v):.2f}"
        if fmt == "days":
            return f"{int(round(float(v)))} days"
        if fmt == "delta":
            return f"{int(v):+d}"
        if fmt == "int":
            return f"{int(round(float(v))):,}"
        if fmt == "date":
            return date.fromisoformat(str(v)).strftime("%d %b %Y")
    except (TypeError, ValueError):
        return str(v)
    return str(v)


@bp.before_request
def _gate():
    if not current_user.is_authenticated or current_user.organization_id is None:
        return None
    if not svc.plan_allows(current_user.organization):
        return render_template("reports/upgrade.html"), 402
    return None


def _csrf():
    if not EmptyForm().validate_on_submit():
        abort(400)


def _report_or_404(key):
    if key not in svc.REPORTS:
        abort(404)
    if not svc.can_view(current_user, key):
        abort(403)
    return svc.REPORTS[key]


def _filters():
    f = svc.parse_filters(request.args)
    for e in f.errors:
        flash(e, "warning")
    if f.department_id and f.department_id not in {d.id for d in svc.departments_for(current_user)}:
        flash("That department is outside your reporting scope.", "warning")
        f.department_id = None
    return f


def _filter_ctx(f):
    return {"f": f, "presets": svc.PRESETS, "departments": svc.departments_for(current_user),
            "types": EMPLOYMENT_TYPES, "scope": svc.scope_for(current_user)}


# ---------------------------------------------------------------- catalogue
@bp.route("/")
@org_required
@permission_required("reports.view")
def index():
    sc = svc.scope_for(current_user)
    return render_template("reports/index.html", catalogue=svc.catalogue(current_user),
                           ov=None if sc.empty else svc.overview(current_user), scope=sc,
                           schedules=svc.visible_schedules(current_user),
                           relations_report=_relations_link())


def _relations_link():
    from app.services import relations as rel
    if rel.plan_allows(current_user.organization) and current_user.has_permission("relations.manage"):
        return url_for("relations.reports")
    return None


@bp.route("/<key>")
@org_required
@permission_required("reports.view")
def view(key):
    rd = _report_or_404(key)
    f = _filters()
    sc = svc.scope_for(current_user)
    result = None if sc.empty else svc.compute(current_user, key, f)
    if result is not None:
        svc.record_view(current_user, key, f)
        db.session.commit()
    return render_template("reports/view.html", rd=rd, r=result, **_filter_ctx(f))


@bp.route("/<key>/print")
@org_required
@permission_required("reports.view")
def print_view(key):
    rd = _report_or_404(key)
    f = _filters()
    if svc.scope_for(current_user).empty:
        abort(404)
    result = svc.compute(current_user, key, f)
    svc.record_export(current_user, key, "print", f)
    db.session.commit()
    return render_template("reports/print.html", rd=rd, r=result, org=current_user.organization)


def _download(result, fmt, stem):
    stamp = date.today().isoformat()
    if fmt == "csv":
        return Response(svc.to_csv(result), mimetype="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{stem}-{stamp}.csv"'})
    return Response(svc.to_xlsx(result),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{stem}-{stamp}.xlsx"'})


@bp.route("/<key>/export.<fmt>")
@org_required
@permission_required("reports.view")
def export(key, fmt):
    if fmt not in ("csv", "xlsx"):
        abort(404)
    _report_or_404(key)
    f = _filters()
    if svc.scope_for(current_user).empty:
        abort(404)
    result = svc.compute(current_user, key, f)
    svc.record_export(current_user, key, fmt, f)
    db.session.commit()
    return _download(result, fmt, f"hrmaster-{key}")


# ---------------------------------------------------------------- delivered (scheduled) copies
def _my_run(rid):
    run = get_scoped_or_404(ReportRun, rid)
    if run.user_id != current_user.id or run.status != "ok":
        abort(404)
    return run


@bp.route("/delivered")
@org_required
@permission_required("reports.view")
def delivered():
    runs = db.session.scalars(select(ReportRun).where(ReportRun.user_id == current_user.id, ReportRun.status == "ok")
                              .order_by(ReportRun.created_at.desc()).limit(200)).all()
    return render_template("reports/delivered.html", runs=runs, form=EmptyForm())


@bp.route("/delivered/<int:rid>")
@org_required
@permission_required("reports.view")
def run_view(rid):
    run = _my_run(rid)
    if run.read_at is None:
        run.read_at = datetime.now(timezone.utc)
        db.session.commit()
    rd = svc.REPORTS.get(run.report_key)
    return render_template("reports/view.html", rd=rd, r=run.result, run=run, form=EmptyForm())


@bp.route("/delivered/<int:rid>/export.<fmt>")
@org_required
@permission_required("reports.view")
def run_export(rid, fmt):
    if fmt not in ("csv", "xlsx"):
        abort(404)
    run = _my_run(rid)
    audit.record("report.exported", target=run, target_label=run.title,
                 details={"report": run.report_key, "format": fmt, "delivered_copy": True})
    db.session.commit()
    return _download(run.result, fmt, f"hrmaster-{run.report_key}-{run.period_to.isoformat()}")


@bp.route("/delivered/<int:rid>/print")
@org_required
@permission_required("reports.view")
def run_print(rid):
    run = _my_run(rid)
    return render_template("reports/print.html", rd=svc.REPORTS.get(run.report_key), r=run.result,
                           org=current_user.organization, run=run)


@bp.route("/delivered/<int:rid>/delete", methods=["POST"])
@org_required
@permission_required("reports.view")
def run_delete(rid):
    _csrf()
    run = _my_run(rid)
    db.session.delete(run)
    db.session.commit()
    flash("Delivered copy deleted.", "success")
    return redirect(url_for("reports.delivered"))


# ---------------------------------------------------------------- schedules
def _schedule_form(sched=None):
    form = ReportScheduleForm(obj=sched) if sched is not None and request.method == "GET" else ReportScheduleForm()
    form.report_key.choices = opts([(r.key, r.title) for _, rs in svc.catalogue(current_user) for r in rs])
    depts = svc.departments_for(current_user)
    sc = svc.scope_for(current_user)
    form.department_id.choices = opts([(0, "All departments" if sc.everything else "All my departments")]
                                      + [(d.id, d.name) for d in depts])
    form.employment_type.choices = opts([("", "All employment types")] + EMPLOYMENT_TYPES)
    people = svc.recipient_candidates(current_user.organization_id)
    if not current_user.has_permission("reports.all"):
        people = [u for u in people if u.id == current_user.id]
    form.recipients.choices = opts([(u.id, f"{u.full_name} · {u.role.name if u.role else ''}") for u in people])
    if request.method == "GET":
        if sched is not None:
            form.recipients.data = [r.user_id for r in sched.recipients]
            form.department_id.data = sched.department_id or 0
            form.employment_type.data = sched.employment_type or ""
        else:
            form.recipients.data = [current_user.id]
            key = request.args.get("report")
            if key in svc.REPORTS:
                form.report_key.data = key
    return form


def _manageable(sid):
    sched = get_scoped_or_404(ReportSchedule, sid)
    if not svc.can_manage_schedule(current_user, sched):
        abort(404)
    return sched


@bp.route("/schedules")
@org_required
@permission_required("reports.view")
def schedules():
    rows = svc.visible_schedules(current_user)
    runs = {}
    for s in rows:
        runs[s.id] = db.session.scalars(select(ReportRun).where(ReportRun.schedule_id == s.id)
                                        .order_by(ReportRun.created_at.desc()).limit(6)).all()
    return render_template("reports/schedules.html", schedules=rows, runs=runs, form=EmptyForm(),
                           can_schedule=current_user.has_permission("reports.schedule"))


def _save(sched):
    form = _schedule_form(sched)
    if form.validate_on_submit():
        try:
            sched = svc.save_schedule(current_user, sched, name=form.name.data, report_key=form.report_key.data,
                                      frequency=form.frequency.data, range_key=form.range_key.data,
                                      department_id=form.department_id.data or None,
                                      employment_type=form.employment_type.data or None,
                                      recipient_ids=form.recipients.data or [], active=form.active.data,
                                      email_copy=form.email_copy.data, attach_excel=form.attach_excel.data)
            db.session.commit()
            flash(f"Schedule saved. Next run on {sched.next_run_on.strftime('%d %b %Y')}.", "success")
            return redirect(url_for("reports.schedules"))
        except svc.ScheduleError as e:
            db.session.rollback()
            flash(str(e), "danger")
    return render_template("reports/schedule_form.html", form=form, sched=sched)


@bp.route("/schedules/new", methods=["GET", "POST"])
@org_required
@permission_required("reports.view", "reports.schedule")
def new_schedule():
    return _save(None)


@bp.route("/schedules/<int:sid>/edit", methods=["GET", "POST"])
@org_required
@permission_required("reports.view", "reports.schedule")
def edit_schedule(sid):
    return _save(_manageable(sid))


@bp.route("/schedules/<int:sid>/run", methods=["POST"])
@org_required
@permission_required("reports.view", "reports.schedule")
def run_schedule_now(sid):
    _csrf()
    sched = _manageable(sid)
    next_on = sched.next_run_on
    runs = svc.run_schedule(sched, date.today(), current_user.organization, actor=current_user)
    sched.next_run_on = next_on  # a manual run does not move the schedule
    db.session.commit()
    ok = sum(1 for r in runs if r.status == "ok")
    flash(f"Delivered to {ok} recipient(s)." + (f" {len(runs) - ok} skipped." if len(runs) > ok else ""),
          "success" if ok else "warning")
    return redirect(url_for("reports.schedules"))


@bp.route("/schedules/<int:sid>/delete", methods=["POST"])
@org_required
@permission_required("reports.view", "reports.schedule")
def delete_schedule(sid):
    _csrf()
    sched = _manageable(sid)
    audit.record("report.schedule_deleted", target=sched, target_label=sched.name)
    db.session.delete(sched)
    db.session.commit()
    flash("Schedule deleted. Copies already delivered are kept.", "success")
    return redirect(url_for("reports.schedules"))


# ---------------------------------------------------------------- CLI
@bp.cli.command("run-scheduled")
@click.option("--date", "on", default=None, help="Run as if today were YYYY-MM-DD (for catch-up or testing).")
def run_scheduled_cmd(on):
    """Run every scheduled report that is due and purge old delivered copies."""
    today = date.fromisoformat(on) if on else date.today()
    s = svc.run_due(today)
    click.echo(f"Ran {s['schedules']} schedule(s): {s['delivered']} delivered, {s['skipped']} skipped; "
               f"purged {s['purged']} old copies.")
