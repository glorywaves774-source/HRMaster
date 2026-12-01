"""Performance management (Stage 11): /app/performance."""
from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.forms import (AppraisalCycleForm, AppraisalTemplateForm, CompleteAppraisalForm, DevelopmentForm, EmptyForm,
                       ObjectiveForm, _opt)
from app.models import (Appraisal, AppraisalCycle, AppraisalTemplate, Department, DevelopmentAction, Objective)
from app.models.performance import (DEV_STATUSES, RATING_LABELS, RATING_SCALE, RECOMMENDATIONS, STAGE_LABELS,
                                    STAGES)
from app.security.decorators import org_required, permission_required
from app.services import performance as svc
from app.tenancy import get_scoped_or_404

bp = Blueprint("performance", __name__, url_prefix="/app/performance")

STAGE_TONES = {"objectives": "neutral", "self_assessment": "info", "manager_review": "info",
               "second_review": "info", "hr_review": "warning", "completed": "success"}
RATING_TONES = {5: "success", 4: "success", 3: "info", 2: "warning", 1: "danger"}


@bp.app_context_processor
def _ctx():
    def performance_enabled():
        org = current_user.organization if current_user.is_authenticated else None
        return svc.plan_allows(org)

    def performance_actions():
        if not current_user.is_authenticated or current_user.organization_id is None:
            return 0
        if not svc.plan_allows(current_user.organization):
            return 0
        return svc.action_count(current_user)
    return {"performance_enabled": performance_enabled, "performance_actions": performance_actions,
            "appraisal_stage_labels": STAGE_LABELS, "appraisal_stage_tones": STAGE_TONES,
            "rating_labels": RATING_LABELS, "rating_tones": RATING_TONES, "rating_scale": RATING_SCALE,
            "appraisal_recommendation_labels": dict(RECOMMENDATIONS)}


@bp.before_request
def _plan_gate():
    if not current_user.is_authenticated or current_user.organization_id is None:
        return None
    if not svc.plan_allows(current_user.organization):
        return render_template("performance/upgrade.html"), 402
    return None


def _err(form, e):
    f = getattr(form, e.field, None) if (form is not None and e.field) else None
    if f is not None:
        f.errors = list(f.errors) + [str(e)]
    else:
        flash(str(e), "danger")


def _csrf():
    if not EmptyForm().validate_on_submit():
        abort(400)


def _appraisal(aid):
    a = get_scoped_or_404(Appraisal, aid)
    if not svc.can_view(current_user, a):
        abort(404)
    return a


def _back(a, anchor=""):
    return redirect(url_for("performance.appraisal", aid=a.id) + anchor)


# ---------------------------------------------------------------- lists
@bp.get("/")
@org_required
def index():
    if not current_user.has_any_permission("performance.self", "performance.review", "performance.manage"):
        abort(403)
    emp = svc._employee_of(current_user)
    mine = svc.my_appraisals(emp) if emp is not None else []
    review = [a for a in svc.to_review(emp) if svc.waiting_on(current_user, a)]
    return render_template("performance/index.html", employee=emp, mine=mine, review=review,
                           waiting=lambda a: svc.waiting_on(current_user, a))


@bp.get("/team")
@org_required
def team():
    emp = svc._employee_of(current_user)
    items = svc.team_appraisals(emp)
    if not items and not current_user.has_permission("performance.review"):
        abort(403)
    return render_template("performance/team.html", items=items, waiting=lambda a: svc.waiting_on(current_user, a))


# ---------------------------------------------------------------- appraisal workspace
@bp.get("/appraisals/<int:aid>")
@org_required
def appraisal(aid):
    a = _appraisal(aid)
    r = svc.roles(current_user, a)
    obj_form = ObjectiveForm(prefix="obj")
    dev_form = DevelopmentForm(prefix="dev")
    done_form = CompleteAppraisalForm(prefix="done")
    # Confidentiality: the employee sees reviewer comments only once the appraisal is completed.
    show_review = bool(r & {"reviewer", "second", "hr"}) or a.stage == "completed"
    show_self = True
    stage_index = [k for k, _ in STAGES].index(a.stage)
    return render_template("performance/appraisal.html", a=a, roles=r, has=lambda *names: bool(r & set(names)),
                           t=a.cycle.template, obj_form=obj_form,
                           dev_form=dev_form, done_form=done_form, show_review=show_review, show_self=show_self,
                           stages=[s for s in STAGES if s[0] != "second_review" or
                                   (a.second_reviewer_id and a.cycle.template.second_review)],
                           stage_index=stage_index, editable=a.cycle.status == "active",
                           self_applies=svc.self_assessment_applies(a),
                           calc_rating=svc.rating_from_score(a.overall_score),
                           dev_statuses=DEV_STATUSES, recommendations=RECOMMENDATIONS)


def _action(aid, fn, ok, anchor=""):
    a = _appraisal(aid)
    try:
        fn(a)
        if ok:
            flash(ok, "success")
    except svc.PerformanceError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return _back(a, anchor)


@bp.post("/appraisals/<int:aid>/objectives")
@bp.post("/appraisals/<int:aid>/objectives/<int:oid>")
@org_required
def save_objective(aid, oid=None):
    a = _appraisal(aid)
    form = ObjectiveForm(prefix="obj")
    obj = None
    if oid is not None:
        obj = get_scoped_or_404(Objective, oid)
        if obj.appraisal_id != a.id:
            abort(404)
    if not form.validate_on_submit():
        flash(next((e for f in form for e in f.errors), "Check the objective."), "danger")
        return _back(a, "#objectives")
    try:
        svc.save_objective(current_user, a, obj, {"title": form.title.data, "measure": form.measure.data,
                                                  "target": form.target.data, "weight": form.weight.data})
        flash("Objective saved.", "success")
    except svc.PerformanceError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return _back(a, "#objectives")


@bp.post("/appraisals/<int:aid>/objectives/<int:oid>/delete")
@org_required
def delete_objective(aid, oid):
    _csrf()
    a = _appraisal(aid)
    obj = get_scoped_or_404(Objective, oid)
    if obj.appraisal_id != a.id:
        abort(404)
    return _action(aid, lambda a: svc.delete_objective(current_user, a, obj), "Objective removed.", "#objectives")


@bp.post("/appraisals/<int:aid>/send-objectives")
@org_required
def send_objectives(aid):
    _csrf()
    return _action(aid, lambda a: svc.send_objectives(current_user, a), "Your manager has been asked to agree "
                   "your objectives.")


@bp.post("/appraisals/<int:aid>/agree")
@org_required
def agree(aid):
    _csrf()
    return _action(aid, lambda a: svc.agree_objectives(current_user, a), "Objectives agreed.")


@bp.post("/appraisals/<int:aid>/self")
@org_required
def save_self(aid):
    _csrf()
    submit = request.form.get("submit") == "1"
    return _action(aid, lambda a: svc.save_self(current_user, a, request.form, submit),
                   "Self-assessment submitted to your manager." if submit else "Draft saved.", "#assessment")


@bp.post("/appraisals/<int:aid>/skip-self")
@org_required
def skip_self(aid):
    _csrf()
    return _action(aid, lambda a: svc.skip_self(current_user, a, request.form.get("reason")),
                   "Self-assessment skipped; you can now complete the review.")


@bp.post("/appraisals/<int:aid>/review")
@org_required
def save_review(aid):
    _csrf()
    submit = request.form.get("submit") == "1"
    return _action(aid, lambda a: svc.save_review(current_user, a, request.form, submit),
                   "Review submitted." if submit else "Draft saved.", "#assessment")


@bp.post("/appraisals/<int:aid>/second")
@org_required
def save_second(aid):
    _csrf()
    submit = request.form.get("submit") == "1"
    return _action(aid, lambda a: svc.save_second(current_user, a, request.form.get("second_comment"), submit),
                   "Sent to HR." if submit else "Comment saved.", "#decision")


@bp.post("/appraisals/<int:aid>/complete")
@org_required
def complete(aid):
    a = _appraisal(aid)
    form = CompleteAppraisalForm(prefix="done")
    if not form.validate_on_submit():
        abort(400)
    try:
        svc.complete(current_user, a, form.final_rating.data or None, form.reason.data, form.comment.data)
        flash("Appraisal completed. The employee has been notified.", "success")
    except svc.PerformanceError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return _back(a, "#decision")


@bp.post("/appraisals/<int:aid>/return")
@org_required
def return_stage(aid):
    _csrf()
    return _action(aid, lambda a: svc.return_stage(current_user, a, request.form.get("note")), "Returned.")


@bp.post("/appraisals/<int:aid>/acknowledge")
@org_required
def acknowledge(aid):
    _csrf()
    return _action(aid, lambda a: svc.acknowledge(current_user, a, request.form.get("comment")),
                   "Thank you — your acknowledgement is recorded.", "#decision")


@bp.post("/appraisals/<int:aid>/development")
@org_required
def add_development(aid):
    a = _appraisal(aid)
    form = DevelopmentForm(prefix="dev")
    if not form.validate_on_submit():
        flash(next((e for f in form for e in f.errors), "Check the action."), "danger")
        return _back(a, "#development")
    try:
        svc.save_development(current_user, a, {"need": form.need.data, "action_type": form.action_type.data,
                                               "action": form.action.data, "due_date": form.due_date.data})
        flash("Development action added.", "success")
    except svc.PerformanceError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return _back(a, "#development")


@bp.post("/appraisals/<int:aid>/development/<int:did>/<any(status, delete):op>")
@org_required
def development_action(aid, did, op):
    _csrf()
    a = _appraisal(aid)
    act = get_scoped_or_404(DevelopmentAction, did)
    if act.appraisal_id != a.id:
        abort(404)
    if op == "delete":
        return _action(aid, lambda a: svc.delete_development(current_user, a, act), "Removed.", "#development")
    return _action(aid, lambda a: svc.save_development(current_user, a, {"status": request.form.get("status")}, act),
                   "Updated.", "#development")


@bp.get("/appraisals/<int:aid>/print")
@org_required
def print_view(aid):
    a = _appraisal(aid)
    r = svc.roles(current_user, a)
    if a.stage != "completed" and not r & {"reviewer", "second", "hr"}:
        abort(404)
    return render_template("performance/print.html", a=a, t=a.cycle.template, org=current_user.organization)


# ---------------------------------------------------------------- cycles (HR)
@bp.get("/cycles")
@permission_required("performance.manage")
def cycles():
    items = db.session.scalars(select(AppraisalCycle).order_by(AppraisalCycle.period_end.desc())).all()
    stats = {c.id: svc.cycle_stats(c) for c in items if c.status != "draft"}
    return render_template("performance/cycles.html", cycles=items, stats=stats,
                           has_templates=bool(db.session.scalar(select(AppraisalTemplate.id))))


def _cycle_form(c=None):
    form = AppraisalCycleForm(obj=c)
    tpls = db.session.scalars(select(AppraisalTemplate).where(AppraisalTemplate.status == "active")
                              .order_by(AppraisalTemplate.name))
    form.template_id.choices = _opt(((t.id, t.name) for t in tpls), "Choose…")
    depts = db.session.scalars(select(Department).where(Department.status == "active").order_by(Department.name))
    form.department_id.choices = _opt(((d.id, d.name) for d in depts), "All employees")
    if request.method == "GET" and c is not None:
        form.template_id.data, form.department_id.data = str(c.template_id), str(c.department_id or "")
    if form.validate_on_submit():
        new = c is None
        c = c or AppraisalCycle()
        for f in ("name", "period_start", "period_end", "objectives_due", "self_due", "review_due"):
            setattr(c, f, getattr(form, f).data)
        c.min_service_months = form.min_service_months.data or 0
        c.template_id = int(form.template_id.data)
        c.template = db.session.get(AppraisalTemplate, c.template_id)
        c.department_id = int(form.department_id.data) if form.department_id.data else None
        try:
            svc.save_cycle(current_user, c, new=new)
            flash("Cycle saved. Check who is included, then launch it.", "success")
            return redirect(url_for("performance.cycle", cid=c.id))
        except svc.PerformanceError as e:
            db.session.rollback()
            _err(form, e)
        except IntegrityError:
            db.session.rollback()
            form.name.errors = list(form.name.errors) + ["A cycle with this name already exists."]
    return render_template("performance/cycle_form.html", form=form, cycle=c)


@bp.route("/cycles/new", methods=["GET", "POST"])
@permission_required("performance.manage")
def new_cycle():
    return _cycle_form()


@bp.route("/cycles/<int:cid>/edit", methods=["GET", "POST"])
@permission_required("performance.manage")
def edit_cycle(cid):
    return _cycle_form(get_scoped_or_404(AppraisalCycle, cid))


@bp.get("/cycles/<int:cid>")
@permission_required("performance.manage")
def cycle(cid):
    c = get_scoped_or_404(AppraisalCycle, cid)
    stage = request.args.get("stage") or ""
    q = (request.args.get("q") or "").strip().lower()
    items = c.appraisals.order_by(Appraisal.id).all()
    if stage in STAGE_LABELS:
        items = [a for a in items if a.stage == stage]
    if q:
        items = [a for a in items if q in a.employee.full_name.lower() or q in (a.department_name or "").lower()]
    eligible = svc.eligible_employees(c) if c.status == "draft" else None
    return render_template("performance/cycle.html", c=c, items=items, stats=svc.cycle_stats(c), stage=stage, q=q,
                           eligible=eligible, stages=STAGES)


@bp.post("/cycles/<int:cid>/<any(launch, close):op>")
@permission_required("performance.manage")
def cycle_op(cid, op):
    _csrf()
    c = get_scoped_or_404(AppraisalCycle, cid)
    try:
        if op == "launch":
            n = svc.launch(current_user, current_user.organization, c)
            flash(f"Cycle launched: {n} appraisal{'s' if n != 1 else ''} created and everyone notified.", "success")
        else:
            n = svc.close_cycle(current_user, c)
            flash("Cycle closed." + (f" {n} appraisal(s) were not completed and are now read-only." if n else ""),
                  "success" if not n else "warning")
    except svc.PerformanceError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(url_for("performance.cycle", cid=c.id))


@bp.get("/cycles/<int:cid>/results.csv")
@permission_required("performance.manage")
def export(cid):
    c = get_scoped_or_404(AppraisalCycle, cid)
    return Response(svc.export_csv(c), mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="appraisal-results-{c.id}.csv"', "Cache-Control": "no-store"})


# ---------------------------------------------------------------- templates (HR)
@bp.get("/templates")
@permission_required("performance.manage")
def templates():
    items = db.session.scalars(select(AppraisalTemplate).order_by(AppraisalTemplate.name)).all()
    return render_template("performance/templates.html", templates=items)


@bp.post("/templates/load-default")
@permission_required("performance.manage")
def load_template():
    _csrf()
    t = svc.load_default_template(current_user)
    flash("Standard annual appraisal template added." if t else "The standard template already exists.",
          "success" if t else "info")
    return redirect(url_for("performance.templates"))


def _template_form(t=None):
    form = AppraisalTemplateForm(obj=t)
    if request.method == "GET" and t is not None:
        form.competencies.data = "\n".join(f"{c['name']} | {c.get('description') or ''}".rstrip(" |")
                                           for c in t.competencies or [])
    if form.validate_on_submit():
        new = t is None
        t = t or AppraisalTemplate()
        t.name, t.description = form.name.data.strip(), form.description.data
        t.competencies = svc.parse_competencies(form.competencies.data)
        t.objectives_weight = form.objectives_weight.data
        t.min_objectives = form.min_objectives.data or 0
        t.max_objectives = form.max_objectives.data or 8
        t.self_assessment, t.second_review = form.self_assessment.data, form.second_review.data
        try:
            svc.save_template(current_user, t, new=new)
            flash("Template saved.", "success")
            return redirect(url_for("performance.templates"))
        except svc.PerformanceError as e:
            db.session.rollback()
            _err(form, e)
        except IntegrityError:
            db.session.rollback()
            form.name.errors = list(form.name.errors) + ["A template with this name already exists."]
    in_use = t is not None and db.session.scalar(select(AppraisalCycle.id).where(
        AppraisalCycle.template_id == t.id, AppraisalCycle.status != "draft")) is not None
    return render_template("performance/template_form.html", form=form, template=t, in_use=in_use)


@bp.route("/templates/new", methods=["GET", "POST"])
@permission_required("performance.manage")
def new_template():
    return _template_form()


@bp.route("/templates/<int:tid>/edit", methods=["GET", "POST"])
@permission_required("performance.manage")
def edit_template(tid):
    t = get_scoped_or_404(AppraisalTemplate, tid)
    if request.method == "POST" and db.session.scalar(select(AppraisalCycle.id).where(
            AppraisalCycle.template_id == t.id, AppraisalCycle.status != "draft")):
        flash("This template is used by a launched cycle. Copy it into a new template to change it.", "danger")
        return redirect(url_for("performance.templates"))
    return _template_form(t)
