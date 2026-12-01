"""Platform (SaaS operator) administration.

Platform staff run in *platform* tenant context: tenant-owned rows are invisible to
them. Aggregate figures (user counts) are read inside an explicit, audited-by-design
``tenant_bypass`` block that returns numbers only — never employee records.
"""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from sqlalchemy import func, or_, select

from app.blueprints.utils import page_arg
from app.extensions import db
from app.forms import EmptyForm, SuspendForm
from app.models import AuditLog, Organization, User, utcnow
from app.models.organization import ORG_STATUSES, STATUS_ACTIVE, STATUS_SUSPENDED, STATUS_TRIALING
from app.security.decorators import permission_required
from app.services import audit
from app.tenancy import tenant_bypass

bp = Blueprint("platform", __name__, url_prefix="/platform")


def _user_counts(org_ids=None):
    with tenant_bypass("platform aggregate user counts"):
        stmt = select(User.organization_id, func.count(User.id)).where(User.organization_id.is_not(None))
        if org_ids is not None:
            stmt = stmt.where(User.organization_id.in_(org_ids))
        return dict(db.session.execute(stmt.group_by(User.organization_id)).all())


@bp.get("/")
@permission_required("platform.dashboard")
def index():
    by_status = dict(db.session.execute(select(Organization.status, func.count(Organization.id))
                                        .group_by(Organization.status)).all())
    total_orgs = sum(by_status.values())
    counts = _user_counts()
    recent = db.session.scalars(select(Organization).order_by(Organization.created_at.desc()).limit(8)).all()
    by_type = db.session.execute(select(Organization.org_type, func.count(Organization.id))
                                 .group_by(Organization.org_type).order_by(func.count(Organization.id).desc())).all()
    return render_template("platform/index.html", by_status=by_status, total_orgs=total_orgs,
                           total_users=sum(counts.values()), recent=recent, counts=counts, by_type=by_type)


@bp.get("/organizations")
@permission_required("platform.orgs.view")
def organizations():
    q = (request.args.get("q") or "").strip()[:100]
    status = request.args.get("status") or ""
    stmt = select(Organization).order_by(Organization.created_at.desc())
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(or_(func.lower(Organization.name).like(like), func.lower(Organization.slug).like(like)))
    if status in ORG_STATUSES:
        stmt = stmt.where(Organization.status == status)
    page = db.paginate(stmt, page=page_arg(), per_page=20, error_out=False)
    counts = _user_counts([o.id for o in page.items])
    return render_template("platform/organizations.html", page=page, counts=counts, q=q, status=status,
                           statuses=ORG_STATUSES)


@bp.get("/organizations/<int:org_id>")
@permission_required("platform.orgs.view")
def organization(org_id):
    org = db.session.get(Organization, org_id) or abort(404)
    counts = _user_counts([org.id])
    return render_template("platform/organization.html", org=org, user_count=counts.get(org.id, 0),
                           form=SuspendForm())


@bp.post("/organizations/<int:org_id>/suspend")
@permission_required("platform.orgs.manage")
def suspend(org_id):
    org = db.session.get(Organization, org_id) or abort(404)
    form = SuspendForm()
    if not form.validate_on_submit():
        flash("Give a reason (at least 5 characters) for suspending this organization.", "danger")
        return redirect(url_for("platform.organization", org_id=org.id))
    org.status = STATUS_SUSPENDED
    org.suspended_at = utcnow()
    org.suspended_reason = form.reason.data.strip()
    org.suspension_kind = "platform"
    audit.record("org.suspended", target=org, organization_id=None, details={"reason": org.suspended_reason})
    db.session.commit()
    flash(f"{org.name} has been suspended.", "success")
    return redirect(url_for("platform.organization", org_id=org.id))


@bp.post("/organizations/<int:org_id>/reactivate")
@permission_required("platform.orgs.manage")
def reactivate(org_id):
    org = db.session.get(Organization, org_id) or abort(404)
    if not EmptyForm().validate_on_submit():
        abort(400)
    org.status = STATUS_TRIALING if org.trial_period_open else STATUS_ACTIVE
    org.suspended_at = None
    org.suspended_reason = None
    org.suspension_kind = None
    audit.record("org.reactivated", target=org, organization_id=None, details={"status": org.status})
    db.session.commit()
    flash(f"{org.name} has been reactivated.", "success")
    return redirect(url_for("platform.organization", org_id=org.id))


@bp.get("/audit")
@permission_required("platform.audit")
def audit_log():
    # Platform context: only rows with organization_id IS NULL are visible (enforced by app.tenancy).
    stmt = select(AuditLog).order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    page = db.paginate(stmt, page=page_arg(), per_page=30, error_out=False)
    return render_template("platform/audit.html", page=page)
