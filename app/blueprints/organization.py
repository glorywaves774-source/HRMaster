from flask import Blueprint, Response, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import select

from app.blueprints.utils import page_arg
from app.extensions import db
from app.forms import COUNTRIES, BrandingForm, EmptyForm, NumberingForm, OrganizationSettingsForm
from app.models import AuditLog, StoredFile, User
from app.models.organization import ORG_TYPES
from app.security.decorators import org_required, permission_required
from app.services import audit
from app.storage import UploadError, delete_file, read_file, save_file, validate_image
from app.tenancy import current_tenant_id

bp = Blueprint("organization", __name__, url_prefix="/app")

SETTINGS_FIELDS = ("name", "org_type", "country_code", "currency", "timezone", "size_band", "industry",
                   "phone", "email", "website", "address")


@bp.route("/settings", methods=["GET", "POST"])
@permission_required("org.settings")
def settings():
    org = current_user.organization
    form = OrganizationSettingsForm(obj=org)
    if form.validate_on_submit():
        changes = {}
        for f in SETTINGS_FIELDS:
            new = getattr(form, f).data or None
            if f in ("name", "org_type", "country_code", "currency", "timezone"):
                new = getattr(form, f).data
            old = getattr(org, f)
            if (old or None) != (new or None):
                changes[f] = {"from": old, "to": new}
                setattr(org, f, new)
        if changes:
            audit.record("org.updated", target=org, details={"changes": changes})
            db.session.commit()
            flash("Organization settings saved.", "success")
        else:
            flash("No changes to save.", "info")
        return redirect(url_for("organization.settings"))
    numbering = NumberingForm(prefix="num", employee_number_prefix=org.number_prefix)
    return render_template("organization/settings.html", form=form, org=org, org_types=ORG_TYPES,
                           countries=COUNTRIES, tab="profile", numbering=numbering)


@bp.post("/settings/numbering")
@permission_required("org.settings")
def numbering():
    org = current_user.organization
    form = NumberingForm(prefix="num")
    if form.validate_on_submit():
        new = (form.employee_number_prefix.data or "").upper() or None
        if new != org.employee_number_prefix:
            audit.record("org.updated", target=org, details={"changes": {"employee_number_prefix": {
                "from": org.number_prefix, "to": new or org.number_prefix}}})
            org.employee_number_prefix = new
            db.session.commit()
        flash(f"New employees will be numbered {org.number_prefix}-{(org.employee_number_seq or 0) + 1:04d} onwards.", "success")
    else:
        flash("Prefix: " + "; ".join(form.employee_number_prefix.errors), "danger")
    return redirect(url_for("organization.settings"))


@bp.route("/settings/branding", methods=["GET", "POST"])
@permission_required("org.branding")
def branding():
    org = current_user.organization
    form = BrandingForm()
    if request.method == "GET":
        form.brand_color.data = org.brand_color
    if form.validate_on_submit():
        details = {}
        upload = form.logo.data
        if upload and getattr(upload, "filename", ""):
            try:
                ctype, data = validate_image(upload.read(), current_app.config["LOGO_MAX_BYTES"])
            except UploadError as e:
                form.logo.errors.append(str(e))
                return render_template("organization/branding.html", form=form, org=org, tab="branding"), 400
            old = db.session.get(StoredFile, org.logo_file_id) if org.logo_file_id else None
            f = save_file(organization_id=org.id, category="logo", filename=upload.filename, content_type=ctype,
                          data=data, uploaded_by_id=current_user.id)
            org.logo_file_id = f.id
            if old is not None:
                db.session.flush()
                delete_file(old)
            details["logo"] = {"size": f.size_bytes, "type": ctype}
        if (form.brand_color.data or None) != org.brand_color:
            details["brand_color"] = {"from": org.brand_color, "to": form.brand_color.data or None}
            org.brand_color = form.brand_color.data or None
        if details:
            audit.record("org.branding_updated", target=org, details=details)
            db.session.commit()
            flash("Branding updated.", "success")
        else:
            flash("No changes to save.", "info")
        return redirect(url_for("organization.branding"))
    return render_template("organization/branding.html", form=form, org=org, tab="branding")


@bp.post("/settings/branding/remove-logo")
@permission_required("org.branding")
def remove_logo():
    if not EmptyForm().validate_on_submit():
        abort(400)
    org = current_user.organization
    if org.logo_file_id:
        old = db.session.get(StoredFile, org.logo_file_id)
        org.logo_file_id = None
        db.session.flush()
        delete_file(old)
        audit.record("org.logo_removed", target=org)
        db.session.commit()
        flash("Logo removed.", "success")
    return redirect(url_for("organization.branding"))


@bp.get("/logo")
@org_required
def logo():
    """Serve the current tenant's logo. Never takes an org/file id from the client."""
    org = current_user.organization
    if not org.logo_file_id:
        abort(404)
    f = db.session.execute(
        select(StoredFile).where(StoredFile.id == org.logo_file_id, StoredFile.organization_id == current_tenant_id())
    ).scalar_one_or_none()
    if f is None:
        abort(404)
    resp = Response(read_file(f), mimetype=f.content_type)
    resp.headers["Cache-Control"] = "private, max-age=300"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Disposition"] = "inline"
    resp.set_etag(f.sha256)
    return resp.make_conditional(request)


@bp.get("/audit")
@permission_required("audit.view")
def audit_log():
    action = request.args.get("action") or ""
    actor = request.args.get("actor") or ""
    stmt = select(AuditLog).order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if actor.isdigit():
        stmt = stmt.where(AuditLog.actor_user_id == int(actor))
    page = db.paginate(stmt, page=page_arg(), per_page=25, error_out=False)
    actions = db.session.scalars(select(AuditLog.action).distinct().order_by(AuditLog.action)).all()
    actors = db.session.scalars(select(User).order_by(User.full_name)).all()
    return render_template("organization/audit.html", page=page, actions=actions, actors=actors,
                           action=action, actor=actor)
