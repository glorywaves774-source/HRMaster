"""Integrations (Stage 20): API keys, webhooks, accounting export settings and the developer documentation.

* ``/app/integrations`` — overview (``integrations.manage``; accounting also for payroll staff)
* ``/app/integrations/keys/…`` — create (token shown once) and revoke API keys
* ``/app/integrations/webhooks/…`` — endpoints, signing secret, test event, delivery log, redelivery
* ``/app/integrations/accounting`` — GL account mapping and journal downloads per approved payroll run
* ``/developers`` — public API and webhook reference (rendered from ``app.api.spec``)
CLI: ``flask webhooks deliver | purge``.
"""
import click
from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import func, select

from app.extensions import db
from app.forms import ApiKeyForm, EmptyForm, WebhookForm
from app.models import ApiKey, PayrollRun, WebhookDelivery, WebhookEndpoint
from app.security.decorators import org_required, permission_required
from app.services import accounting, integrations, webhooks
from app.services.payroll import plan_allows_payroll
from app.tenancy import get_scoped_or_404

bp = Blueprint("integrations", __name__, cli_group="webhooks")


def _org():
    return current_user.organization


def _csrf():
    if not EmptyForm().validate_on_submit():
        abort(400)


def can_accounting(user):
    return user.has_any_permission("integrations.manage", "payroll.process") and plan_allows_payroll(user.organization)


@bp.app_context_processor
def _ctx():
    def integrations_nav():
        if not current_user.is_authenticated or current_user.organization_id is None:
            return False
        return current_user.has_permission("integrations.manage") or can_accounting(current_user)
    return {"integrations_nav": integrations_nav}


# ---------------------------------------------------------------- overview
@bp.get("/app/integrations/")
@org_required
def index():
    if not (current_user.has_permission("integrations.manage") or can_accounting(current_user)):
        abort(403)
    org = _org()
    manage = current_user.has_permission("integrations.manage")
    keys = db.session.scalars(select(ApiKey).order_by(ApiKey.revoked_at.is_not(None), ApiKey.created_at.desc())).all() \
        if manage else []
    endpoints = db.session.scalars(select(WebhookEndpoint).order_by(WebhookEndpoint.created_at)).all() if manage else []
    stats = {}
    if endpoints:
        rows = db.session.execute(select(WebhookDelivery.endpoint_id, WebhookDelivery.status, func.count())
                                  .group_by(WebhookDelivery.endpoint_id, WebhookDelivery.status)).all()
        for eid, st, n in rows:
            stats.setdefault(eid, {})[st] = n
    return render_template("integrations/index.html", org=org, manage=manage, keys=keys, endpoints=endpoints,
                           stats=stats, api_allowed=integrations.plan_allows(org),
                           accounting_allowed=can_accounting(current_user), scopes=integrations.SCOPES,
                           events=webhooks.EVENTS, settings=accounting.settings_for(org) if can_accounting(
                               current_user) else None, formats=accounting.FORMAT_LABELS)


# ---------------------------------------------------------------- API keys
def _api_plan_or_redirect():
    if not integrations.plan_allows(_org()):
        flash("The API and webhooks are included in the Business and Enterprise plans.", "warning")
        return redirect(url_for("integrations.index"))
    return None


@bp.route("/app/integrations/keys/new", methods=["GET", "POST"])
@permission_required("integrations.manage")
def new_key():
    if (r := _api_plan_or_redirect()) is not None:
        return r
    form = ApiKeyForm()
    form.scopes.choices = [(k, v[0]) for k, v in integrations.SCOPES.items()]
    if request.method == "GET":
        form.scopes.data = list(integrations.READ_ONLY)
    if form.validate_on_submit():
        try:
            key, token = integrations.create_key(current_user, _org(), name=form.name.data, scopes=form.scopes.data,
                                                 expires_days=form.expires.data or None,
                                                 ip_allowlist=form.ip_allowlist.data)
        except integrations.ApiKeyError as e:
            target = getattr(form, e.field, None) if e.field else None
            if target is not None:
                target.errors = list(target.errors) + [str(e)]
            else:
                flash(str(e), "danger")
        else:
            return render_template("integrations/key_created.html", key=key, token=token,
                                   scopes=integrations.SCOPES)
    return render_template("integrations/key_form.html", form=form, scopes=integrations.SCOPES)


@bp.post("/app/integrations/keys/<int:kid>/revoke")
@permission_required("integrations.manage")
def revoke_key(kid):
    _csrf()
    key = get_scoped_or_404(ApiKey, kid)
    integrations.revoke_key(current_user, key)
    flash(f"“{key.name}” was revoked. Requests using it are refused from now on.", "success")
    return redirect(url_for("integrations.index"))


# ---------------------------------------------------------------- webhooks
def _webhook_form(ep=None):
    form = WebhookForm(obj=ep) if ep is not None and request.method == "GET" else WebhookForm()
    form.events.choices = [(k, k) for k in webhooks.EVENTS]
    return form


@bp.route("/app/integrations/webhooks/new", methods=["GET", "POST"])
@permission_required("integrations.manage")
def new_webhook():
    if (r := _api_plan_or_redirect()) is not None:
        return r
    form = _webhook_form()
    if request.method == "GET":
        form.events.data = ["employee.created", "employee.updated", "employee.status_changed"]
    if form.validate_on_submit():
        try:
            ep = webhooks.create_endpoint(current_user, url=form.url.data, events=form.events.data,
                                          description=form.description.data)
        except webhooks.WebhookError as e:
            _field_error(form, e)
        else:
            flash("Endpoint added. Copy the signing secret below into your receiving system, then send a test "
                  "event.", "success")
            return redirect(url_for("integrations.webhook", wid=ep.id))
    return render_template("integrations/webhook_form.html", form=form, ep=None, events=webhooks.EVENTS)


def _field_error(form, e):
    target = getattr(form, e.field, None) if e.field else None
    if target is not None:
        target.errors = list(target.errors) + [str(e)]
    else:
        flash(str(e), "danger")


@bp.get("/app/integrations/webhooks/<int:wid>")
@permission_required("integrations.manage")
def webhook(wid):
    ep = get_scoped_or_404(WebhookEndpoint, wid)
    status = request.args.get("status")
    q = select(WebhookDelivery).where(WebhookDelivery.endpoint_id == ep.id)
    if status in ("queued", "delivered", "failed"):
        q = q.where(WebhookDelivery.status == status)
    deliveries = db.session.scalars(q.order_by(WebhookDelivery.id.desc()).limit(50)).all()
    return render_template("integrations/webhook.html", ep=ep, deliveries=deliveries, status=status,
                           events=webhooks.EVENTS, retry_minutes=webhooks.RETRY_MINUTES)


@bp.route("/app/integrations/webhooks/<int:wid>/edit", methods=["GET", "POST"])
@permission_required("integrations.manage")
def edit_webhook(wid):
    ep = get_scoped_or_404(WebhookEndpoint, wid)
    form = _webhook_form(ep)
    if form.validate_on_submit():
        try:
            webhooks.update_endpoint(current_user, ep, url=form.url.data, events=form.events.data,
                                     description=form.description.data, active=form.active.data)
        except webhooks.WebhookError as e:
            _field_error(form, e)
        else:
            flash("Endpoint saved.", "success")
            return redirect(url_for("integrations.webhook", wid=ep.id))
    return render_template("integrations/webhook_form.html", form=form, ep=ep, events=webhooks.EVENTS)


@bp.post("/app/integrations/webhooks/<int:wid>/test")
@permission_required("integrations.manage")
def test_webhook(wid):
    _csrf()
    ep = get_scoped_or_404(WebhookEndpoint, wid)
    if not ep.active:
        flash("Turn the endpoint on first.", "warning")
        return redirect(url_for("integrations.webhook", wid=ep.id))
    d = webhooks.queue_ping(current_user, ep)
    st = webhooks.deliver_now(d)
    if st == "delivered":
        flash(f"Test event delivered (HTTP {d.last_status_code}, {d.duration_ms} ms).", "success")
    else:
        flash(f"Test event not delivered: {d.last_error}. It will be retried automatically.", "danger")
    return redirect(url_for("integrations.webhook", wid=ep.id))


@bp.post("/app/integrations/webhooks/<int:wid>/rotate")
@permission_required("integrations.manage")
def rotate_webhook(wid):
    _csrf()
    ep = get_scoped_or_404(WebhookEndpoint, wid)
    webhooks.rotate_secret(current_user, ep)
    flash("A new signing secret was created. Update your receiving system — the old secret no longer works.",
          "warning")
    return redirect(url_for("integrations.webhook", wid=ep.id))


@bp.post("/app/integrations/webhooks/<int:wid>/delete")
@permission_required("integrations.manage")
def delete_webhook(wid):
    _csrf()
    ep = get_scoped_or_404(WebhookEndpoint, wid)
    webhooks.delete_endpoint(current_user, ep)
    flash("Endpoint deleted.", "success")
    return redirect(url_for("integrations.index"))


@bp.post("/app/integrations/webhooks/deliveries/<int:did>/redeliver")
@permission_required("integrations.manage")
def redeliver(did):
    _csrf()
    d = get_scoped_or_404(WebhookDelivery, did)
    if not d.endpoint.active:
        flash("Turn the endpoint on first.", "warning")
        return redirect(url_for("integrations.webhook", wid=d.endpoint_id))
    copy = webhooks.redeliver(current_user, d)
    st = webhooks.deliver_now(copy)
    flash("Event resent and delivered." if st == "delivered" else f"Resend failed: {copy.last_error}.",
          "success" if st == "delivered" else "danger")
    return redirect(url_for("integrations.webhook", wid=d.endpoint_id))


@bp.get("/app/integrations/webhooks/deliveries/<int:did>")
@permission_required("integrations.manage")
def delivery(did):
    d = get_scoped_or_404(WebhookDelivery, did)
    import json
    return render_template("integrations/delivery.html", d=d, ep=d.endpoint,
                           payload=json.dumps(d.payload, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------- accounting
@bp.route("/app/integrations/accounting", methods=["GET", "POST"])
@org_required
def accounting_settings():
    if not can_accounting(current_user):
        abort(403)
    s = accounting.settings_for(_org())
    errors = {}
    if request.method == "POST":
        _csrf()
        accts = {k: {"code": request.form.get(f"{k}_code", ""), "name": request.form.get(f"{k}_name", "")}
                 for k in accounting.LINE_KEYS}
        try:
            accounting.save_settings(current_user, s, journal_format=request.form.get("journal_format", ""),
                                     accounts=accts, split_by_department=request.form.get("split_by_department") == "y",
                                     tracking_name=request.form.get("tracking_name"),
                                     xero_tax_rate=request.form.get("xero_tax_rate"),
                                     narration=request.form.get("narration"))
        except accounting.AccountingError as e:
            db.session.rollback()
            errors[e.field or "_"] = str(e)
            flash(str(e), "danger")
            s = accounting.settings_for(_org())
        else:
            flash("Accounting export settings saved.", "success")
            return redirect(url_for("integrations.accounting_settings"))
    db.session.commit()
    runs = db.session.scalars(select(PayrollRun).where(PayrollRun.status == "approved")
                              .order_by(PayrollRun.year.desc(), PayrollRun.month.desc()).limit(12)).all()
    lines = [(k, code, name, side, accounting.account(s, k)) for k, code, name, side, _f, _sp in accounting.LINES]
    return render_template("integrations/accounting.html", s=s, lines=lines, runs=runs, errors=errors,
                           formats=accounting.FORMAT_LABELS, can_export=current_user.has_permission("payroll.view"),
                           form_values=request.form if request.method == "POST" else None)


@bp.get("/app/integrations/accounting/runs/<int:rid>/journal.csv")
@permission_required("payroll.view")
def journal_csv(rid):
    if not plan_allows_payroll(_org()):
        abort(403)
    run = get_scoped_or_404(PayrollRun, rid)
    s = accounting.settings_for(_org())
    fmt = request.args.get("format") or s.journal_format
    try:
        text, filename = accounting.journal_csv(run, s, fmt)
    except accounting.AccountingError as e:
        db.session.rollback()
        flash(str(e), "danger")
        return redirect(request.referrer or url_for("payroll.run", run_id=run.id))
    return Response("﻿" + text, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


@bp.get("/app/integrations/accounting/runs/<int:rid>/journal")
@permission_required("payroll.view")
def journal_preview(rid):
    if not plan_allows_payroll(_org()):
        abort(403)
    run = get_scoped_or_404(PayrollRun, rid)
    s = accounting.settings_for(_org())
    try:
        j = accounting.journal(run, s)
    except accounting.AccountingError as e:
        flash(str(e), "danger")
        return redirect(url_for("integrations.accounting_settings"))
    db.session.commit()
    return render_template("integrations/journal.html", run=run, j=j, s=s, formats=accounting.FORMAT_LABELS)


# ---------------------------------------------------------------- developer docs (public)
@bp.get("/developers")
def developers():
    from app.api import spec
    return render_template("integrations/developers.html", groups=spec.grouped(), scopes=integrations.SCOPES,
                           events=webhooks.EVENTS, errors=spec.ERRORS, retry_minutes=webhooks.RETRY_MINUTES,
                           base=request.url_root.rstrip("/") + "/api/v1")


# ---------------------------------------------------------------- CLI
@bp.cli.command("deliver")
@click.option("--limit", default=200)
def deliver_cmd(limit):
    """Send queued webhook events whose time has come."""
    counts = webhooks.deliver_due(limit=limit)
    click.echo(f"webhooks: {counts['delivered']} delivered, {counts['retry']} to retry, {counts['failed']} failed")


@bp.cli.command("purge")
@click.option("--days", default=30)
def purge_cmd(days):
    """Delete finished webhook deliveries (and API idempotency records) older than N days."""
    from datetime import timedelta

    from app.models import ApiIdempotency, utcnow
    n = webhooks.purge_old(days)
    m = db.session.execute(ApiIdempotency.__table__.delete().where(
        ApiIdempotency.created_at < utcnow() - timedelta(days=1))).rowcount
    db.session.commit()
    click.echo(f"webhooks: {n} old deliveries removed; {m} idempotency records removed")

