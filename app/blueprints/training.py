"""Training & development (Stage 12): /app/training."""
from datetime import date

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from werkzeug.datastructures import CombinedMultiDict

from app.extensions import db
from app.forms import (CertificateForm, EmptyForm, NominateForm, ProgrammeForm, ProviderForm, SessionForm, SkillForm,
                       _opt, opts)
from app.models import (Certificate, DevelopmentAction, Employee, Nomination, TrainingProgramme, TrainingProvider,
                        TrainingSession)
from app.models.employee import CURRENT_STATUSES
from app.models.training import RESULTS, SKILL_LEVELS
from app.blueprints.ess import send_stored
from app.security.decorators import org_required, permission_required
from app.services import training as svc
from app.tenancy import get_scoped_or_404

bp = Blueprint("training", __name__, url_prefix="/app/training")

NOM_TONES = {"pending": "warning", "approved": "success", "waitlisted": "info", "rejected": "danger",
             "withdrawn": "neutral", "completed": "success", "did_not_attend": "danger"}
CERT_TONES = {"valid": "success", "expiring": "warning", "expired": "danger"}


@bp.app_context_processor
def _ctx():
    def training_enabled():
        org = current_user.organization if current_user.is_authenticated else None
        return svc.plan_allows(org)

    def training_pending():
        if not current_user.is_authenticated or current_user.organization_id is None:
            return 0
        if not svc.plan_allows(current_user.organization):
            return 0
        return len(svc.pending_for(current_user))
    return {"training_enabled": training_enabled, "training_pending": training_pending, "nom_tones": NOM_TONES,
            "cert_tones": CERT_TONES, "cert_state": svc.cert_state, "result_labels": dict(RESULTS),
            "skill_levels": SKILL_LEVELS}


@bp.before_request
def _plan_gate():
    if not current_user.is_authenticated or current_user.organization_id is None:
        return None
    if not svc.plan_allows(current_user.organization):
        return render_template("training/upgrade.html"), 402
    return None


def _org():
    return current_user.organization


def _err(form, e):
    f = getattr(form, e.field, None) if (form is not None and e.field) else None
    if f is not None:
        f.errors = list(f.errors) + [str(e)]
    else:
        flash(str(e), "danger")


def _csrf():
    if not EmptyForm().validate_on_submit():
        abort(400)


def _employees():
    return db.session.scalars(select(Employee).where(Employee.employment_status.in_(CURRENT_STATUSES))
                              .order_by(Employee.first_name, Employee.last_name)).all()


# ---------------------------------------------------------------- overview & self-service
@bp.get("/")
@org_required
def index():
    if not current_user.has_permission("training.manage"):
        return redirect(url_for("training.me"))
    return render_template("training/index.html", o=svc.overview(), year=date.today().year, seats=svc.seats_left)


@bp.get("/me")
@permission_required("training.self")
def me():
    emp = svc.employee_of(current_user)
    if emp is None:
        return render_template("ess/not_linked.html")
    noms, certs, skills = svc.history(emp)
    mine = {n.session_id for n in noms if n.status in svc.ACTIVE_NOMINATIONS + ("completed",)}
    open_sessions = [s for s in svc.upcoming_sessions(only_open=True) if s.id not in mine][:6]
    return render_template("training/me.html", employee=emp, noms=noms, certs=certs, skills=skills,
                           open_sessions=open_sessions, cert_form=CertificateForm(prefix="cert"), seats=svc.seats_left)


@bp.get("/calendar")
@org_required
def calendar():
    if not current_user.has_any_permission("training.self", "training.manage"):
        abort(403)
    sessions = svc.upcoming_sessions()
    months = {}
    for s in sessions:
        months.setdefault(s.start_date.replace(day=1), []).append(s)
    emp = svc.employee_of(current_user)
    mine = {}
    if emp is not None:
        for n in db.session.scalars(select(Nomination).where(Nomination.employee_id == emp.id)):
            mine[n.session_id] = n
    dev = None
    if request.args.get("development_action_id") and current_user.has_permission("training.manage"):
        dev = get_scoped_or_404(DevelopmentAction, request.args.get("development_action_id", type=int) or 0)
    return render_template("training/calendar.html", months=months, mine=mine, seats=svc.seats_left, dev=dev)


@bp.post("/sessions/<int:sid>/request")
@permission_required("training.self")
def request_place(sid):
    _csrf()
    s = get_scoped_or_404(TrainingSession, sid)
    emp = svc.employee_of(current_user)
    if emp is None:
        abort(403)
    try:
        svc.nominate(current_user, _org(), s, emp, source="self", reason=request.form.get("reason"))
        flash("Request sent to your manager for approval.", "success")
    except svc.TrainingError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(request.referrer or url_for("training.calendar"))


@bp.post("/nominations/<int:nid>/withdraw")
@org_required
def withdraw(nid):
    _csrf()
    n = get_scoped_or_404(Nomination, nid)
    try:
        svc.withdraw(current_user, n)
        flash("Withdrawn.", "success")
    except svc.TrainingError as e:
        flash(str(e), "danger")
    return redirect(request.referrer or url_for("training.me"))


@bp.post("/nominations/<int:nid>/evaluate")
@permission_required("training.self")
def evaluate(nid):
    _csrf()
    n = get_scoped_or_404(Nomination, nid)
    try:
        svc.evaluate(current_user, n, request.form.get("rating"), request.form.get("comment"))
        flash("Thank you for your feedback.", "success")
    except svc.TrainingError as e:
        flash(str(e), "danger")
    return redirect(url_for("training.me"))


@bp.post("/me/certificates")
@permission_required("training.self")
def my_certificate():
    emp = svc.employee_of(current_user)
    if emp is None:
        abort(403)
    form = CertificateForm(CombinedMultiDict((request.files, request.form)), prefix="cert")
    del form.employee_id
    if form.validate_on_submit():
        try:
            svc.add_certificate(current_user, emp, {f: getattr(form, f).data for f in
                                                    ("name", "issuer", "number", "issued_on", "expires_on")},
                                form.file.data, verified=False)
            flash("Certificate added. HR will verify it.", "success")
        except svc.TrainingError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        flash(next((e for f in form for e in f.errors), "Check the certificate details."), "danger")
    return redirect(url_for("training.me") + "#certificates")


# ---------------------------------------------------------------- approvals
@bp.get("/approvals")
@org_required
def approvals():
    items = svc.pending_for(current_user)
    if not current_user.has_any_permission("training.self", "training.manage"):
        abort(403)
    return render_template("training/approvals.html", items=items, seats=svc.seats_left)


@bp.post("/nominations/<int:nid>/<any(approve, reject):action>")
@org_required
def decide(nid, action):
    _csrf()
    n = get_scoped_or_404(Nomination, nid)
    try:
        svc.decide(current_user, n, action == "approve", request.form.get("note"))
        flash({"approved": "Approved — place confirmed.", "waitlisted": "Approved — the session is full, so they're "
               "on the waiting list.", "rejected": "Request declined."}[n.status], "success")
    except svc.TrainingError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(request.referrer or url_for("training.approvals"))


# ---------------------------------------------------------------- programmes
@bp.get("/programmes")
@permission_required("training.manage")
def programmes():
    items = db.session.scalars(select(TrainingProgramme).order_by(TrainingProgramme.status, TrainingProgramme.title)).all()
    return render_template("training/programmes.html", items=items)


def _programme_form(p=None):
    form = ProgrammeForm(obj=p)
    provs = db.session.scalars(select(TrainingProvider).where(TrainingProvider.status == "active")
                               .order_by(TrainingProvider.name))
    form.provider_id.choices = _opt(((x.id, x.name) for x in provs), "—")
    if request.method == "GET" and p is not None:
        form.provider_id.data = str(p.provider_id or "")
        form.skills.data = ", ".join(p.skills or [])
    original = p
    if form.validate_on_submit():
        new = p is None
        p = p or TrainingProgramme()
        for f in ("title", "category", "delivery", "description", "duration_hours", "cost_per_participant",
                  "issues_certificate", "certificate_valid_months", "mandatory"):
            setattr(p, f, getattr(form, f).data)
        p.code = form.code.data.strip().upper()
        p.provider_id = int(form.provider_id.data) if form.provider_id.data else None
        p.skills = svc.parse_skills(form.skills.data)
        try:
            svc.save_programme(current_user, p, new=new)
            flash("Programme saved.", "success")
            return redirect(url_for("training.programme", pid=p.id))
        except IntegrityError:
            db.session.rollback()
            form.code.errors = list(form.code.errors) + ["That code is already used."]
    return render_template("training/programme_form.html", form=form, programme=original)


@bp.route("/programmes/new", methods=["GET", "POST"])
@permission_required("training.manage")
def new_programme():
    return _programme_form()


@bp.route("/programmes/<int:pid>/edit", methods=["GET", "POST"])
@permission_required("training.manage")
def edit_programme(pid):
    return _programme_form(get_scoped_or_404(TrainingProgramme, pid))


@bp.get("/programmes/<int:pid>")
@permission_required("training.manage")
def programme(pid):
    p = get_scoped_or_404(TrainingProgramme, pid)
    sessions = p.sessions.order_by(TrainingSession.start_date.desc()).all()
    ratings = [n.evaluation_rating for s in sessions for n in s.nominations if n.evaluation_rating]
    return render_template("training/programme.html", p=p, sessions=sessions,
                           rating=round(sum(ratings) / len(ratings), 1) if ratings else None, n_ratings=len(ratings))


@bp.post("/programmes/<int:pid>/<any(archive, restore):op>")
@permission_required("training.manage")
def programme_status(pid, op):
    _csrf()
    p = get_scoped_or_404(TrainingProgramme, pid)
    p.status = "archived" if op == "archive" else "active"
    db.session.commit()
    flash(f"Programme {'archived' if op == 'archive' else 'restored'}.", "success")
    return redirect(url_for("training.programme", pid=p.id))


# ---------------------------------------------------------------- providers
@bp.get("/providers")
@permission_required("training.manage")
def providers():
    items = db.session.scalars(select(TrainingProvider).order_by(TrainingProvider.name)).all()
    return render_template("training/providers.html", items=items)


def _provider_form(p=None):
    form = ProviderForm(obj=p)
    original = p
    if form.validate_on_submit():
        new = p is None
        p = p or TrainingProvider()
        form.populate_obj(p)
        if new:
            db.session.add(p)
        try:
            db.session.flush()
            from app.services import audit
            audit.record("training.provider_saved", target=p, target_label=p.name, details={"new": new})
            db.session.commit()
            flash("Provider saved.", "success")
            return redirect(url_for("training.providers"))
        except IntegrityError:
            db.session.rollback()
            form.name.errors = list(form.name.errors) + ["A provider with this name already exists."]
    return render_template("training/provider_form.html", form=form, provider=original)


@bp.route("/providers/new", methods=["GET", "POST"])
@permission_required("training.manage")
def new_provider():
    return _provider_form()


@bp.route("/providers/<int:pid>/edit", methods=["GET", "POST"])
@permission_required("training.manage")
def edit_provider(pid):
    return _provider_form(get_scoped_or_404(TrainingProvider, pid))


# ---------------------------------------------------------------- sessions
def _session_form(s=None):
    form = SessionForm(obj=s)
    progs = db.session.scalars(select(TrainingProgramme).where(TrainingProgramme.status == "active")
                               .order_by(TrainingProgramme.title))
    form.programme_id.choices = _opt(((p.id, f"{p.title} ({p.code})") for p in progs), "Choose…")
    if request.method == "GET":
        if s is not None:
            form.programme_id.data = str(s.programme_id)
        elif request.args.get("programme_id"):
            form.programme_id.data = request.args["programme_id"]
    original = s
    if form.validate_on_submit():
        new = s is None
        s = s or TrainingSession()
        for f in ("start_date", "end_date", "venue", "trainer", "capacity", "fixed_cost", "open_for_requests", "notes"):
            setattr(s, f, getattr(form, f).data)
        s.programme_id = int(form.programme_id.data)
        s.programme = db.session.get(TrainingProgramme, s.programme_id)
        try:
            svc.save_session(current_user, s, new=new)
            flash("Session saved.", "success")
            return redirect(url_for("training.session", sid=s.id))
        except svc.TrainingError as e:
            db.session.rollback()
            _err(form, e)
    return render_template("training/session_form.html", form=form, s=original)


@bp.route("/sessions/new", methods=["GET", "POST"])
@permission_required("training.manage")
def new_session():
    return _session_form()


@bp.route("/sessions/<int:sid>/edit", methods=["GET", "POST"])
@permission_required("training.manage")
def edit_session(sid):
    return _session_form(get_scoped_or_404(TrainingSession, sid))


@bp.route("/sessions/<int:sid>", methods=["GET", "POST"])
@org_required
def session(sid):
    s = get_scoped_or_404(TrainingSession, sid)
    manage = current_user.has_permission("training.manage")
    me = svc.employee_of(current_user)
    noms = s.nominations.order_by(Nomination.created_at).all()
    # Line managers may nominate their own team members and see the roster for them.
    team_ids = set()
    if me is not None:
        team_ids = {e.id for e in db.session.scalars(select(Employee).where(Employee.supervisor_id == me.id))}
    if not (manage or team_ids or current_user.has_permission("training.self")):
        abort(403)
    form = NominateForm()
    pool = _employees() if manage else [e for e in _employees() if e.id in team_ids]
    taken = {n.employee_id for n in noms if n.status in svc.ACTIVE_NOMINATIONS + ("completed",)}
    form.employees.choices = opts((e.id, f"{e.full_name} · {e.employee_number}") for e in pool if e.id not in taken)
    if request.method == "POST":
        if not (manage or team_ids):
            abort(403)
        if form.validate_on_submit():
            added, errors = 0, []
            ids = {int(x) for x in form.employees.data}
            dev = None
            if request.form.get("development_action_id"):
                dev = get_scoped_or_404(DevelopmentAction, int(request.form["development_action_id"]))
            for e in pool:
                if e.id in ids:
                    try:
                        src = "development_plan" if dev else ("hr" if manage else "manager")
                        svc.nominate(current_user, _org(), s, e, source=src, reason=form.reason.data,
                                     development_action=dev if dev and dev.appraisal.employee_id == e.id else None)
                        added += 1
                    except svc.TrainingError as ex:
                        db.session.rollback()
                        errors.append(str(ex))
            if added:
                flash(f"{added} nomination{'s' if added != 1 else ''} added.", "success")
            for msg in errors[:3]:
                flash(msg, "danger")
            return redirect(url_for("training.session", sid=s.id))
    visible = noms if manage else [n for n in noms if n.employee_id in team_ids or (me and n.employee_id == me.id)]
    dev_id = None
    if manage and request.args.get("development_action_id", type=int):
        dev = get_scoped_or_404(DevelopmentAction, request.args.get("development_action_id", type=int))
        dev_id = dev.id
        form.employees.data = [str(dev.appraisal.employee_id)]
    return render_template("training/session.html", s=s, noms=visible, manage=manage, form=form,
                           can_nominate=(manage or bool(team_ids)) and s.status == "planned",
                           confirmed=svc.confirmed_count(s), seats=svc.seats_left(s),
                           evaluation=svc.evaluation_summary(s) if manage else None, dev_id=dev_id,
                           today=date.today(), results=RESULTS,
                           mine=next((n for n in noms if me and n.employee_id == me.id), None))


@bp.post("/sessions/<int:sid>/complete")
@permission_required("training.manage")
def complete(sid):
    _csrf()
    s = get_scoped_or_404(TrainingSession, sid)
    records = {}
    for n in s.nominations.filter(Nomination.status == "approved"):
        records[n.id] = {"attendance": request.form.get(f"att-{n.id}"), "result": request.form.get(f"res-{n.id}"),
                         "score": request.form.get(f"score-{n.id}")}
    try:
        issued = svc.complete_session(current_user, _org(), s, records)
        flash("Session completed." + (f" {issued} certificate{'s' if issued != 1 else ''} issued." if issued else ""),
              "success")
    except svc.TrainingError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(url_for("training.session", sid=s.id))


@bp.post("/sessions/<int:sid>/cancel")
@permission_required("training.manage")
def cancel(sid):
    _csrf()
    s = get_scoped_or_404(TrainingSession, sid)
    try:
        svc.cancel_session(current_user, s, request.form.get("reason"))
        flash("Session cancelled and participants notified.", "success")
    except svc.TrainingError as e:
        flash(str(e), "danger")
    return redirect(url_for("training.session", sid=s.id))


# ---------------------------------------------------------------- certificates & skills
@bp.route("/certificates", methods=["GET", "POST"])
@permission_required("training.manage")
def certificates():
    form = CertificateForm(CombinedMultiDict((request.files, request.form)) if request.method == "POST" else None,
                           prefix="cert")
    emps = _employees()
    form.employee_id.choices = _opt(((e.id, f"{e.full_name} · {e.employee_number}") for e in emps), "Choose…")
    if form.validate_on_submit():
        e = next((x for x in emps if str(x.id) == form.employee_id.data), None)
        if e is None:
            form.employee_id.errors = list(form.employee_id.errors) + ["Choose an employee."]
        else:
            try:
                svc.add_certificate(current_user, e, {f: getattr(form, f).data for f in
                                                      ("name", "issuer", "number", "issued_on", "expires_on")},
                                    form.file.data, verified=True)
                flash("Certificate recorded.", "success")
                return redirect(url_for("training.certificates"))
            except svc.TrainingError as ex:
                db.session.rollback()
                _err(form, ex)
    show = request.args.get("show", "all")
    stmt = select(Certificate).join(Employee).where(Employee.employment_status.in_(CURRENT_STATUSES))
    items = db.session.scalars(stmt.order_by(Certificate.expires_on.is_(None), Certificate.expires_on,
                                             Certificate.issued_on.desc())).all()
    if show == "expiring":
        items = [c for c in items if svc.cert_state(c) in ("expiring", "expired")]
    elif show == "unverified":
        items = [c for c in items if not c.verified]
    return render_template("training/certificates.html", items=items, form=form, show=show)


@bp.post("/certificates/<int:cid>/verify")
@permission_required("training.manage")
def verify(cid):
    _csrf()
    svc.verify_certificate(current_user, get_scoped_or_404(Certificate, cid))
    flash("Certificate verified.", "success")
    return redirect(request.referrer or url_for("training.certificates"))


@bp.get("/certificates/<int:cid>/file")
@org_required
def certificate_file(cid):
    c = get_scoped_or_404(Certificate, cid)
    me = svc.employee_of(current_user)
    if not (current_user.has_permission("training.manage") or (me and me.id == c.employee_id)) or c.file is None:
        abort(404)
    return send_stored(c.file, request.args.get("inline") == "1")


@bp.route("/skills", methods=["GET", "POST"])
@permission_required("training.manage")
def skills():
    form = SkillForm()
    emps = _employees()
    form.employee_id.choices = _opt(((e.id, f"{e.full_name} · {e.employee_number}") for e in emps), "Choose…")
    if form.validate_on_submit():
        e = next((x for x in emps if str(x.id) == form.employee_id.data), None)
        if e is None:
            abort(404)
        try:
            svc.set_skill(current_user, e, form.skill.data, form.level.data, form.note.data)
            flash("Skill saved.", "success")
            return redirect(url_for("training.skills", q=form.skill.data))
        except svc.TrainingError as ex:
            db.session.rollback()
            _err(form, ex)
    q = (request.args.get("q") or "").strip()
    try:
        min_level = int(request.args.get("level") or 1)
    except ValueError:
        min_level = 1
    return render_template("training/skills.html", form=form, rows=svc.skill_search(q, min_level), q=q,
                           min_level=min_level, catalogue=svc.skill_catalogue())


@bp.get("/reports")
@permission_required("training.manage")
def reports():
    year = request.args.get("year", type=int) or date.today().year
    return render_template("training/reports.html", r=svc.cost_report(year), year=year)


@bp.get("/reports/<int:year>.csv")
@permission_required("training.manage")
def report_csv(year):
    return Response(svc.cost_csv(year), mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="training-costs-{year}.csv"', "Cache-Control": "no-store"})
