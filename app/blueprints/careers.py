"""Public careers site (Stage 10): /careers/<org-slug>/ — no login.

The organization is resolved from the URL, then the request runs in that tenant's context, so
every query is scoped exactly as for a signed-in user of that organization.
"""
from datetime import date

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy import select
from werkzeug.datastructures import CombinedMultiDict

from app.extensions import db
from app.forms import OfferResponseForm, PublicApplicationForm
from app.models import Organization, Vacancy
from app.services import recruitment as svc
from app.tenancy import set_tenant

bp = Blueprint("careers", __name__, url_prefix="/careers")


@bp.before_request
def _resolve_org():
    # Runs after the app-wide hook, so a signed-in visitor from another organization still sees
    # this organization's careers site and nothing of their own.
    slug = (request.view_args or {}).get("org_slug")
    if slug is None:
        abort(404)
    org = db.session.execute(select(Organization).where(Organization.slug == slug)
                             .execution_options(skip_tenant_filter=True)).scalar_one_or_none()
    if org is None or org.is_suspended or not svc.plan_allows(org):
        abort(404)
    set_tenant(org.id)
    g.careers_org = org


@bp.after_request
def _headers(resp):
    resp.headers.setdefault("Cache-Control", "no-store")
    resp.headers["Referrer-Policy"] = "no-referrer"  # offer tokens must never leak via Referer
    return resp


def _org():
    return g.careers_org


@bp.get("/<org_slug>/logo")
def logo(org_slug):
    from app.models import StoredFile
    from app.storage import read_file
    from flask import Response
    org = _org()
    f = db.session.get(StoredFile, org.logo_file_id) if org.logo_file_id else None
    if f is None or f.organization_id != org.id:
        abort(404)
    resp = Response(read_file(f), mimetype=f.content_type)
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp


@bp.get("/<org_slug>/")
def index(org_slug):
    return render_template("careers/index.html", org=_org(), jobs=svc.public_vacancies())


def _job(slug):
    v = db.session.scalar(select(Vacancy).where(Vacancy.slug == slug))
    if v is None or not v.is_public or v.status not in ("open", "closed", "filled"):
        abort(404)
    return v


@bp.route("/<org_slug>/jobs/<slug>", methods=["GET", "POST"])
def job(org_slug, slug):
    v = _job(slug)
    org = _org()
    open_now = v.accepting_applications(date.today())
    form = PublicApplicationForm(CombinedMultiDict((request.files, request.form)) if request.method == "POST" else None)
    if request.method == "POST" and open_now:
        if form.validate_on_submit():
            try:
                svc.apply_public(org, v, request.form, form.cv.data, request.remote_addr)
                return redirect(url_for("careers.thanks", org_slug=org.slug, slug=v.slug))
            except svc.RecruitmentError as e:
                db.session.rollback()
                f = getattr(form, e.field, None) if e.field else None
                if f is not None:
                    f.errors = list(f.errors) + [str(e)]
                else:
                    flash(str(e), "danger")
    return render_template("careers/job.html", org=org, v=v, form=form, open_now=open_now)


@bp.get("/<org_slug>/jobs/<slug>/thanks")
def thanks(org_slug, slug):
    return render_template("careers/thanks.html", org=_org(), v=_job(slug))


@bp.route("/<org_slug>/offer/<token>", methods=["GET", "POST"])
def offer(org_slug, token):
    o = svc.offer_by_token(token)
    if o is None or o.organization_id != _org().id:
        return render_template("careers/offer_invalid.html", org=_org()), 404
    svc.expire_if_due(o)
    form = OfferResponseForm()
    if request.method == "POST" and form.validate_on_submit():
        decision = request.form.get("decision")
        if decision not in ("accept", "decline"):
            abort(400)
        try:
            svc.respond_offer(o, _org(), decision == "accept", form.note.data, channel="link")
            return render_template("careers/offer_done.html", org=_org(), offer=o)
        except svc.RecruitmentError as e:
            flash(str(e), "danger")
    return render_template("careers/offer.html", org=_org(), offer=o, data=o.letter, form=form)
