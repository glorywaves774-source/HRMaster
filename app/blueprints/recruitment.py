"""Recruitment (Stage 10): /app/recruitment."""
from datetime import date, timedelta

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import select
from werkzeug.datastructures import CombinedMultiDict

from app.extensions import db
from app.forms import (AddApplicantForm, EmptyForm, InterviewForm, NoteForm, OfferForm, ScoreForm, StageForm,
                       VacancyForm, _opt, opts)
from app.models import Application, Candidate, Department, Interview, Offer, Position, User, Vacancy
from app.models.recruitment import (ACTIVE_STAGES, DEFAULT_CRITERIA, RECOMMENDATIONS, REJECTION_REASONS, SOURCES,
                                    STAGE_LABELS, STAGES, VACANCY_STATUSES)
from app.blueprints.ess import send_stored
from app.security.decorators import org_required, permission_required
from app.services import recruitment as svc
from app.tenancy import get_scoped_or_404

bp = Blueprint("recruitment", __name__, url_prefix="/app/recruitment")

VAC_TONES = {"draft": "neutral", "open": "success", "closed": "warning", "filled": "info", "cancelled": "danger"}
STAGE_TONES = {"applied": "neutral", "screening": "info", "interview": "info", "offer": "warning", "hired": "success",
               "rejected": "danger", "withdrawn": "neutral"}
OFFER_TONES = {"draft": "neutral", "issued": "warning", "accepted": "success", "declined": "danger",
               "withdrawn": "neutral", "expired": "neutral"}


@bp.app_context_processor
def _ctx():
    def recruitment_enabled():
        org = current_user.organization if current_user.is_authenticated else None
        return svc.plan_allows(org)

    def interviews_to_score():
        if not current_user.is_authenticated or current_user.organization_id is None:
            return 0
        if not svc.plan_allows(current_user.organization):
            return 0
        return len(svc.awaiting_my_score(current_user))
    def show_recruitment_nav():
        if not current_user.is_authenticated or current_user.organization_id is None:
            return False
        if not svc.plan_allows(current_user.organization):
            return False
        return current_user.has_permission("recruitment.manage") or bool(svc.my_interviews(current_user, False))
    return {"show_recruitment_nav": show_recruitment_nav, "vac_tones": VAC_TONES, "stage_tones": STAGE_TONES, "stage_labels": STAGE_LABELS,
            "offer_tones": OFFER_TONES, "recruitment_enabled": recruitment_enabled,
            "interviews_to_score": interviews_to_score, "rejection_labels": dict(REJECTION_REASONS),
            "source_labels": dict(SOURCES), "recommendation_labels": dict(RECOMMENDATIONS)}


@bp.before_request
def _plan_gate():
    if not current_user.is_authenticated or current_user.organization_id is None:
        return None
    if not svc.plan_allows(current_user.organization):
        return render_template("recruitment/upgrade.html"), 402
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


def _application(app_id):
    app = get_scoped_or_404(Application, app_id)
    if not svc.can_view_application(current_user, app):
        abort(404)
    return app


# ---------------------------------------------------------------- vacancies
@bp.get("/")
@permission_required("recruitment.manage")
def index():
    status = request.args.get("status", "active")
    stmt = select(Vacancy)
    if status == "active":
        stmt = stmt.where(Vacancy.status.in_(("draft", "open", "closed")))
    elif status in dict(VACANCY_STATUSES):
        stmt = stmt.where(Vacancy.status == status)
    vacancies = db.session.scalars(stmt.order_by(Vacancy.created_at.desc())).all()
    counts = svc.stage_counts([v.id for v in vacancies])
    active_total = sum(n for c in counts.values() for s, n in c.items() if s in ACTIVE_STAGES)
    upcoming = db.session.scalars(select(Interview).where(Interview.status == "scheduled")
                                  .order_by(Interview.scheduled_at).limit(6)).all()
    return render_template("recruitment/index.html", vacancies=vacancies, counts=counts, status=status,
                           statuses=VACANCY_STATUSES, active_total=active_total, upcoming=upcoming,
                           careers_url=url_for("careers.index", org_slug=_org().slug, _external=True))


def _vacancy_form(v=None):
    form = VacancyForm(obj=v)
    positions = db.session.scalars(select(Position).where(Position.status == "active").order_by(Position.title))
    form.position_id.choices = _opt(((p.id, p.label) for p in positions), "No linked position")
    depts = db.session.scalars(select(Department).where(Department.status == "active").order_by(Department.name))
    form.department_id.choices = _opt(((d.id, d.name) for d in depts), "—")
    managers = db.session.scalars(select(User).where(User.active.is_(True)).order_by(User.full_name))
    form.hiring_manager_id.choices = _opt(((u.id, u.full_name) for u in managers), "None")
    if request.method == "GET":
        if v is not None:
            form.position_id.data = str(v.position_id or "")
            form.department_id.data = str(v.department_id or "")
            form.hiring_manager_id.data = str(v.hiring_manager_id or "")
            form.criteria.data = "\n".join(v.criteria or [])
        else:
            form.criteria.data = "\n".join(DEFAULT_CRITERIA)
            form.location.data = _org().address.split(",")[-1].strip() if _org().address else None
    if form.validate_on_submit():
        new = v is None
        v = v or Vacancy(organization_id=_org().id)
        for f in ("title", "employment_type", "location", "openings", "description", "requirements", "salary_min",
                  "salary_max", "show_salary", "closing_date", "is_public"):
            setattr(v, f, getattr(form, f).data)
        v.title = v.title.strip()
        v.position_id = int(form.position_id.data) if form.position_id.data else None
        v.department_id = int(form.department_id.data) if form.department_id.data else None
        v.hiring_manager_id = int(form.hiring_manager_id.data) if form.hiring_manager_id.data else None
        crit = [c.strip()[:60] for c in (form.criteria.data or "").splitlines() if c.strip()]
        v.criteria = list(dict.fromkeys(crit))[:10] or list(DEFAULT_CRITERIA)
        if v.position_id:
            v.position = db.session.get(Position, v.position_id)
        try:
            svc.save_vacancy(current_user, v, new=new)
            if request.form.get("publish") and v.status == "draft":
                svc.set_status(current_user, v, "open")
                flash("Vacancy published. It is now on your careers page." if v.is_public
                      else "Vacancy opened (not listed publicly).", "success")
            else:
                flash("Vacancy saved.", "success")
            return redirect(url_for("recruitment.vacancy", vacancy_id=v.id))
        except svc.RecruitmentError as e:
            db.session.rollback()
            _err(form, e)
    return render_template("recruitment/vacancy_form.html", form=form, vacancy=v)


@bp.route("/vacancies/new", methods=["GET", "POST"])
@permission_required("recruitment.manage")
def new_vacancy():
    return _vacancy_form()


@bp.route("/vacancies/<int:vacancy_id>/edit", methods=["GET", "POST"])
@permission_required("recruitment.manage")
def edit_vacancy(vacancy_id):
    return _vacancy_form(get_scoped_or_404(Vacancy, vacancy_id))


@bp.get("/vacancies/<int:vacancy_id>")
@org_required
def vacancy(vacancy_id):
    v = get_scoped_or_404(Vacancy, vacancy_id)
    if not (current_user.has_permission("recruitment.manage") or v.hiring_manager_id == current_user.id):
        abort(404)
    apps = v.applications.order_by(Application.created_at).all()
    view = request.args.get("view", "board")
    board = {s: [] for s, _ in STAGES}
    for a in apps:
        board[a.stage].append(a)
    summaries = {a.id: svc.score_summary(a) for a in apps}
    return render_template("recruitment/vacancy.html", vacancy=v, apps=apps, board=board, view=view,
                           summaries=summaries, note=svc.establishment_note(v), stages=STAGES,
                           public_url=url_for("careers.job", org_slug=_org().slug, slug=v.slug, _external=True))


@bp.post("/vacancies/<int:vacancy_id>/<any(open, closed, cancelled):status>")
@permission_required("recruitment.manage")
def vacancy_status(vacancy_id, status):
    _csrf()
    v = get_scoped_or_404(Vacancy, vacancy_id)
    try:
        svc.set_status(current_user, v, status)
        flash({"open": "Vacancy is open for applications.", "closed": "Vacancy closed to new applications.",
               "cancelled": "Vacancy cancelled."}[status], "success")
    except svc.RecruitmentError as e:
        flash(str(e), "danger")
    return redirect(url_for("recruitment.vacancy", vacancy_id=v.id))


@bp.route("/vacancies/<int:vacancy_id>/applicants/new", methods=["GET", "POST"])
@permission_required("recruitment.manage")
def add_applicant(vacancy_id):
    v = get_scoped_or_404(Vacancy, vacancy_id)
    form = AddApplicantForm(CombinedMultiDict((request.files, request.form)) if request.method == "POST" else None)
    if form.validate_on_submit():
        try:
            app = svc.add_application(current_user, _org(), v, request.form, form.cv.data, form.source.data)
            flash(f"{app.candidate.full_name} added to {v.title}.", "success")
            return redirect(url_for("recruitment.application", app_id=app.id))
        except svc.RecruitmentError as e:
            db.session.rollback()
            _err(form, e)
    return render_template("recruitment/add_applicant.html", form=form, vacancy=v)


# ---------------------------------------------------------------- applications
@bp.route("/applications/<int:app_id>", methods=["GET", "POST"])
@org_required
def application(app_id):
    app = _application(app_id)
    manage = svc.can_manage_application(current_user, app)
    stage_form = StageForm(prefix="stage")
    stage_form.stage.choices = opts((s, STAGE_LABELS[s]) for s in svc.MANUAL_TARGETS if s != app.stage)
    note_form = NoteForm(prefix="note")
    iv_form = InterviewForm(prefix="iv")
    users = db.session.scalars(select(User).where(User.active.is_(True)).order_by(User.full_name)).all()
    iv_form.panel.choices = opts((u.id, u.full_name) for u in users)
    if request.method == "GET":
        iv_form.panel.data = [str(current_user.id)]
        nxt = {"applied": "screening", "screening": "interview", "interview": "offer"}.get(app.stage)
        if nxt:
            stage_form.stage.data = nxt
    which = request.form.get("which")
    if request.method == "POST":
        try:
            if which == "stage" and manage and stage_form.validate_on_submit():
                svc.move_stage(current_user, app, stage_form.stage.data, stage_form.note.data,
                               stage_form.reason.data or None)
                flash(f"Moved to {STAGE_LABELS[app.stage]}.", "success")
                return redirect(url_for("recruitment.application", app_id=app.id))
            if which == "note" and note_form.validate_on_submit():
                svc.add_note(current_user, app, note_form.note.data)
                flash("Note added.", "success")
                return redirect(url_for("recruitment.application", app_id=app.id))
            if which == "interview" and manage and iv_form.validate_on_submit():
                svc.schedule_interview(current_user, _org(), app, title=iv_form.title.data,
                                       local_dt=iv_form.scheduled_at.data, duration=iv_form.duration_minutes.data,
                                       mode=iv_form.mode.data, location=iv_form.location.data,
                                       panel_ids=[int(x) for x in iv_form.panel.data])
                flash("Interview scheduled and the panel notified.", "success")
                return redirect(url_for("recruitment.application", app_id=app.id))
            if which not in ("stage", "note", "interview") or (which in ("stage", "interview") and not manage):
                abort(403)
        except svc.RecruitmentError as e:
            db.session.rollback()
            _err({"stage": stage_form, "note": note_form, "interview": iv_form}.get(which), e)
    others = [a for a in app.candidate.applications if a.id != app.id]
    return render_template("recruitment/application.html", app=app, manage=manage, stage_form=stage_form,
                           note_form=note_form, iv_form=iv_form, summary=svc.score_summary(app), others=others,
                           open_form=which)


@bp.get("/applications/<int:app_id>/cv")
@org_required
def cv(app_id):
    app = _application(app_id)
    f = app.cv_file or app.candidate.cv_file
    if f is None:
        abort(404)
    return send_stored(f, request.args.get("inline") == "1")


# ---------------------------------------------------------------- interviews
@bp.route("/interviews/<int:interview_id>", methods=["GET", "POST"])
@org_required
def interview(interview_id):
    iv = get_scoped_or_404(Interview, interview_id)
    app = iv.application
    if not svc.can_view_application(current_user, app):
        abort(404)
    panelist = svc.is_panelist(current_user, iv)
    mine = svc.my_score(current_user, iv)
    form = ScoreForm(obj=mine)
    criteria = app.vacancy.criteria or []
    ratings = dict(mine.ratings) if mine else {}
    if request.method == "POST":
        ratings = {c: request.form.get(f"r{i}") for i, c in enumerate(criteria)}
        if form.validate_on_submit():
            try:
                svc.submit_score(current_user, iv, ratings, form.recommendation.data, form.comments.data)
                flash("Thank you — your score is saved.", "success")
                return redirect(url_for("recruitment.interview", interview_id=iv.id))
            except svc.RecruitmentError as e:
                db.session.rollback()
                _err(form, e)
    # Independent scoring: panelists see others' scores only after submitting their own.
    can_see_all = current_user.has_permission("recruitment.manage") and not (panelist and mine is None)
    visible = iv.scores if (can_see_all or mine is not None) else []
    return render_template("recruitment/interview.html", iv=iv, app=app, form=form, panelist=panelist, mine=mine,
                           criteria=criteria, ratings=ratings, visible=visible,
                           manage=svc.can_manage_application(current_user, app))


@bp.post("/interviews/<int:interview_id>/cancel")
@org_required
def cancel_interview(interview_id):
    _csrf()
    iv = get_scoped_or_404(Interview, interview_id)
    if not svc.can_view_application(current_user, iv.application):
        abort(404)
    try:
        svc.cancel_interview(current_user, iv)
        flash("Interview cancelled.", "success")
    except svc.RecruitmentError as e:
        flash(str(e), "danger")
    return redirect(url_for("recruitment.application", app_id=iv.application_id))


@bp.get("/interviews")
@org_required
def my_interviews():
    upcoming = svc.my_interviews(current_user)
    to_score = svc.awaiting_my_score(current_user)
    return render_template("recruitment/my_interviews.html", upcoming=[i for i in upcoming if i not in to_score],
                           to_score=to_score)


# ---------------------------------------------------------------- offers
@bp.route("/applications/<int:app_id>/offer", methods=["GET", "POST"])
@org_required
def offer(app_id):
    app = _application(app_id)
    if not svc.can_manage_application(current_user, app):
        abort(403)
    o = app.offer
    if o is not None and o.status not in ("draft", "withdrawn", "expired"):
        return redirect(url_for("recruitment.application", app_id=app.id) + "#offer")
    form = OfferForm(obj=o if o is not None and o.status == "draft" else None)
    positions = db.session.scalars(select(Position).where(Position.status == "active").order_by(Position.title))
    form.position_id.choices = _opt(((p.id, p.label) for p in positions), "—")
    depts = db.session.scalars(select(Department).where(Department.status == "active").order_by(Department.name))
    form.department_id.choices = _opt(((d.id, d.name) for d in depts), "—")
    v = app.vacancy
    if request.method == "GET":
        form.position_id.data = str((o.position_id if o else v.position_id) or "")
        form.department_id.data = str((o.department_id if o else v.department_id) or "")
        if o is None or o.status != "draft":
            form.employment_type.data = v.employment_type
            form.start_date.data = date.today() + timedelta(days=30)
            form.expires_on.data = date.today() + timedelta(days=7)
            form.basic_salary.data = str(v.salary_max or v.salary_min or "") or None
            form.signatory_name.data = current_user.full_name
            form.signatory_title.data = "Human Resource Manager"
    if form.validate_on_submit():
        try:
            o = svc.save_offer(current_user, _org(), app, {
                "position_id": int(form.position_id.data) if form.position_id.data else None,
                "department_id": int(form.department_id.data) if form.department_id.data else None,
                "employment_type": form.employment_type.data, "start_date": form.start_date.data,
                "expires_on": form.expires_on.data, "basic_salary": form.basic_salary.data,
                "probation_months": form.probation_months.data, "extra_terms": form.extra_terms.data,
                "signatory_name": form.signatory_name.data, "signatory_title": form.signatory_title.data})
            flash("Offer saved as a draft. Preview it, then issue it.", "success")
            return redirect(url_for("recruitment.application", app_id=app.id) + "#offer")
        except svc.RecruitmentError as e:
            db.session.rollback()
            _err(form, e)
    return render_template("recruitment/offer_form.html", form=form, app=app, offer=o)


def _offer(offer_id):
    o = get_scoped_or_404(Offer, offer_id)
    if not svc.can_manage_application(current_user, o.application):
        abort(404)
    return o


@bp.get("/offers/<int:offer_id>/letter")
@org_required
def offer_letter(offer_id):
    o = _offer(offer_id)
    data = o.letter or (svc.offer_letter_data(o, _org()) if o.status == "draft" else None)
    if data is None:
        abort(404)
    return render_template("recruitment/offer_letter.html", data=data, offer=o, org=_org(),
                           draft=o.status == "draft", public=False)


@bp.post("/offers/<int:offer_id>/issue")
@org_required
def issue_offer(offer_id):
    _csrf()
    o = _offer(offer_id)
    try:
        token = svc.issue_offer(current_user, _org(), o)
    except svc.RecruitmentError as e:
        flash(str(e), "danger")
        return redirect(url_for("recruitment.application", app_id=o.application_id))
    link = url_for("careers.offer", org_slug=_org().slug, token=token, _external=True)
    return render_template("recruitment/offer_link.html", offer=o, link=link)


@bp.post("/offers/<int:offer_id>/link")
@org_required
def offer_link(offer_id):
    _csrf()
    o = _offer(offer_id)
    try:
        token = svc.new_offer_link(current_user, o)
    except svc.RecruitmentError as e:
        flash(str(e), "danger")
        return redirect(url_for("recruitment.application", app_id=o.application_id))
    return render_template("recruitment/offer_link.html", offer=o,
                           link=url_for("careers.offer", org_slug=_org().slug, token=token, _external=True))


@bp.post("/offers/<int:offer_id>/<any(accepted, declined):outcome>")
@org_required
def record_response(offer_id, outcome):
    _csrf()
    o = _offer(offer_id)
    try:
        svc.respond_offer(o, _org(), outcome == "accepted", request.form.get("note"), actor=current_user,
                          channel="recorded")
        flash(f"Recorded that the candidate {outcome} the offer.", "success")
    except svc.RecruitmentError as e:
        flash(str(e), "danger")
    return redirect(url_for("recruitment.application", app_id=o.application_id))


@bp.post("/offers/<int:offer_id>/withdraw")
@org_required
def withdraw_offer(offer_id):
    _csrf()
    o = _offer(offer_id)
    try:
        svc.withdraw_offer(current_user, o, request.form.get("reason"))
        flash("Offer withdrawn.", "success")
    except svc.RecruitmentError as e:
        flash(str(e), "danger")
    return redirect(url_for("recruitment.application", app_id=o.application_id))


@bp.post("/offers/<int:offer_id>/hire")
@org_required
def hire(offer_id):
    _csrf()
    o = _offer(offer_id)
    try:
        emp = svc.convert_to_employee(current_user, _org(), o)
    except svc.RecruitmentError as e:
        flash(str(e), "danger")
        return redirect(url_for("recruitment.application", app_id=o.application_id))
    except Exception as e:  # employee validation (e.g. duplicate number) — surface it, don't 500
        from app.services.employees import EmployeeError
        if not isinstance(e, EmployeeError):
            raise
        db.session.rollback()
        flash(str(e), "danger")
        return redirect(url_for("recruitment.application", app_id=o.application_id))
    flash(f"{emp.full_name} is now employee {emp.employee_number}. Complete their Ghana Card, SSNIT, bank details "
          f"and self-service login.", "success")
    return redirect(url_for("employees.show", employee_id=emp.id))


# ---------------------------------------------------------------- candidates
@bp.get("/candidates")
@permission_required("recruitment.manage")
def candidates():
    q = (request.args.get("q") or "").strip()
    cands = svc.search_candidates(q)
    return render_template("recruitment/candidates.html", candidates=cands, q=q)


@bp.get("/candidates/<int:candidate_id>")
@permission_required("recruitment.manage")
def candidate(candidate_id):
    c = get_scoped_or_404(Candidate, candidate_id)
    return render_template("recruitment/candidate.html", c=c, apps=c.applications.order_by(Application.created_at.desc()).all())


@bp.post("/candidates/<int:candidate_id>/anonymize")
@permission_required("recruitment.manage")
def anonymize(candidate_id):
    _csrf()
    c = get_scoped_or_404(Candidate, candidate_id)
    try:
        svc.anonymize_candidate(current_user, c)
        flash("Personal data removed. The application history is kept without names, contact details or CVs.",
              "success")
        return redirect(url_for("recruitment.candidates"))
    except svc.RecruitmentError as e:
        flash(str(e), "danger")
        return redirect(url_for("recruitment.candidate", candidate_id=c.id))
