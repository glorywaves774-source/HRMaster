"""Notification delivery screens (Stage 17).

* /account/notifications — each user's channel preferences and approval delegation
* /app/settings/notifications — organization e-mail/SMS settings, test message and delivery log
* CLI: ``flask notifications deliver | remind | purge``
"""
from datetime import date

import click
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, select

from app.extensions import db
from app.forms import DelegationForm, EmptyForm, MessagingSettingsForm, TestMessageForm, opts
from app.models import ApprovalDelegation, MessagingSettings, OutboundMessage, User
from app.security.decorators import org_required, permission_required
from app.services import audit, channels
from app.services import delegation as dlg
from app.services import notifications as svc
from app.tenancy import get_scoped_or_404

bp = Blueprint("messaging", __name__, cli_group="notifications")


def _csrf():
    if not EmptyForm().validate_on_submit():
        abort(400)


# ---------------------------------------------------------------- my preferences & delegation
def _delegation_form():
    form = DelegationForm()
    form.delegate_id.choices = opts([(u.id, f"{u.full_name} · {u.role.name if u.role else ''}")
                                     for u in dlg.candidates(current_user)])
    return form


@bp.route("/account/notifications", methods=["GET", "POST"])
@login_required
@org_required
def preferences():
    if request.method == "POST":
        _csrf()
        values = {k: {ch: request.form.get(f"{k}:{ch}") == "on" for ch in ("in_app", "email", "sms")}
                  for k in svc.CATEGORIES}
        svc.save_preferences(current_user, values)
        audit.record("notifications.preferences_changed", target=current_user._get_current_object())
        db.session.commit()
        flash("Notification preferences saved.", "success")
        return redirect(url_for("messaging.preferences"))
    settings = svc.get_settings(current_user.organization_id)
    phone = svc.phone_for(current_user)
    return render_template("messaging/preferences.html", prefs=svc.preferences(current_user),
                           categories=svc.CATEGORIES, settings=settings, phone=phone,
                           phone_ok=channels.normalize_msisdn(phone) is not None, form=EmptyForm(),
                           can_delegate=current_user.has_any_permission("leave.approve", "leave.manage"),
                           dform=_delegation_form(), delegations=dlg.for_user(current_user), today=date.today(),
                           push_devices=_push_devices())


def _push_devices():
    from app.models import PushSubscription
    return db.session.scalars(select(PushSubscription).where(PushSubscription.user_id == current_user.id)
                              .order_by(PushSubscription.created_at.desc())).all()


@bp.post("/account/delegations")
@login_required
@org_required
def create_delegation():
    if not current_user.has_any_permission("leave.approve", "leave.manage"):
        abort(403)
    form = _delegation_form()
    if form.validate_on_submit():
        try:
            dlg.create(current_user, current_user._get_current_object(), db.session.get(User, form.delegate_id.data),
                       form.start_date.data, form.end_date.data, form.note.data)
            db.session.commit()
            flash("Delegation saved. Your colleague has been told.", "success")
        except dlg.DelegationError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        flash(next(iter(e for errs in form.errors.values() for e in errs), "Check the form."), "danger")
    return redirect(url_for("messaging.preferences") + "#delegation")


@bp.post("/account/delegations/<int:did>/cancel")
@login_required
@org_required
def cancel_delegation(did):
    _csrf()
    d = get_scoped_or_404(ApprovalDelegation, did)
    if d.user_id != current_user.id and not current_user.has_permission("leave.manage"):
        abort(404)
    dlg.cancel(current_user, d)
    db.session.commit()
    flash("Delegation cancelled.", "success")
    return redirect(url_for("messaging.preferences") + "#delegation")


# ---------------------------------------------------------------- organization settings & delivery log
def _settings_row():
    s = db.session.scalar(select(MessagingSettings))
    if s is None:
        s = MessagingSettings(organization_id=current_user.organization_id, email_enabled=True, sms_enabled=False,
                              sms_monthly_limit=500)
        db.session.add(s)
    return s


@bp.route("/app/settings/notifications", methods=["GET", "POST"])
@permission_required("org.settings")
def org_settings():
    s = _settings_row()
    form = MessagingSettingsForm(obj=s)
    if form.validate_on_submit():
        before = {"email": s.email_enabled, "sms": s.sms_enabled}
        s.email_enabled, s.sms_enabled = form.email_enabled.data, form.sms_enabled.data
        s.sender_name = (form.sender_name.data or "").strip() or None
        s.reply_to = (form.reply_to.data or "").strip() or None
        s.sms_sender_id = (form.sms_sender_id.data or "").strip() or None
        s.sms_monthly_limit = form.sms_monthly_limit.data
        audit.record("notifications.settings_changed", target=s,
                     details={"before": before, "email": s.email_enabled, "sms": s.sms_enabled,
                              "sms_limit": s.sms_monthly_limit})
        db.session.commit()
        flash("Notification settings saved.", "success")
        return redirect(url_for("messaging.org_settings"))
    db.session.flush()
    return render_template("messaging/settings.html", form=form, s=s, tform=TestMessageForm(prefix="t"),
                           email_backend=channels.email_backend_name(), sms_backend=channels.sms_backend_name(),
                           email_from=current_app.config.get("EMAIL_FROM"),
                           sms_used=svc.sms_used_this_month(current_user.organization_id), stats=_stats())


def _stats():
    rows = db.session.execute(select(OutboundMessage.channel, OutboundMessage.status, func.count(OutboundMessage.id))
                              .group_by(OutboundMessage.channel, OutboundMessage.status)).all()
    out = {}
    for ch, st, n in rows:
        out.setdefault(ch, {})[st] = n
    return out


@bp.post("/app/settings/notifications/test")
@permission_required("org.settings")
def send_test():
    form = TestMessageForm(prefix="t")
    if not form.validate_on_submit():
        flash("Enter where to send the test.", "danger")
        return redirect(url_for("messaging.org_settings"))
    org_id = current_user.organization_id
    to = form.to.data.strip()
    if form.channel.data == "sms":
        number = channels.normalize_msisdn(to)
        if number is None:
            flash("That is not a valid mobile number.", "danger")
            return redirect(url_for("messaging.org_settings"))
        msg = OutboundMessage(organization_id=org_id, channel="sms", category="general", user_id=current_user.id,
                              to_address=number, to_hint=svc._mask(number), priority=1,
                              body_text=f"{svc.org_name(org_id)[:30]}: test SMS from HRMaster+. It works!")
    else:
        msg = svc.send_direct_email(to, "Test e-mail from HRMaster+",
                                    ["If you can read this, e-mail delivery is working for your organization."],
                                    svc.absolute("/app/"), user=current_user, org_id=org_id, category="general")
    db.session.add(msg)
    audit.record("notifications.test_sent", target=msg, details={"channel": form.channel.data})
    db.session.commit()
    svc.deliver_now(msg)
    db.session.refresh(msg)
    if msg.status == "sent":
        flash(f"Test {('SMS' if msg.channel == 'sms' else 'e-mail')} sent to {msg.to_hint} via {msg.provider}.",
              "success")
    else:
        flash(f"Test not delivered: {msg.last_error or 'queued for retry'}", "danger")
    return redirect(url_for("messaging.org_settings"))


@bp.get("/app/settings/notifications/log")
@permission_required("org.settings")
def delivery_log():
    status, channel = request.args.get("status") or "", request.args.get("channel") or ""
    stmt = select(OutboundMessage).order_by(OutboundMessage.created_at.desc())
    if status in ("queued", "sent", "failed", "skipped", "cancelled"):
        stmt = stmt.where(OutboundMessage.status == status)
    if channel in ("email", "sms"):
        stmt = stmt.where(OutboundMessage.channel == channel)
    page = max(1, request.args.get("page", 1, type=int))
    rows = db.session.scalars(stmt.limit(51).offset((page - 1) * 50)).all()
    return render_template("messaging/log.html", rows=rows[:50], more=len(rows) > 50, page=page, status=status,
                           channel=channel, form=EmptyForm(), categories=svc.CATEGORIES)


@bp.post("/app/settings/notifications/log/<int:mid>/retry")
@permission_required("org.settings")
def retry_message(mid):
    _csrf()
    m = get_scoped_or_404(OutboundMessage, mid)
    svc.retry(m)
    audit.record("notifications.retried", target=m)
    db.session.commit()
    flash("Queued again — it will be sent within a few minutes.", "success")
    return redirect(request.referrer or url_for("messaging.delivery_log"))


# ---------------------------------------------------------------- CLI (cron)
@bp.cli.command("deliver")
@click.option("--limit", default=500, help="Maximum messages to send in this run.")
def deliver_cmd(limit):
    """Send queued e-mails and SMS that are due (with retries)."""
    c = svc.deliver_due(limit=limit)
    click.echo(f"Delivered {c['sent']}, failed {c['failed']}, will retry {c['retry']}.")


@bp.cli.command("remind")
@click.option("--date", "on", default=None, help="Run as if today were YYYY-MM-DD.")
def remind_cmd(on):
    """Queue the daily 'waiting for your approval' digests."""
    from app.services.reminders import send_digests
    n = send_digests(date.fromisoformat(on) if on else None)
    click.echo(f"Queued {n} approval digest(s).")


@bp.cli.command("purge")
@click.option("--days", default=180)
def purge_cmd(days):
    """Delete delivered/failed outbox entries older than N days (addresses and bodies are personal data)."""
    click.echo(f"Purged {svc.purge_old(days)} old message(s).")
