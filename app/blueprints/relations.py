"""Employee relations (Stage 13): HR case management at /app/relations, self-service at /app/me/cases."""
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import select
from werkzeug.datastructures import CombinedMultiDict

from app.blueprints.ess import send_stored
from app.extensions import db
from app.forms import (AppealDecisionForm, AppealForm, CaseAccessForm, CaseForm, CaseNoteForm, DecisionForm,
                       EmptyForm, GrievanceForm, HearingForm, HearingRecordForm, IncidentForm, QueryForm,
                       ResponseForm, CaseSuspendForm, _opt, opts)
from app.models import CaseAccess, CaseEvent, ERCase, Employee, User
from app.models.employee import CURRENT_STATUSES
from app.models.relations import (DISCIPLINARY_CATEGORIES, DISCIPLINARY_OUTCOMES, GRIEVANCE_CATEGORIES,
                                  GRIEVANCE_OUTCOMES, KINDS, STATUSES, WARNING_MONTHS)
from app.security.decorators import org_required, permission_required
from app.services import relations as svc
from app.tenancy import get_scoped_or_404

bp = Blueprint("relations", __name__, url_prefix="/app")

ER_STATUS_TONES = {"open": "info", "investigation": "warning", "query": "warning", "hearing": "warning",
                   "decided": "info", "appeal": "danger", "closed": "neutral", "withdrawn": "neutral"}
ER_SEVERITY_TONES = {"minor": "neutral", "serious": "warning", "gross": "danger"}
ER_OUTCOME_TONES = {"no_case": "success", "counselling": "neutral", "verbal_warning": "warning",
                    "written_warning": "warning", "final_warning": "danger", "suspension": "danger",
                    "demotion": "danger", "dismissal": "danger", "summary_dismissal": "danger", "upheld": "success",
                    "partly_upheld": "info", "not_upheld": "neutral", "resolved": "success"}


def _has_case_access(user):
    return db.session.scalar(select(CaseAccess.id).where(CaseAccess.user_id == user.id).limit(1)) is not None or \
        db.session.scalar(select(ERCase.id).where(ERCase.handler_id == user.id).limit(1)) is not None


@bp.app_context_processor
def _ctx():
    def relations_enabled():
        org = current_user.organization if current_user.is_authenticated else None
        return svc.plan_allows(org)

    def relations_nav():
        if not current_user.is_authenticated or current_user.organization_id is None:
            return False
        if not svc.plan_allows(current_user.organization):
            return False
        return current_user.has_permission("relations.manage") or _has_case_access(current_user)
    return {"relations_enabled": relations_enabled, "relations_nav": relations_nav,
            "er_status_tones": ER_STATUS_TONES, "er_severity_tones": ER_SEVERITY_TONES,
            "er_outcome_tones": ER_OUTCOME_TONES}


@bp.before_request
def _plan_gate():
    if not (request.path.startswith("/app/relations") or request.path.startswith("/app/me/cases")):
        return None
    if not current_user.is_authenticated or current_user.organization_id is None:
        return None
    if not svc.plan_allows(current_user.organization):
        return render_template("relations/upgrade.html"), 402
    return None


def _org():
    return current_user.organization


def _csrf():
    if not EmptyForm().validate_on_submit():
        abort(400)


def _err(form, e):
    f = getattr(form, e.field, None) if (form is not None and e.field) else None
    if f is not None:
        f.errors = list(f.errors) + [str(e)]
    else:
        flash(str(e), "danger")


def _current_employees(exclude=()):
    return [e for e in db.session.scalars(select(Employee).where(Employee.employment_status.in_(CURRENT_STATUSES))
                                          .order_by(Employee.first_name, Employee.last_name))
            if e.id not in exclude]


def _emp_choices(emps, blank="Choose…"):
    return _opt(((e.id, f"{e.full_name} · {e.employee_number}") for e in emps), blank)


def _case_or_404(cid):
    case = get_scoped_or_404(ERCase, cid)
    if not svc.can_view(current_user, case):
        abort(404)  # don't confirm a confidential case exists
    return case


def _signatory_defaults(form):
    if request.method == "GET" or not form.signatory_name.data:
        form.signatory_name.data = form.signatory_name.data or current_user.full_name
        form.signatory_title.data = form.signatory_title.data or current_user.job_title or "Human Resources"


def _outcomes(case):
    return DISCIPLINARY_OUTCOMES if case.kind == "disciplinary" else GRIEVANCE_OUTCOMES


# ================================================================ HR side
@bp.get("/relations/")
@org_required
def index():
    if not relations_access():
        abort(403)
    return render_template("relations/index.html", o=svc.overview(current_user))


def relations_access():
    return current_user.has_permission("relations.manage") or _has_case_access(current_user)


@bp.get("/relations/cases")
@org_required
def cases():
    if not relations_access():
        abort(403)
    kind = request.args.get("kind", "")
    status = request.args.get("status", "active")
    q = (request.args.get("q") or "").strip().lower()
    rows = svc.visible_cases(current_user)
    if kind in dict(KINDS):
        rows = [c for c in rows if c.kind == kind]
    if status == "active":
        rows = [c for c in rows if c.is_active]
    elif status in dict(STATUSES):
        rows = [c for c in rows if c.status == status]
    if q:  # titles are encrypted, so search happens after decryption
        rows = [c for c in rows if q in c.reference.lower() or q in c.employee.full_name.lower()
                or q in (c.title or "").lower()]
    return render_template("relations/cases.html", rows=rows, kind=kind, status=status, q=q, statuses=STATUSES)


@bp.route("/relations/cases/new", methods=["GET", "POST"])
@permission_required("relations.manage")
def new_case():
    kind = request.values.get("kind", "disciplinary")
    if kind not in dict(KINDS):
        kind = "disciplinary"
    form = CaseForm()
    me = svc.employee_of(current_user)
    emps = _current_employees(exclude={me.id} if me else ())
    form.employee_id.choices = _emp_choices(emps)
    form.respondent_id.choices = _emp_choices(emps, "No one in particular")
    form.category.choices = _opt(DISCIPLINARY_CATEGORIES if kind == "disciplinary" else GRIEVANCE_CATEGORIES,
                                 "Choose…")
    if request.method == "GET" and request.args.get("employee_id"):
        form.employee_id.data = request.args["employee_id"]
    if form.validate_on_submit():
        emp = next((e for e in emps if str(e.id) == form.employee_id.data), None)
        resp = next((e for e in emps if str(e.id) == form.respondent_id.data), None) if kind == "grievance" else None
        try:
            case = svc.open_case(current_user, _org(), kind, emp, {
                "category": form.category.data, "severity": form.severity.data, "title": form.title.data,
                "summary": form.summary.data, "desired_outcome": form.desired_outcome.data,
                "incident_date": form.incident_date.data, "restricted": form.restricted.data}, respondent=resp)
            flash(f"Case {case.reference} opened.", "success")
            return redirect(url_for("relations.case", cid=case.id))
        except svc.RelationsError as e:
            db.session.rollback()
            _err(form, e)
    return render_template("relations/case_form.html", form=form, kind=kind)


@bp.get("/relations/cases/<int:cid>")
@org_required
def case(cid):
    c = _case_or_404(cid)
    svc.record_view(current_user, c)
    manage = svc.can_manage(current_user, c)
    events = c.events.all()
    forms = {}
    if manage:
        team = svc.hr_team(c)
        everyone = svc.assignable_users(c)
        forms["note"] = CaseNoteForm(prefix="note")
        forms["suspend"] = CaseSuspendForm(prefix="susp", data={"start": date.today(), "paid": True})
        forms["query"] = QueryForm(prefix="query", data={"due": date.today() + timedelta(days=svc.DEFAULT_QUERY_DAYS),
                                                          "allegations": c.summary})
        forms["hearing"] = HearingForm(prefix="hear")
        forms["hearing"].panel.choices = opts((u.id, u.full_name) for u in everyone)
        forms["record"] = HearingRecordForm(prefix="rec")
        forms["decision"] = DecisionForm(prefix="dec", data={"effective": date.today(), "appeal_days": "10"})
        forms["decision"].outcome.choices = _opt(_outcomes(c), "Choose…")
        forms["response"] = ResponseForm(prefix="resp")
        forms["appeal"] = AppealForm(prefix="app")
        forms["appeal_decision"] = AppealDecisionForm(prefix="ad")
        forms["appeal_decision"].new_outcome.choices = _opt(_outcomes(c), "—")
        forms["access"] = CaseAccessForm(prefix="acc")
        forms["access"].user_id.choices = _opt(((u.id, u.full_name) for u in everyone), "Choose…")
        for f in ("query", "hearing", "decision", "appeal_decision"):
            _signatory_defaults(forms[f])
        handler_choices = team
    else:
        handler_choices = []
        if svc.can_contribute(current_user, c):
            forms["note"] = CaseNoteForm(prefix="note")
            forms["record"] = HearingRecordForm(prefix="rec")
    return render_template("relations/case.html", c=c, events=events, manage=manage, forms=forms,
                           contribute=svc.can_contribute(current_user, c), handlers=handler_choices,
                           access=c.access.all(), my_role=svc.access_role(current_user, c),
                           warning_months=WARNING_MONTHS, today=date.today(),
                           heard=any(e.kind in ("query", "hearing_held") for e in events),
                           hearing_held=any(e.kind == "hearing_held" for e in events),
                           can_decide=manage and svc.access_role(current_user, c) != "investigator",
                           can_decide_appeal=manage and current_user.id != c.decided_by_id
                           and svc.access_role(current_user, c) != "investigator")


def _back(c, anchor=""):
    return redirect(url_for("relations.case", cid=c.id) + anchor)


def _form_errors(form):
    for f in form:
        for e in f.errors:
            flash(f"{f.label.text}: {e}", "danger")
            return


def _run(c, fn, ok_msg, form=None):
    try:
        fn()
        flash(ok_msg, "success")
    except svc.RelationsError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return _back(c)


@bp.post("/relations/cases/<int:cid>/handler")
@org_required
def assign_handler(cid):
    _csrf()
    c = _case_or_404(cid)
    u = db.session.get(User, request.form.get("handler_id", type=int) or 0)
    if u is not None and u.organization_id != c.organization_id:
        u = None
    return _run(c, lambda: svc.assign_handler(current_user, c, u), "Handler assigned.")


@bp.post("/relations/cases/<int:cid>/access")
@org_required
def grant_access(cid):
    c = _case_or_404(cid)
    form = CaseAccessForm(prefix="acc")
    form.user_id.choices = _opt(((u.id, u.full_name) for u in svc.assignable_users(c)), "Choose…")
    if not form.validate_on_submit():
        _form_errors(form)
        return _back(c, "#people")
    u = db.session.get(User, int(form.user_id.data))
    return _run(c, lambda: svc.grant_access(current_user, c, u, form.role.data), "Access updated.")


@bp.post("/relations/cases/<int:cid>/access/<int:aid>/remove")
@org_required
def revoke_access(cid, aid):
    _csrf()
    c = _case_or_404(cid)
    a = get_scoped_or_404(CaseAccess, aid)
    return _run(c, lambda: svc.revoke_access(current_user, c, a), "Access removed.")


@bp.post("/relations/cases/<int:cid>/<any(restrict, unrestrict):op>")
@org_required
def restrict(cid, op):
    _csrf()
    c = _case_or_404(cid)
    return _run(c, lambda: svc.set_restricted(current_user, c, op == "restrict"),
                "Case restricted to the access list." if op == "restrict" else "Case visible to the HR team.")


@bp.post("/relations/cases/<int:cid>/note")
@org_required
def note(cid):
    c = _case_or_404(cid)
    form = CaseNoteForm(CombinedMultiDict((request.files, request.form)), prefix="note")
    if not form.validate_on_submit():
        _form_errors(form)
        return _back(c)
    return _run(c, lambda: svc.add_note(current_user, c, form.body.data, form.file.data), "Added to the case file.")


@bp.post("/relations/cases/<int:cid>/investigate")
@org_required
def investigate(cid):
    _csrf()
    c = _case_or_404(cid)
    return _run(c, lambda: svc.start_investigation(current_user, c, request.form.get("note")),
                "Investigation started.")


@bp.post("/relations/cases/<int:cid>/suspend")
@org_required
def suspend(cid):
    c = _case_or_404(cid)
    form = CaseSuspendForm(prefix="susp")
    if not form.validate_on_submit():
        _form_errors(form)
        return _back(c)
    return _run(c, lambda: svc.suspend(current_user, c, form.start.data, form.until.data, form.paid.data,
                                       form.reason.data), "Suspension recorded and the employee notified.")


@bp.post("/relations/cases/<int:cid>/lift-suspension")
@org_required
def lift_suspension(cid):
    _csrf()
    c = _case_or_404(cid)
    return _run(c, lambda: svc.lift_suspension(current_user, c), "Suspension lifted.")


@bp.post("/relations/cases/<int:cid>/query")
@org_required
def issue_query(cid):
    c = _case_or_404(cid)
    form = QueryForm(prefix="query")
    if not form.validate_on_submit():
        _form_errors(form)
        return _back(c)
    return _run(c, lambda: svc.issue_query(current_user, _org(), c, form.allegations.data, form.due.data,
                                           signatory_name=form.signatory_name.data,
                                           signatory_title=form.signatory_title.data),
                "Query issued. The employee has been notified and can respond online.")


@bp.post("/relations/cases/<int:cid>/response")
@org_required
def record_response(cid):
    c = _case_or_404(cid)
    form = ResponseForm(CombinedMultiDict((request.files, request.form)), prefix="resp")
    if not form.validate_on_submit():
        _form_errors(form)
        return _back(c)
    return _run(c, lambda: svc.respond(current_user, c, form.body.data, form.file.data, on_behalf=True),
                "Response recorded.")


@bp.post("/relations/cases/<int:cid>/hearing")
@org_required
def hearing(cid):
    c = _case_or_404(cid)
    form = HearingForm(prefix="hear")
    if not form.validate_on_submit():
        _form_errors(form)
        return _back(c)
    tz = ZoneInfo(_org().timezone or "Africa/Accra")
    when = form.when.data.replace(tzinfo=tz)
    ids = {int(x) for x in form.panel.data if str(x).isdigit()}
    panel = [u for u in svc.assignable_users(c) if u.id in ids]
    return _run(c, lambda: svc.schedule_hearing(current_user, _org(), c, when, form.location.data, panel,
                                                signatory_name=form.signatory_name.data,
                                                signatory_title=form.signatory_title.data, note=form.note.data),
                "Hearing scheduled. The employee and the panel have been notified.")


@bp.post("/relations/cases/<int:cid>/hearing/record")
@org_required
def record_hearing(cid):
    c = _case_or_404(cid)
    form = HearingRecordForm(CombinedMultiDict((request.files, request.form)), prefix="rec")
    if not form.validate_on_submit():
        _form_errors(form)
        return _back(c)
    return _run(c, lambda: svc.record_hearing(current_user, c, form.minutes.data, form.file.data,
                                              attended=form.attended.data), "Hearing recorded.")


@bp.post("/relations/cases/<int:cid>/decide")
@org_required
def decide(cid):
    c = _case_or_404(cid)
    form = DecisionForm(prefix="dec")
    form.outcome.choices = _opt(_outcomes(c), "Choose…")
    if not form.validate_on_submit():
        _form_errors(form)
        return _back(c)
    return _run(c, lambda: svc.decide(current_user, _org(), c, form.outcome.data, form.reasons.data,
                                      effective=form.effective.data, warning_expires=form.warning_expires.data,
                                      suspension_until=form.suspension_until.data, appeal_days=form.appeal_days.data,
                                      signatory_name=form.signatory_name.data,
                                      signatory_title=form.signatory_title.data),
                "Decision recorded and the outcome letter issued.")


@bp.post("/relations/cases/<int:cid>/appeal")
@org_required
def record_appeal(cid):
    c = _case_or_404(cid)
    form = AppealForm(CombinedMultiDict((request.files, request.form)), prefix="app")
    if not form.validate_on_submit():
        _form_errors(form)
        return _back(c)
    return _run(c, lambda: svc.appeal(current_user, c, form.grounds.data, form.file.data, on_behalf=True),
                "Appeal recorded.")


@bp.post("/relations/cases/<int:cid>/appeal/decide")
@org_required
def decide_appeal(cid):
    c = _case_or_404(cid)
    form = AppealDecisionForm(prefix="ad")
    form.new_outcome.choices = _opt(_outcomes(c), "—")
    if not form.validate_on_submit():
        _form_errors(form)
        return _back(c)
    return _run(c, lambda: svc.decide_appeal(current_user, _org(), c, form.result.data, form.reasons.data,
                                             form.new_outcome.data or None, signatory_name=form.signatory_name.data,
                                             signatory_title=form.signatory_title.data),
                "Appeal decided and the case closed.")


@bp.post("/relations/cases/<int:cid>/close")
@org_required
def close(cid):
    _csrf()
    c = _case_or_404(cid)
    return _run(c, lambda: svc.close(current_user, c, request.form.get("note")), "Case closed.")


@bp.post("/relations/cases/<int:cid>/withdraw")
@org_required
def withdraw(cid):
    _csrf()
    c = _case_or_404(cid)
    return _run(c, lambda: svc.withdraw(current_user, c, request.form.get("reason")), "Case withdrawn.")


@bp.get("/relations/warnings")
@permission_required("relations.manage")
def warnings():
    return render_template("relations/warnings.html", items=svc.live_warnings(current_user), today=date.today())


@bp.get("/relations/reports")
@permission_required("relations.manage")
def reports():
    year = request.args.get("year", type=int) or date.today().year
    return render_template("relations/reports.html", r=svc.report(current_user, year), year=year)


@bp.get("/relations/reports/<int:year>.csv")
@permission_required("relations.manage")
def report_csv(year):
    return Response(svc.report_csv(current_user, year), mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="employee-relations-{year}.csv"', "Cache-Control": "no-store"})


# ================================================================ letters & files (both sides)
def _event_for(cid, eid):
    c = get_scoped_or_404(ERCase, cid)
    e = get_scoped_or_404(CaseEvent, eid)
    if e.case_id != c.id:
        abort(404)
    if svc.can_view(current_user, c):
        return c, e, False
    if svc.is_subject(current_user, c) and e.shared:
        return c, e, True
    abort(404)


@bp.get("/relations/cases/<int:cid>/events/<int:eid>/letter")
@org_required
def letter(cid, eid):
    c, e, own = _event_for(cid, eid)
    if not e.letter:
        abort(404)
    resp = Response(render_template("relations/letter.html", c=c, e=e, d=e.letter, org=_org(), own=own))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.get("/relations/cases/<int:cid>/events/<int:eid>/file")
@org_required
def event_file(cid, eid):
    c, e, own = _event_for(cid, eid)
    if e.file is None:
        abort(404)
    return send_stored(e.file, request.args.get("inline") == "1")


# ================================================================ self-service
@bp.get("/me/cases")
@permission_required("relations.self")
def my_cases():
    emp = svc.employee_of(current_user)
    if emp is None:
        return render_template("ess/not_linked.html")
    return render_template("relations/my_cases.html", items=svc.my_cases(emp), team=svc.supervised_by(current_user))


@bp.route("/me/cases/grievance", methods=["GET", "POST"])
@permission_required("relations.self")
def raise_grievance():
    emp = svc.employee_of(current_user)
    if emp is None:
        return render_template("ess/not_linked.html")
    form = GrievanceForm()
    others = _current_employees(exclude={emp.id})
    form.respondent_id.choices = _emp_choices(others, "No one in particular")
    if form.validate_on_submit():
        resp = next((e for e in others if str(e.id) == form.respondent_id.data), None)
        try:
            c = svc.open_case(current_user, _org(), "grievance", emp, {
                "category": form.category.data, "title": form.title.data, "summary": form.summary.data,
                "desired_outcome": form.desired_outcome.data, "incident_date": form.incident_date.data},
                respondent=resp, source="employee")
            flash(f"Your grievance has been sent to HR in confidence. Reference {c.reference}.", "success")
            return redirect(url_for("relations.my_case", cid=c.id))
        except svc.RelationsError as e:
            db.session.rollback()
            _err(form, e)
    return render_template("relations/grievance_form.html", form=form)


@bp.route("/me/cases/report", methods=["GET", "POST"])
@permission_required("relations.self")
def report_incident():
    team = svc.supervised_by(current_user)
    if not team:
        abort(403)
    form = IncidentForm()
    form.employee_id.choices = _emp_choices(team)
    if form.validate_on_submit():
        emp = next((e for e in team if str(e.id) == form.employee_id.data), None)
        try:
            c = svc.open_case(current_user, _org(), "disciplinary", emp, {
                "category": form.category.data, "severity": form.severity.data, "title": form.title.data,
                "summary": form.summary.data, "incident_date": form.incident_date.data}, source="manager")
            flash(f"Reported to HR in confidence ({c.reference}). HR will decide on next steps.", "success")
            return redirect(url_for("relations.my_cases"))
        except svc.RelationsError as e:
            db.session.rollback()
            _err(form, e)
    return render_template("relations/incident_form.html", form=form)


def _my_case_or_404(cid):
    c = get_scoped_or_404(ERCase, cid)
    if not svc.is_subject(current_user, c):
        abort(404)
    return c


@bp.get("/me/cases/<int:cid>")
@permission_required("relations.self")
def my_case(cid):
    c = _my_case_or_404(cid)
    events = [e for e in c.events if e.shared]
    return render_template("relations/my_case.html", c=c, events=events, today=date.today(),
                           response_form=ResponseForm(prefix="resp"), appeal_form=AppealForm(prefix="app"))


@bp.post("/me/cases/<int:cid>/respond")
@permission_required("relations.self")
def my_respond(cid):
    c = _my_case_or_404(cid)
    form = ResponseForm(CombinedMultiDict((request.files, request.form)), prefix="resp")
    if form.validate_on_submit():
        try:
            svc.respond(current_user, c, form.body.data, form.file.data)
            flash("Your response has been sent to HR.", "success")
        except svc.RelationsError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        _form_errors(form)
    return redirect(url_for("relations.my_case", cid=c.id))


@bp.post("/me/cases/<int:cid>/appeal")
@permission_required("relations.self")
def my_appeal(cid):
    c = _my_case_or_404(cid)
    form = AppealForm(CombinedMultiDict((request.files, request.form)), prefix="app")
    if form.validate_on_submit():
        try:
            svc.appeal(current_user, c, form.grounds.data, form.file.data)
            flash("Your appeal has been lodged. Someone who wasn't involved in the decision will hear it.", "success")
        except svc.RelationsError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        _form_errors(form)
    return redirect(url_for("relations.my_case", cid=c.id))


@bp.post("/me/cases/<int:cid>/acknowledge")
@permission_required("relations.self")
def my_acknowledge(cid):
    _csrf()
    c = _my_case_or_404(cid)
    try:
        svc.acknowledge(current_user, c)
        flash("Thank you — receipt acknowledged.", "success")
    except svc.RelationsError as e:
        flash(str(e), "danger")
    return redirect(url_for("relations.my_case", cid=c.id))


@bp.post("/me/cases/<int:cid>/withdraw")
@permission_required("relations.self")
def my_withdraw(cid):
    _csrf()
    c = _my_case_or_404(cid)
    try:
        svc.withdraw(current_user, c, request.form.get("reason"))
        flash("Your grievance has been withdrawn.", "success")
    except svc.RelationsError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(url_for("relations.my_case", cid=c.id))
