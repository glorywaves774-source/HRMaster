"""Billing & subscriptions (Stage 18): /app/billing for organizations, a Paystack webhook, platform tools.

Administrators of a workspace that is paused for non-payment can still open billing to pay.
"""
import json
from datetime import date, timedelta
from functools import wraps

import click
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import select

from app.extensions import csrf, db
from app.forms import BillingDetailsForm, EmptyForm, ManualPaymentForm, PlanChoiceForm, opts
from app.models import BillingEvent, Invoice, Organization, Payment
from app.models.organization import PLANS
from app.security.decorators import permission_required
from app.services import audit
from app.services import billing as svc
from app.services import payments as provider
from app.tenancy import clear_tenant, get_scoped_or_404, set_tenant

bp = Blueprint("billing", __name__)


def billing_required(*keys):
    """Like ``permission_required`` but lets administrators in while the workspace is paused for billing."""
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapper(*args, **kwargs):
            if current_user.needs_onboarding:
                return redirect(url_for("onboarding.start"))
            org = current_user.organization
            if org is None:
                abort(403)
            if org.is_suspended and not org.billing_locked and org.status != "cancelled":
                return redirect(url_for("dashboard.suspended"))
            if not current_user.has_any_permission(*keys):
                abort(403)
            return view(*args, **kwargs)
        return wrapper
    return decorator


def _csrf():
    if not EmptyForm().validate_on_submit():
        abort(400)


def _org():
    return current_user.organization


@bp.app_context_processor
def _ctx():
    def billing_banner():
        """(level, text) shown to billing administrators when action is needed."""
        if not current_user.is_authenticated or current_user.organization_id is None:
            return None
        if not current_user.has_permission("billing.manage"):
            return None
        org = current_user.organization
        sub = svc.subscription_for(org, create=False)
        if sub is not None and sub.status == "past_due" and sub.grace_until:
            return ("danger", f"Payment overdue — pay by {sub.grace_until:%d %b %Y} to keep your workspace.")
        return None
    return {"billing_banner": billing_banner, "PLANS": PLANS}


# ---------------------------------------------------------------- overview
@bp.route("/app/billing/")
@billing_required("billing.view", "billing.manage")
def index():
    org = _org()
    ov = svc.overview(org)
    db.session.commit()  # subscription row created on first visit
    sub = ov["sub"]
    form = PlanChoiceForm(plan=sub.pending_plan or sub.plan, interval=sub.pending_interval or sub.interval)
    dform = BillingDetailsForm(obj=sub)
    history = db.session.scalars(select(Invoice).order_by(Invoice.issue_date.desc(), Invoice.id.desc())
                                 .limit(50)).all()
    prices = {k: {"monthly": svc.period_price(k, "monthly"), "annual": svc.period_price(k, "annual")}
              for k in svc.SELF_SERVE}
    return render_template("billing/index.html", org=org, sub=sub, ov=ov, form=form, dform=dform, history=history,
                           prices=prices, vat=current_app.config["BILLING_VAT_REGISTERED"], efrm=EmptyForm(),
                           can_manage=current_user.has_permission("billing.manage"),
                           provider=provider.provider_name(), timedelta1=timedelta(days=1))


@bp.post("/app/billing/plan")
@billing_required("billing.manage")
def change_plan():
    form = PlanChoiceForm()
    if not form.validate_on_submit():
        flash("Choose a plan and how often to pay.", "danger")
        return redirect(url_for("billing.index"))
    org = _org()
    try:
        inv = svc.change_plan(current_user, org, form.plan.data, form.interval.data)
        db.session.commit()
    except svc.BillingError as e:
        db.session.rollback()
        flash(str(e), "danger")
        return redirect(url_for("billing.index"))
    sub = svc.subscription_for(org)
    if inv is not None:
        if inv.kind == "upgrade":
            flash(f"Pay GH₵ {inv.total:,.2f} to switch to {PLANS[inv.upgrade_to]['name']} straight away.", "info")
        else:
            flash(f"Pay GH₵ {inv.total:,.2f} to restart your {PLANS[inv.plan]['name']} subscription.", "info")
        return redirect(url_for("billing.invoice", iid=inv.id))
    if sub.pending_plan or sub.pending_interval:
        flash(f"Change scheduled: from {sub.current_period_end + timedelta(days=1):%d %b %Y} you'll be on "
              f"{PLANS[sub.pending_plan or sub.plan]['name']}, billed "
              f"{'yearly' if (sub.pending_interval or sub.interval) == 'annual' else 'monthly'}.", "success")
    else:
        flash(f"You're now on {PLANS[sub.plan]['name']}.", "success")
    return redirect(url_for("billing.index"))


@bp.post("/app/billing/details")
@billing_required("billing.manage")
def details():
    sub = svc.subscription_for(_org())
    form = BillingDetailsForm()
    if form.validate_on_submit():
        sub.billing_name = form.billing_name.data.strip()
        sub.billing_email = form.billing_email.data.strip().lower()
        sub.billing_address = (form.billing_address.data or "").strip() or None
        sub.customer_tin = (form.customer_tin.data or "").strip().upper() or None
        audit.record("billing.details_changed", target=_org(), organization_id=_org().id)
        db.session.commit()
        flash("Billing details saved. They appear on future invoices.", "success")
    else:
        flash(next(iter(e for errs in form.errors.values() for e in errs), "Check the billing details."), "danger")
    return redirect(url_for("billing.index") + "#details")


@bp.post("/app/billing/auto-renew")
@billing_required("billing.manage")
def toggle_auto_renew():
    _csrf()
    sub = svc.subscription_for(_org())
    sub.auto_renew = not sub.auto_renew
    audit.record("billing.auto_renew_changed", target=_org(), organization_id=_org().id,
                 details={"auto_renew": sub.auto_renew})
    db.session.commit()
    flash("Automatic card renewal is " + ("on." if sub.auto_renew else "off. We'll e-mail each invoice for you to pay."),
          "success")
    return redirect(url_for("billing.index"))


@bp.post("/app/billing/card/remove")
@billing_required("billing.manage")
def remove_card():
    _csrf()
    svc.remove_card(current_user, _org())
    db.session.commit()
    flash("Saved card removed.", "success")
    return redirect(url_for("billing.index"))


@bp.post("/app/billing/cancel")
@billing_required("billing.manage")
def cancel():
    _csrf()
    try:
        svc.cancel(current_user, _org())
        db.session.commit()
        flash("Your subscription will end at the close of the current period. You can change your mind until then.",
              "success")
    except svc.BillingError as e:
        flash(str(e), "danger")
    return redirect(url_for("billing.index"))


@bp.post("/app/billing/resume")
@billing_required("billing.manage")
def resume():
    _csrf()
    svc.resume(current_user, _org())
    db.session.commit()
    flash("Cancellation withdrawn — your subscription will renew as normal.", "success")
    return redirect(url_for("billing.index"))


# ---------------------------------------------------------------- invoices & payment
@bp.get("/app/billing/invoices/<int:iid>")
@billing_required("billing.view", "billing.manage")
def invoice(iid):
    inv = get_scoped_or_404(Invoice, iid)
    return render_template("billing/invoice.html", inv=inv, org=_org(), form=EmptyForm(),
                           can_manage=current_user.has_permission("billing.manage"), taxes=svc.TAXES,
                           print_mode=request.args.get("print") == "1")


@bp.get("/app/billing/invoices/<int:iid>.pdf")
@billing_required("billing.view", "billing.manage")
def invoice_pdf(iid):
    return _invoice_pdf_response(get_scoped_or_404(Invoice, iid))


def _invoice_pdf_response(inv):
    from flask import Response

    from app.services.pdf import invoice_pdf as build
    return Response(build(inv), mimetype="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{inv.number}.pdf"',
                             "Cache-Control": "no-store"})


def _csv_response(text, filename):
    from flask import Response
    return Response("\ufeff" + text, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


def _date_arg(name):
    try:
        return date.fromisoformat(request.args.get(name, "")) if request.args.get(name) else None
    except ValueError:
        abort(400)


@bp.get("/app/billing/invoices.csv")
@billing_required("billing.view", "billing.manage")
def invoices_csv():
    """Stage 20: the workspace's HRMaster+ invoices, to record as supplier bills."""
    from app.services import accounting
    start, end = _date_arg("from"), _date_arg("to")
    text = accounting.invoices_csv(accounting.invoice_query(start, end), platform=False)
    audit.record("billing.invoices_exported", target_type="Invoice", target_label="HRMaster+ invoices",
                 details={"from": start.isoformat() if start else None, "to": end.isoformat() if end else None},
                 commit=True)
    return _csv_response(text, "hrmaster-invoices.csv")


@bp.post("/app/billing/invoices/<int:iid>/pay")
@billing_required("billing.manage")
def pay(iid):
    _csrf()
    inv = get_scoped_or_404(Invoice, iid)
    try:
        payment = svc.start_checkout(current_user, inv, url_for("billing.callback", _external=True))
        db.session.commit()
    except svc.BillingError as e:
        db.session.commit()
        flash(f"Payment could not start: {e}", "danger")
        return redirect(url_for("billing.invoice", iid=inv.id))
    return redirect(payment.authorization_url)


def _payment_by_reference(ref):
    if not ref or len(ref) > 64:
        return None
    return db.session.scalar(select(Payment).where(Payment.reference == ref))


@bp.get("/app/billing/callback")
@billing_required("billing.view", "billing.manage")
def callback():
    """Paystack sends the payer back here; we verify with Paystack before giving value."""
    pay = _payment_by_reference(request.args.get("reference") or request.args.get("trxref"))
    if pay is None:
        abort(404)
    if pay.status == "pending":
        try:
            v = provider.verify(pay.reference)
            svc.apply_verification(pay, v, actor=current_user)
            db.session.commit()
        except provider.PaymentError as e:
            db.session.rollback()
            flash(f"We couldn't confirm the payment yet ({e}). If you were charged, it will show here shortly.",
                  "warning")
            return redirect(url_for("billing.invoice", iid=pay.invoice_id))
    if pay.status == "success":
        flash(f"Payment received — thank you. Invoice {pay.invoice.number} is paid.", "success")
    elif pay.status == "pending":
        flash("Your payment is still being processed. Mobile money can take a minute — this page will show "
              "it as paid once confirmed.", "info")
    else:
        flash(f"The payment did not go through: {pay.failure_reason or pay.status}. You can try again.", "danger")
    return redirect(url_for("billing.invoice", iid=pay.invoice_id))


@bp.route("/app/billing/test-checkout/<reference>", methods=["GET", "POST"])
@billing_required("billing.manage")
def fake_checkout(reference):
    """Development/test stand-in for Paystack's hosted checkout. Not available with real payments."""
    if provider.provider_name() != "fake":
        abort(404)
    try:
        provider._forbid_fake_in_production()  # noqa: SLF001
    except provider.PaymentError:
        abort(404)
    pay = _payment_by_reference(reference)
    if pay is None or pay.status != "pending":
        abort(404)
    if request.method == "POST":
        _csrf()
        outcome = request.form.get("outcome")
        if outcome in ("card", "momo", "card_save"):
            channel = "mobile_money" if outcome == "momo" else "card"
            auth = None
            if outcome == "card_save":
                auth = {"authorization_code": "AUTH_test", "last4": "4081", "brand": "visa", "exp": "12/2030",
                        "email": current_user.email}
            v = provider.Verification(reference, "success", pay.amount, "GHS", channel,
                                      "MTN •••• 1222" if outcome == "momo" else "Visa •••• 4081", auth)
        else:
            v = provider.Verification(reference, "failed", pay.amount, "GHS", "card", None, None, "Declined")
        svc.apply_verification(pay, v, actor=current_user)
        db.session.commit()
        return redirect(url_for("billing.callback", reference=reference))
    return render_template("billing/test_checkout.html", pay=pay, form=EmptyForm())


# ---------------------------------------------------------------- Paystack webhook
@bp.post("/billing/webhooks/paystack")
@csrf.exempt
def paystack_webhook():
    raw = request.get_data(cache=False)
    ok = provider.valid_signature(raw, request.headers.get("x-paystack-signature"))
    try:
        body = json.loads(raw.decode() or "{}")
    except ValueError:
        body = {}
    data = body.get("data") or {}
    event = BillingEvent(provider="paystack", event=str(body.get("event") or "unknown")[:60],
                         reference=str(data.get("reference") or "")[:64] or None, signature_valid=ok)
    db.session.add(event)
    if not ok:
        event.outcome = "rejected: bad signature"
        db.session.commit()
        return {"status": "invalid signature"}, 401
    if event.event != "charge.success" or not event.reference:
        event.outcome = "ignored"
        db.session.commit()
        return {"status": "ignored"}, 200
    pay = db.session.scalar(select(Payment).where(Payment.reference == event.reference)
                            .execution_options(skip_tenant_filter=True))
    if pay is None:
        event.outcome = "unknown reference"
        db.session.commit()
        return {"status": "unknown reference"}, 200
    set_tenant(pay.organization_id)
    try:
        paid = svc.apply_verification(pay, provider._verification_from(data, pay.reference))  # noqa: SLF001
        event.outcome = "invoice paid" if paid else f"payment {pay.status}"
        db.session.commit()
    finally:
        clear_tenant()
    return {"status": "ok"}, 200


# ---------------------------------------------------------------- platform staff
@bp.get("/platform/billing")
@permission_required("platform.billing")
def platform_index():
    invoices = db.session.scalars(select(Invoice).order_by(Invoice.issue_date.desc(), Invoice.id.desc()).limit(200)
                                  .execution_options(skip_tenant_filter=True)).all()
    orgs = {o.id: o for o in db.session.scalars(select(Organization))}
    paid = [i for i in invoices if i.status == "paid"]
    open_ = [i for i in invoices if i.status == "open"]
    return render_template("billing/platform.html", invoices=invoices, orgs=orgs,
                           paid_total=sum((i.total for i in paid), 0), open_total=sum((i.total for i in open_), 0),
                           events=db.session.scalars(select(BillingEvent).order_by(BillingEvent.id.desc())
                                                     .limit(20)).all(), form=EmptyForm())


@bp.route("/platform/billing/invoices/<int:iid>", methods=["GET", "POST"])
@permission_required("platform.billing")
def platform_invoice(iid):
    inv = db.session.scalar(select(Invoice).where(Invoice.id == iid).execution_options(skip_tenant_filter=True)) \
        or abort(404)
    org = db.session.get(Organization, inv.organization_id)
    form = ManualPaymentForm()
    form.channel.choices = opts([("bank_transfer", "Bank transfer"), ("cheque", "Cheque"), ("cash", "Cash"),
                                 ("mobile_money", "Mobile money (outside Paystack)")])
    if form.validate_on_submit():
        set_tenant(org.id)
        try:
            svc.record_manual_payment(current_user, inv, channel=form.channel.data, reference_note=form.note.data)
            db.session.commit()
            flash(f"Invoice {inv.number} marked as paid.", "success")
        except svc.BillingError as e:
            db.session.rollback()
            flash(str(e), "danger")
        finally:
            clear_tenant()
        return redirect(url_for("billing.platform_invoice", iid=inv.id))
    return render_template("billing/invoice.html", inv=inv, org=org, form=EmptyForm(), mform=form, platform=True,
                           can_manage=False, taxes=svc.TAXES, print_mode=False)


@bp.get("/platform/billing/invoices/<int:iid>.pdf")
@permission_required("platform.billing")
def platform_invoice_pdf(iid):
    inv = db.session.scalar(select(Invoice).where(Invoice.id == iid).execution_options(skip_tenant_filter=True)) \
        or abort(404)
    return _invoice_pdf_response(inv)


@bp.get("/platform/billing/invoices.csv")
@permission_required("platform.billing")
def platform_invoices_csv():
    """Stage 20: all invoices with VAT, NHIL and GETFund, for the VAT return. ?from=&to= on the issue date."""
    from app.services import accounting
    start, end = _date_arg("from"), _date_arg("to")
    text = accounting.invoices_csv(accounting.invoice_query(start, end, platform=True), platform=True)
    audit.record("billing.invoices_exported", target_type="Invoice", target_label="All invoices",
                 details={"from": start.isoformat() if start else None, "to": end.isoformat() if end else None},
                 commit=True)
    suffix = f"-{start:%Y%m%d}-{end:%Y%m%d}" if start and end else ""
    return _csv_response(text, f"hrmaster-invoices{suffix}.csv")


@bp.post("/platform/billing/invoices/<int:iid>/void")
@permission_required("platform.billing")
def platform_void(iid):
    _csrf()
    inv = db.session.scalar(select(Invoice).where(Invoice.id == iid).execution_options(skip_tenant_filter=True)) \
        or abort(404)
    set_tenant(inv.organization_id)
    try:
        svc.void_invoice(current_user, inv, request.form.get("reason") or "Voided by HRMaster+")
        db.session.commit()
        flash(f"Invoice {inv.number} voided.", "success")
    except svc.BillingError as e:
        db.session.rollback()
        flash(str(e), "danger")
    finally:
        clear_tenant()
    return redirect(url_for("billing.platform_invoice", iid=inv.id))


@bp.post("/platform/organizations/<int:org_id>/billing")
@permission_required("platform.billing")
def platform_org_billing(org_id):
    """Extend a trial or set the agreed Enterprise price."""
    _csrf()
    org = db.session.get(Organization, org_id) or abort(404)
    set_tenant(org.id)
    try:
        sub = svc.subscription_for(org)
        action = request.form.get("action")
        if action == "extend_trial":
            days = max(1, min(90, int(request.form.get("days") or 14)))
            from app.models import utcnow
            base = max(org._trial_end() or utcnow(), utcnow())  # noqa: SLF001
            org.trial_ends_at = base + timedelta(days=days)
            if sub.current_period_end is None:
                org.status, sub.status, sub.grace_until = "trialing", "trialing", None
                org.suspension_kind = org.suspended_at = org.suspended_reason = None
                for inv in svc.open_invoices(org.id):
                    svc.void_invoice(current_user, inv, "Trial extended")
            audit.record("billing.trial_extended", target=org, organization_id=None, details={"days": days})
            flash(f"Trial extended by {days} days.", "success")
        elif action == "enterprise":
            from decimal import Decimal, InvalidOperation
            try:
                price = Decimal(request.form.get("price") or "0")
            except InvalidOperation:
                price = Decimal(0)
            if price <= 0:
                flash("Enter the agreed monthly price.", "danger")
            else:
                sub.custom_monthly_price = price
                sub.plan = org.plan = "enterprise"
                audit.record("billing.enterprise_price_set", target=org, organization_id=None,
                             details={"monthly": str(price)})
                flash(f"{org.name} is on Enterprise at GH₵ {price:,.2f} a month.", "success")
        db.session.commit()
    finally:
        clear_tenant()
    return redirect(url_for("platform.organization", org_id=org.id))


# ---------------------------------------------------------------- CLI
@bp.cli.command("run")
@click.option("--date", "on", default=None, help="Run as if today were YYYY-MM-DD.")
def run_cmd(on):
    """Daily billing: invoices, saved-card renewals, reminders, grace and suspension."""
    summary = svc.run_daily(date.fromisoformat(on) if on else None)
    for slug, acts in summary.items():
        click.echo(f"{slug}: {', '.join(acts)}")
    click.echo(f"Billing run complete: {len(summary)} organization(s) with actions.")
