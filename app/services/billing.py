"""Billing & subscriptions (Stage 18).

Model
* **Trial** — a new workspace gets ``TRIAL_DAYS`` (14). During the trial an administrator can switch freely
  between Starter, Professional and Business to try them; nothing is charged.
* **Paid plans** — monthly or yearly (yearly = 10 × monthly, i.e. two months free). Prices exclude VAT.
  Enterprise is priced by agreement (platform staff set the monthly price).
* **Invoices** — issued in GH₵ for each period, 7 days before it starts (or when the trial ends), with VAT 15%,
  NHIL 2.5% and GETFund 2.5% on the same base (VAT Act, 2025, Act 1151, effective 1 January 2026: 20% in
  total). Paying the invoice starts or extends the period.
* **Payment** — Paystack checkout (card or mobile money). A reusable card can be saved for automatic renewal;
  mobile money is paid per invoice (Paystack renews only cards automatically).
* **Upgrades** take effect when the pro-rated difference is paid; **downgrades** start at the next renewal and
  are refused if the organization has more employees than the smaller plan allows.
* **Non-payment** — after the period (or trial) ends unpaid there is a grace period (``BILLING_GRACE_DAYS``,
  7); then the workspace is suspended *for billing*: administrators can still sign in and pay, which
  reactivates it at once. No data is deleted.

``run_daily(today)`` (``flask billing run``, daily cron) issues invoices, charges saved cards, sends
reminders and applies grace/suspension.
"""
import secrets
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from flask import current_app
from sqlalchemy import func, select

from app.extensions import db
from app.models import Employee, Invoice, Notification, Organization, Payment, Subscription, User, utcnow
from app.models.employee import CURRENT_STATUSES
from app.models.organization import (PLANS, STATUS_ACTIVE, STATUS_CANCELLED, STATUS_SUSPENDED, STATUS_TRIALING)
from app.services import audit
from app.services import payments as provider

SELF_SERVE = ("starter", "professional", "business")
PLAN_ORDER = {"starter": 1, "professional": 2, "business": 3, "enterprise": 4}
TAXES = (("vat", "VAT", Decimal("0.15")), ("nhil", "NHIL", Decimal("0.025")), ("getfund", "GETFund Levy",
                                                                                  Decimal("0.025")))
ANNUAL_MONTHS = 10
ISSUE_AHEAD_DAYS = 7
CENT = Decimal("0.01")


class BillingError(ValueError):
    pass


def money(x):
    return Decimal(x).quantize(CENT, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------- prices, taxes, limits
def monthly_price(plan, sub=None):
    if plan == "enterprise":
        return money(sub.custom_monthly_price) if sub is not None and sub.custom_monthly_price else None
    return money(PLANS[plan]["price_ghs"])


def period_price(plan, interval, sub=None):
    m = monthly_price(plan, sub)
    if m is None:
        return None
    return money(m * (ANNUAL_MONTHS if interval == "annual" else 1))


def taxes(subtotal):
    """{"vat", "nhil", "getfund"} on the same taxable value (Act 1151)."""
    if not current_app.config.get("BILLING_VAT_REGISTERED", True):
        return {k: Decimal("0.00") for k, _, _ in TAXES}
    return {k: money(Decimal(subtotal) * rate) for k, _, rate in TAXES}


def employee_limit(org):
    """Plan limit on current employees. During the trial every self-serve plan can be tried, so the
    largest one (Business, 300) applies; choosing a smaller plan later checks the real count."""
    if org.status == STATUS_TRIALING:
        return PLANS["business"]["max_employees"]
    return PLANS.get(org.plan, PLANS["starter"])["max_employees"]


def employee_count(org_id):
    return db.session.scalar(select(func.count(Employee.id)).where(
        Employee.organization_id == org_id, Employee.employment_status.in_(CURRENT_STATUSES))
        .execution_options(skip_tenant_filter=True)) or 0


class LimitError(BillingError):
    pass


def check_employee_limit(org, adding=1):
    """Raise ``LimitError`` if adding ``adding`` current employees would exceed the plan."""
    limit = employee_limit(org)
    if limit is None:
        return
    n = employee_count(org.id)
    if n + adding > limit:
        raise LimitError(f"Your {org.plan_info['name']} plan covers up to {limit} employees and you have {n}. "
                         "Upgrade your plan under Billing to add more.")


# ---------------------------------------------------------------- periods
def _add_months(d, n):
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    from calendar import monthrange
    return date(y, m, min(d.day, monthrange(y, m)[1]))


def period_for(start, interval):
    """(start, last day covered)."""
    end = _add_months(start, 12 if interval == "annual" else 1) - timedelta(days=1)
    return start, end


# ---------------------------------------------------------------- subscription & snapshots
def subscription_for(org, create=True):
    sub = db.session.scalar(select(Subscription).where(Subscription.organization_id == org.id)
                            .execution_options(skip_tenant_filter=True))
    if sub is None and create:
        sub = Subscription(organization_id=org.id, plan=org.plan, interval="monthly",
                           status="trialing" if org.status == STATUS_TRIALING else "active",
                           billing_email=org.email, billing_name=org.name, billing_address=org.address,
                           auto_renew=True, cancel_at_period_end=False)
        db.session.add(sub)
        db.session.flush()
    return sub


def seller():
    c = current_app.config
    return {"name": c["BILLING_SELLER_NAME"], "address": c["BILLING_SELLER_ADDRESS"], "tin": c["BILLING_SELLER_TIN"],
            "email": c["BILLING_SELLER_EMAIL"], "vat_registered": bool(c.get("BILLING_VAT_REGISTERED", True))}


def bill_to(org, sub):
    return {"name": sub.billing_name or org.name, "address": sub.billing_address or org.address or "",
            "email": sub.billing_email or org.email or "", "tin": sub.customer_tin or ""}


def billing_admins(org_id):
    users = db.session.scalars(select(User).where(User.organization_id == org_id, User.active.is_(True))
                               .execution_options(skip_tenant_filter=True))
    return [u for u in users if u.has_permission("billing.manage")]


def _notify_admins(org_id, title, body, link="/app/billing/", once_per_days=None):
    from app.services.notifications import notify
    for u in billing_admins(org_id):
        if once_per_days:
            since = utcnow() - timedelta(days=once_per_days)
            if db.session.scalar(select(Notification.id).where(Notification.user_id == u.id,
                                                               Notification.title == title,
                                                               Notification.created_at >= since)
                                 .execution_options(skip_tenant_filter=True)):
                continue
        notify(u, title, body, link=link, icon="credit-card", category="billing")


# ---------------------------------------------------------------- invoices
def _next_number(year):
    prefix = f"HRM-{year}-"
    last = db.session.scalar(select(func.max(Invoice.number)).where(Invoice.number.like(prefix + "%"))
                             .execution_options(skip_tenant_filter=True))
    n = int(last.rsplit("-", 1)[1]) + 1 if last else 1
    return f"{prefix}{n:06d}"


def issue_invoice(org, sub, *, plan, interval, period_start, period_end, lines, kind="subscription",
                  issue_date=None, due_date=None, upgrade_to=None, applies_period=True):
    issue_date = issue_date or date.today()
    subtotal = money(sum((Decimal(str(ln["amount"])) for ln in lines), Decimal(0)))
    tx = taxes(subtotal)
    inv = Invoice(organization_id=org.id, number=_next_number(issue_date.year), kind=kind, status="open", plan=plan,
                  interval=interval, period_start=period_start, period_end=period_end, issue_date=issue_date,
                  due_date=due_date or max(issue_date, period_start), currency="GHS", lines=lines,
                  subtotal=subtotal, total=money(subtotal + sum(tx.values())), bill_to=bill_to(org, sub),
                  seller=seller(), upgrade_to=upgrade_to, applies_period=applies_period, **tx)
    db.session.add(inv)
    db.session.flush()
    audit.record("billing.invoice_issued", target=inv, target_label=inv.number, organization_id=org.id,
                 details={"total": str(inv.total), "kind": kind, "plan": plan, "interval": interval})
    return inv


def period_invoice(org, sub, start, plan=None, interval=None, issue_date=None):
    plan, interval = plan or sub.plan, interval or sub.interval
    price = period_price(plan, interval, sub)
    if price is None:
        raise BillingError("The Enterprise price has not been agreed yet. Contact HRMaster+ sales.")
    p_start, p_end = period_for(start, interval)
    label = f"HRMaster+ {PLANS[plan]['name']} — {'yearly' if interval == 'annual' else 'monthly'} subscription, " \
            f"{p_start:%d %b %Y} to {p_end:%d %b %Y}"
    return issue_invoice(org, sub, plan=plan, interval=interval, period_start=p_start, period_end=p_end,
                         lines=[{"description": label, "quantity": 1, "unit_price": str(price), "amount": str(price)}],
                         issue_date=issue_date)


def open_invoices(org_id):
    return list(db.session.scalars(select(Invoice).where(Invoice.organization_id == org_id, Invoice.status == "open")
                                   .order_by(Invoice.due_date).execution_options(skip_tenant_filter=True)))


def void_invoice(actor, inv, reason):
    if inv.status != "open":
        raise BillingError("Only open invoices can be voided.")
    inv.status, inv.voided_at, inv.void_reason = "void", utcnow(), (reason or "").strip()[:300] or "Voided"
    audit.record("billing.invoice_voided", target=inv, target_label=inv.number, organization_id=inv.organization_id,
                 actor=actor, details={"reason": inv.void_reason})


# ---------------------------------------------------------------- plan changes
def change_plan(actor, org, plan, interval, today=None):
    """Trial: switch freely. Paid: upgrade now (pro-rated invoice) or downgrade at renewal.

    Returns an invoice to pay (upgrades), or None."""
    today = today or date.today()
    sub = subscription_for(org)
    if plan not in SELF_SERVE or interval not in ("monthly", "annual"):
        raise BillingError("Choose Starter, Professional or Business. Enterprise is arranged with our team.")
    limit = PLANS[plan]["max_employees"]
    count = employee_count(org.id)
    if limit is not None and count > limit:
        raise LimitError(f"You have {count} employees; {PLANS[plan]['name']} covers up to {limit}.")
    old = (sub.plan, sub.interval)
    if sub.status == "trialing" or sub.current_period_end is None:  # nothing paid yet: switch freely
        for inv in open_invoices(org.id):  # an unpaid end-of-trial invoice is re-issued for the new choice
            if inv.kind == "subscription":
                void_invoice(actor, inv, "Plan changed before payment")
        sub.plan, sub.interval, org.plan = plan, interval, plan
        sub.pending_plan = sub.pending_interval = None
        if sub.status == "past_due" or not org.trial_period_open:
            period_invoice(org, sub, today)
        _audit_change(actor, org, old, (plan, interval), "trial")
        return None
    if sub.status == "cancelled":  # starting again after a cancellation: a fresh period from today
        for inv in open_invoices(org.id):
            void_invoice(actor, inv, "Replaced on renewal")
        sub.plan, sub.interval, sub.cancel_at_period_end = plan, interval, False
        sub.pending_plan = sub.pending_interval = None
        inv = period_invoice(org, sub, today)
        _audit_change(actor, org, old, (plan, interval), "restart after cancellation")
        return inv
    if sub.status == "past_due":
        raise BillingError("Pay the open invoice first, then change plan.")
    if PLAN_ORDER[plan] > PLAN_ORDER[sub.plan]:
        if interval != sub.interval:
            sub.pending_interval = interval
        inv = upgrade_invoice(org, sub, plan, today)
        _audit_change(actor, org, old, (plan, interval), "upgrade requested")
        return inv
    # same or lower plan, or interval change: from the next renewal
    sub.pending_plan = plan if plan != sub.plan else None
    sub.pending_interval = interval if interval != sub.interval else None
    _audit_change(actor, org, old, (plan, interval), "scheduled for renewal")
    return None


def upgrade_invoice(org, sub, plan, today):
    for inv in open_invoices(org.id):
        if inv.kind == "upgrade":
            void_invoice(None, inv, "Replaced by a new upgrade")
    start, end = sub.current_period_start or today, sub.current_period_end or today
    total_days = (end - start).days + 1
    left = max(1, (end - today).days + 1)
    old_p, new_p = period_price(sub.plan, sub.interval, sub), period_price(plan, sub.interval, sub)
    charge = money((new_p - old_p) * Decimal(left) / Decimal(total_days))
    label = (f"Upgrade from {PLANS[sub.plan]['name']} to {PLANS[plan]['name']}, {today:%d %b} – {end:%d %b %Y} "
             f"({left} of {total_days} days)")
    return issue_invoice(org, sub, plan=plan, interval=sub.interval, period_start=today, period_end=end,
                         lines=[{"description": label, "quantity": 1, "unit_price": str(charge),
                                 "amount": str(charge)}], kind="upgrade", upgrade_to=plan, applies_period=False,
                         due_date=today)


def _audit_change(actor, org, old, new, how):
    audit.record("billing.plan_changed", target=org, organization_id=org.id, actor=actor,
                 details={"from": "/".join(old), "to": "/".join(new), "how": how})


def cancel(actor, org):
    sub = subscription_for(org)
    if sub.status != "active":
        raise BillingError("Only an active paid subscription can be cancelled.")
    sub.cancel_at_period_end = True
    audit.record("billing.cancel_scheduled", target=org, organization_id=org.id, actor=actor,
                 details={"ends": sub.current_period_end.isoformat() if sub.current_period_end else None})


def resume(actor, org):
    sub = subscription_for(org)
    sub.cancel_at_period_end = False
    audit.record("billing.cancel_withdrawn", target=org, organization_id=org.id, actor=actor)


# ---------------------------------------------------------------- payments
def new_reference(inv):
    return f"HRM-{inv.id}-{secrets.token_hex(5)}"


def start_checkout(actor, inv, callback_url):
    if inv.status != "open":
        raise BillingError("This invoice is not open for payment.")
    org = db.session.get(Organization, inv.organization_id)
    sub = subscription_for(org)
    email = sub.billing_email or actor.email
    pay = Payment(organization_id=inv.organization_id, invoice_id=inv.id, reference=new_reference(inv),
                  provider=provider.provider_name(), method="checkout", amount=inv.total, currency="GHS",
                  status="pending", created_by_id=actor.id)
    db.session.add(pay)
    db.session.flush()
    try:
        pay.authorization_url = provider.initialize(
            reference=pay.reference, email=email, amount=inv.total, callback_url=callback_url,
            metadata={"invoice": inv.number, "organization_id": inv.organization_id, "payment_id": pay.id})
    except provider.PaymentError as e:
        pay.status, pay.failure_reason = "failed", str(e)[:300]
        raise BillingError(str(e)) from None
    audit.record("billing.checkout_started", target=inv, target_label=inv.number, organization_id=inv.organization_id,
                 actor=actor, details={"reference": pay.reference, "amount": str(inv.total)})
    return pay


def apply_verification(pay, v, actor=None):
    """Settle a payment from a provider verification. Idempotent. Returns True if the invoice is now paid."""
    if pay.status == "success":
        return True
    inv = pay.invoice
    if v.status != "success":
        if v.status in ("failed", "abandoned"):
            pay.status, pay.failure_reason = v.status, (v.message or v.status)[:300]
        return False
    if v.currency != "GHS" or money(v.amount) < money(inv.total):
        pay.status, pay.failure_reason = "failed", f"Amount mismatch: received {v.currency} {v.amount}"
        audit.record("billing.payment_mismatch", target=inv, target_label=inv.number,
                     organization_id=inv.organization_id, details={"reference": pay.reference,
                                                                   "received": str(v.amount), "due": str(inv.total)})
        return False
    pay.status, pay.paid_at, pay.channel, pay.channel_detail = "success", utcnow(), v.channel, v.detail
    org = db.session.get(Organization, inv.organization_id)
    sub = subscription_for(org)
    if v.authorization:
        sub.card = v.authorization
    _settle_invoice(org, sub, inv, actor, pay)
    return True


def _settle_invoice(org, sub, inv, actor, pay):
    if inv.status == "paid":
        return
    if inv.status == "void":  # paid after being voided (rare): reopen it rather than lose the money
        inv.voided_at = inv.void_reason = None
    inv.status, inv.paid_at = "paid", utcnow()
    if inv.kind == "upgrade" and inv.upgrade_to:
        sub.plan = org.plan = inv.upgrade_to
        sub.pending_plan = None
    elif inv.applies_period:
        sub.plan, sub.interval, org.plan = inv.plan, inv.interval, inv.plan
        sub.current_period_start, sub.current_period_end = inv.period_start, inv.period_end
        sub.pending_plan = sub.pending_interval = None
    sub.status, sub.grace_until = "active", None
    if org.status in (STATUS_TRIALING,) or org.billing_locked or org.status == STATUS_CANCELLED:
        org.status, org.suspended_at, org.suspended_reason, org.suspension_kind = STATUS_ACTIVE, None, None, None
    audit.record("billing.invoice_paid", target=inv, target_label=inv.number, organization_id=org.id, actor=actor,
                 details={"reference": pay.reference if pay else None, "amount": str(inv.total),
                          "method": pay.method if pay else None, "channel": pay.channel if pay else None})
    _notify_admins(org.id, f"Payment received — invoice {inv.number}",
                   f"GH₵ {inv.total:,.2f} received. Thank you!", link=f"/app/billing/invoices/{inv.id}")


def record_manual_payment(actor, inv, *, channel, reference_note):
    """Platform staff: bank transfer / cheque / cash received outside Paystack."""
    if inv.status != "open":
        raise BillingError("Only open invoices can be marked as paid.")
    pay = Payment(organization_id=inv.organization_id, invoice_id=inv.id,
                  reference=f"MAN-{inv.id}-{secrets.token_hex(4)}", provider="manual", method="manual",
                  amount=inv.total, currency="GHS", status="success", channel=channel,
                  channel_detail=(reference_note or "")[:120] or None, paid_at=utcnow(), created_by_id=actor.id)
    db.session.add(pay)
    db.session.flush()
    org = db.session.get(Organization, inv.organization_id)
    _settle_invoice(org, subscription_for(org), inv, actor, pay)
    return pay


def charge_saved_card(org, sub, inv):
    card = sub.card or {}
    if not card.get("authorization_code"):
        return None
    pay = Payment(organization_id=org.id, invoice_id=inv.id, reference=new_reference(inv),
                  provider=provider.provider_name(), method="saved_card", amount=inv.total, currency="GHS",
                  status="pending")
    db.session.add(pay)
    db.session.flush()
    try:
        v = provider.charge_saved_card(authorization=card, email=sub.billing_email or org.email, amount=inv.total,
                                       reference=pay.reference, metadata={"invoice": inv.number})
    except provider.PaymentError as e:
        pay.status, pay.failure_reason = "failed", str(e)[:300]
        return pay
    apply_verification(pay, v)
    if pay.status != "success":
        _notify_admins(org.id, f"Card payment failed — invoice {inv.number}",
                       f"We could not charge {card.get('brand', 'your card')} •••• {card.get('last4', '')}: "
                       f"{pay.failure_reason}. Pay with another card or mobile money.",
                       link=f"/app/billing/invoices/{inv.id}")
    return pay


def remove_card(actor, org):
    sub = subscription_for(org)
    sub.card = None
    audit.record("billing.card_removed", target=org, organization_id=org.id, actor=actor)


# ---------------------------------------------------------------- daily run
def _suspend_for_billing(org, inv):
    org.status, org.suspended_at, org.suspension_kind = STATUS_SUSPENDED, utcnow(), "billing"
    org.suspended_reason = f"Invoice {inv.number} is unpaid." if inv else "Subscription unpaid."
    audit.record("org.suspended", target=org, organization_id=org.id, details={"reason": org.suspended_reason,
                                                                               "kind": "billing"})
    _notify_admins(org.id, "Workspace paused for non-payment",
                   "Your team can't use HRMaster+ until the open invoice is paid. Pay now to reactivate at once.")


def run_for_org(org, today):
    """One organization's billing day. Returns a short list of actions taken."""
    actions = []
    if org.status == STATUS_SUSPENDED and org.suspension_kind != "billing":
        return actions  # suspended by platform staff: billing pauses too
    sub = subscription_for(org)
    grace = current_app.config["BILLING_GRACE_DAYS"]
    if sub.status == "trialing":
        end = org._trial_end().date() if org.trial_ends_at else today
        days_left = (end - today).days
        if 0 < days_left <= 3:
            _notify_admins(org.id, "Your free trial ends soon",
                           f"Your trial ends on {end:%d %b %Y}. Choose a plan and pay to keep using HRMaster+.",
                           once_per_days=7)
        if end < today:
            if not open_invoices(org.id):
                try:
                    period_invoice(org, sub, today)
                    actions.append("trial invoice")
                except BillingError:
                    actions.append("enterprise price missing")
            sub.status, sub.grace_until = "past_due", today + timedelta(days=grace)
            _notify_admins(org.id, "Your free trial has ended",
                           f"Pay the first invoice by {sub.grace_until:%d %b %Y} to keep your workspace.")
    elif sub.status == "active" and sub.current_period_end:
        if sub.cancel_at_period_end and sub.current_period_end < today:
            sub.status, org.status = "cancelled", STATUS_CANCELLED
            org.suspension_kind = "billing"
            audit.record("billing.cancelled", target=org, organization_id=org.id)
            actions.append("cancelled")
            return actions
        next_start = sub.current_period_end + timedelta(days=1)
        if not sub.cancel_at_period_end and (next_start - today).days <= ISSUE_AHEAD_DAYS:
            renewal = db.session.scalar(select(Invoice).where(
                Invoice.organization_id == org.id, Invoice.kind == "subscription", Invoice.period_start == next_start,
                Invoice.status != "void").execution_options(skip_tenant_filter=True))
            if renewal is None:
                renewal = period_invoice(org, sub, next_start, plan=sub.pending_plan or sub.plan,
                                         interval=sub.pending_interval or sub.interval, issue_date=today)
                actions.append("renewal invoice")
                _notify_admins(org.id, f"Invoice {renewal.number} issued",
                               f"GH₵ {renewal.total:,.2f} for {renewal.period_start:%d %b} – "
                               f"{renewal.period_end:%d %b %Y}."
                               + (" It will be charged to your saved card." if sub.card and sub.auto_renew else
                                  " Pay by card or mobile money."), link=f"/app/billing/invoices/{renewal.id}")
            if renewal.status == "open" and next_start <= today and sub.card and sub.auto_renew:
                pay = charge_saved_card(org, sub, renewal)
                actions.append(f"card {pay.status if pay else 'none'}")
        if sub.current_period_end < today and sub.status == "active":
            sub.status, sub.grace_until = "past_due", today + timedelta(days=grace)
            _notify_admins(org.id, "Your subscription payment is overdue",
                           f"Pay by {sub.grace_until:%d %b %Y} to avoid a pause in service.")
            actions.append("past due")
    if sub.status == "past_due" and sub.grace_until and sub.grace_until < today and not org.is_suspended:
        inv = (open_invoices(org.id) or [None])[0]
        _suspend_for_billing(org, inv)
        actions.append("suspended")
    elif sub.status == "past_due" and not org.is_suspended:
        for inv in open_invoices(org.id):
            _notify_admins(org.id, f"Invoice {inv.number} is unpaid",
                           f"GH₵ {inv.total:,.2f} — pay by {sub.grace_until:%d %b %Y} to keep your workspace.",
                           link=f"/app/billing/invoices/{inv.id}", once_per_days=3)
            break
    return actions


def run_daily(today=None):
    from app.tenancy import clear_tenant, set_tenant
    today = today or date.today()
    summary = {}
    for org in db.session.scalars(select(Organization).order_by(Organization.id)
                                  .execution_options(skip_tenant_filter=True)).all():
        set_tenant(org.id)
        try:
            acts = run_for_org(org, today)
            db.session.commit()
            if acts:
                summary[org.slug] = acts
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Billing run failed for %s", org.slug)
            summary[org.slug] = ["error"]
        finally:
            clear_tenant()
    return summary


def overview(org):
    sub = subscription_for(org)
    return {"sub": sub, "open": open_invoices(org.id), "employees": employee_count(org.id),
            "limit": employee_limit(org)}

