from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import func, or_, select

from app.blueprints.utils import page_arg
from app.extensions import db
from app.forms import EmptyForm, InviteForm, RoleForm, opts
from app.models import Invitation, Role, User, utcnow
from app.security.decorators import permission_required
from app.services import audit
from app.services.accounts import AccountError, invite_user
from app.services.notifications import notify
from app.services.rbac import organization_roles
from app.tenancy import get_scoped_or_404

bp = Blueprint("team", __name__, url_prefix="/app/team")


def _assignable_roles():
    """Roles the current user may grant: same rank or more junior."""
    return [r for r in organization_roles() if r.rank >= current_user.role.rank]


def _can_manage(target: User) -> bool:
    return target.id != current_user.id and target.role.rank >= current_user.role.rank


def _active_admin_count():
    return db.session.scalar(
        select(func.count(User.id)).join(Role, User.role_id == Role.id)
        .where(Role.key == "org_admin", User.active.is_(True))
    )


@bp.get("/")
@permission_required("users.view")
def index():
    q = (request.args.get("q") or "").strip()[:100]
    role_key = request.args.get("role") or ""
    status = request.args.get("status") or ""
    stmt = select(User).join(Role, User.role_id == Role.id)
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(or_(func.lower(User.full_name).like(like), func.lower(User.email).like(like)))
    if role_key:
        stmt = stmt.where(Role.key == role_key)
    if status == "active":
        stmt = stmt.where(User.active.is_(True))
    elif status == "inactive":
        stmt = stmt.where(User.active.is_(False))
    stmt = stmt.order_by(Role.rank, User.full_name)
    page = db.paginate(stmt, page=page_arg(), per_page=20, error_out=False)
    invitations = db.session.scalars(
        select(Invitation).where(Invitation.accepted_at.is_(None), Invitation.revoked_at.is_(None))
        .order_by(Invitation.created_at.desc())
    ).all()
    role_forms = {}
    if current_user.has_permission("users.manage"):
        choices = opts((r.key, r.name) for r in _assignable_roles())
        for u in page.items:
            f = RoleForm(prefix=f"u{u.id}")
            f.role.choices = choices
            f.role.data = u.role.key
            role_forms[u.id] = f
    return render_template("team/index.html", page=page, invitations=invitations, roles=organization_roles(),
                           q=q, role_key=role_key, status=status, role_forms=role_forms, can_manage=_can_manage)


@bp.route("/invite", methods=["GET", "POST"])
@permission_required("users.invite")
def invite():
    form = InviteForm()
    form.role.choices = opts((r.key, r.name) for r in _assignable_roles())
    if request.method == "GET":
        form.role.data = request.args.get("role") or "employee"
    if form.validate_on_submit():
        role = next((r for r in _assignable_roles() if r.key == form.role.data), None)
        try:
            inv, token = invite_user(inviter=current_user._get_current_object(), email=form.email.data,
                                     full_name=form.full_name.data, role=role,
                                 link_for=lambda t: url_for("auth.accept_invite", token=t, _external=True))
        except AccountError as e:
            form.email.errors.append(str(e))
        else:
            link = url_for("auth.accept_invite", token=token, _external=True)
            # The raw token is shown once; the invitation is also e-mailed (Stage 17).
            return render_template("team/invite_created.html", invitation=inv, link=link,
                                   email_status=_invite_email_status(inv))
    return render_template("team/invite.html", form=form, roles=_assignable_roles())


@bp.post("/<int:user_id>/role")
@permission_required("users.manage")
def change_role(user_id):
    target = get_scoped_or_404(User, user_id)
    form = RoleForm(prefix=f"u{user_id}")
    form.role.choices = opts((r.key, r.name) for r in _assignable_roles())
    if not form.validate_on_submit():
        flash("Choose a valid role.", "danger")
        return redirect(url_for("team.index"))
    if not _can_manage(target):
        abort(403)
    new_role = next(r for r in _assignable_roles() if r.key == form.role.data)
    if new_role.id == target.role_id:
        return redirect(url_for("team.index"))
    if target.role.key == "org_admin" and new_role.key != "org_admin" and _active_admin_count() <= 1:
        flash("A workspace must keep at least one active Organization Administrator.", "danger")
        return redirect(url_for("team.index"))
    old = target.role
    target.role = new_role
    audit.record("user.role_changed", target=target, details={"from": old.key, "to": new_role.key})
    notify(target, "Your role has changed", f"You are now {new_role.name}.", icon="shield-check")
    db.session.commit()
    flash(f"{target.full_name} is now {new_role.name}.", "success")
    return redirect(url_for("team.index"))


@bp.post("/<int:user_id>/deactivate")
@permission_required("users.manage")
def deactivate(user_id):
    target = get_scoped_or_404(User, user_id)
    if not EmptyForm().validate_on_submit():
        abort(400)
    if not _can_manage(target):
        abort(403)
    if target.role.key == "org_admin" and _active_admin_count() <= 1:
        flash("You cannot deactivate the last Organization Administrator.", "danger")
        return redirect(url_for("team.index"))
    target.active = False
    audit.record("user.deactivated", target=target)
    db.session.commit()
    flash(f"{target.full_name} has been deactivated and can no longer sign in.", "success")
    return redirect(url_for("team.index"))


@bp.post("/<int:user_id>/reactivate")
@permission_required("users.manage")
def reactivate(user_id):
    target = get_scoped_or_404(User, user_id)
    if not EmptyForm().validate_on_submit():
        abort(400)
    if not _can_manage(target):
        abort(403)
    target.active = True
    target.failed_login_count = 0
    target.locked_until = None
    audit.record("user.reactivated", target=target)
    db.session.commit()
    flash(f"{target.full_name} has been reactivated.", "success")
    return redirect(url_for("team.index"))


@bp.post("/invitations/<int:inv_id>/revoke")
@permission_required("users.invite")
def revoke_invitation(inv_id):
    inv = get_scoped_or_404(Invitation, inv_id)
    if not EmptyForm().validate_on_submit():
        abort(400)
    if inv.status == "pending":
        inv.revoked_at = utcnow()
        audit.record("user.invitation_revoked", target_type="Invitation", target_id=inv.id, target_label=inv.email)
        db.session.commit()
        flash(f"Invitation for {inv.email} revoked.", "success")
    return redirect(url_for("team.index"))


def _invite_email_status(inv):
    """'sent', 'queued' or 'failed' for the invitation e-mail just queued (Stage 17)."""
    from sqlalchemy import select as _select

    from app.models import OutboundMessage
    m = db.session.scalar(_select(OutboundMessage).where(OutboundMessage.category == "account",
                                                         OutboundMessage.channel == "email")
                          .order_by(OutboundMessage.id.desc()))
    if m is None or m.to_address != inv.email:
        return "failed"
    return "sent" if m.status == "sent" else "queued" if m.status == "queued" else "failed"
