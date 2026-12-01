"""Stage 18: billing & subscriptions — trial, invoices with Ghana VAT, Paystack checkout/webhooks (fake and
mocked), renewals with saved cards, upgrades/downgrades, grace and billing suspension, employee limits,
platform tools and tenant isolation."""
import hashlib
import hmac
import html
import json
import re
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.extensions import db
from app.models import (AuditLog, BillingEvent, Employee, Invoice, Notification, Organization, Payment,
                        Subscription, utcnow)
from app.services import billing as svc
from app.services import payments as provider
from tests.conftest import member_client
from tests.test_platform import make_superadmin

TODAY = date.today()


def _main(resp):
    return html.unescape(resp.get_data(as_text=True).split('id="main"', 1)[-1])


def _get(app, model, *where):
    with app.app_context():
        rows = db.session.scalars(db.select(model).where(*where).order_by(model.id)
                                  .execution_options(skip_tenant_filter=True)).all()
        for r in rows:
            db.session.expunge(r)
        return rows


def _org(app, org_id):
    with app.app_context():
        o = db.session.get(Organization, org_id)
        db.session.expunge(o)
        return o


def _set_org(app, org_id, **kw):
    with app.app_context():
        o = db.session.get(Organization, org_id)
        for k, v in kw.items():
            setattr(o, k, v)
        db.session.commit()


def _end_trial(app, org_id, days_ago=1):
    _set_org(app, org_id, trial_ends_at=utcnow() - timedelta(days=days_ago))


def _run(app, on=TODAY):
    out = app.test_cli_runner().invoke(args=["billing", "run", "--date", on.isoformat()])
    assert out.exit_code == 0, out.output
    return out.output


def _pay(client, inv_id, outcome="card"):
    """Go through the (test) checkout. Returns the final invoice page."""
    r = client.post(f"/app/billing/invoices/{inv_id}/pay")
    assert r.status_code == 302 and "/app/billing/test-checkout/" in r.headers["Location"], r.headers.get("Location")
    ref = r.headers["Location"].rsplit("/", 1)[1]
    assert client.get(f"/app/billing/test-checkout/{ref}").status_code == 200
    return client.post(f"/app/billing/test-checkout/{ref}", data={"outcome": outcome}, follow_redirects=True)


def _activate(app, ca, org, plan="professional", interval="monthly"):
    """Trial → choose plan → trial ends → pay first invoice (saving the card)."""
    ca.post("/app/billing/plan", data={"plan": plan, "interval": interval})
    _end_trial(app, org)
    _run(app)
    (inv,) = _get(app, Invoice, Invoice.organization_id == org, Invoice.status == "open")
    _pay(ca, inv.id, "card_save")
    return inv


# ---------------------------------------------------------------- access & trial
def test_billing_page_access_and_navigation(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    r = ca.get("/app/billing/")
    page = _main(r)
    assert r.status_code == 200 and "Free trial" in page and "Choose your plan" in page
    assert 'href="/app/billing/"' in ca.get("/app/").get_data(as_text=True)
    assert member_client(app, "efua@alpha.example.com").get("/app/billing/").status_code == 403
    from tests.conftest import add_member
    add_member(app, org, "fin@alpha.example.com", "finance_officer")
    fin = member_client(app, "fin@alpha.example.com")
    r = fin.get("/app/billing/")
    assert r.status_code == 200 and "Choose your plan" not in _main(r)  # view only
    assert fin.post("/app/billing/plan", data={"plan": "business", "interval": "monthly"}).status_code == 403


def test_trial_plan_switching_is_free_and_unlocks_features(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    assert ca.get("/app/reports/").status_code == 402
    r = ca.post("/app/billing/plan", data={"plan": "business", "interval": "annual"}, follow_redirects=True)
    assert "You're now on Business" in _main(r)
    assert _org(app, org).plan == "business" and ca.get("/app/reports/").status_code == 200
    assert _get(app, Invoice) == []  # nothing charged during the trial
    (sub,) = _get(app, Subscription, Subscription.organization_id == org)
    assert (sub.plan, sub.interval, sub.status) == ("business", "annual", "trialing")


# ---------------------------------------------------------------- invoices, taxes, checkout
def test_trial_end_issues_invoice_with_ghana_vat_and_payment_activates(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    ca.post("/app/billing/plan", data={"plan": "professional", "interval": "monthly"})
    _end_trial(app, org)
    assert "trial invoice" in _run(app)
    (inv,) = _get(app, Invoice, Invoice.organization_id == org)
    assert re.fullmatch(rf"HRM-{TODAY.year}-\d{{6}}", inv.number)
    assert (inv.subtotal, inv.vat, inv.nhil, inv.getfund, inv.total) == \
        (Decimal("350.00"), Decimal("52.50"), Decimal("8.75"), Decimal("8.75"), Decimal("420.00"))
    assert inv.bill_to["name"] == "Alpha School" and inv.seller["vat_registered"] is True
    (sub,) = _get(app, Subscription, Subscription.organization_id == org)
    assert sub.status == "past_due" and sub.grace_until == TODAY + timedelta(days=7)
    page = _main(ca.get(f"/app/billing/invoices/{inv.id}"))
    assert "Tax invoice" in page and "VAT 15%" in page and "NHIL 2.5%" in page and "GETFund Levy 2.5%" in page
    assert "Act 1151" in page and "420.00" in page
    assert "Payment overdue" in _main(ca.get("/app/"))  # banner for billing admins
    r = _pay(ca, inv.id, "card_save")
    assert "Payment received" in _main(r)
    (inv,) = _get(app, Invoice, Invoice.id == inv.id)
    (sub,) = _get(app, Subscription, Subscription.organization_id == org)
    (pay,) = _get(app, Payment, Payment.invoice_id == inv.id)
    assert inv.status == "paid" and pay.status == "success" and pay.channel == "card"
    assert sub.status == "active" and sub.current_period_start == TODAY
    assert sub.current_period_end == svc.period_for(TODAY, "monthly")[1] and sub.card["last4"] == "4081"
    o = _org(app, org)
    assert o.status == "active" and o.plan == "professional"
    with app.app_context():
        actions = {a.action for a in db.session.scalars(db.select(AuditLog).where(AuditLog.organization_id == org)
                                                        .execution_options(skip_tenant_filter=True))}
    assert {"billing.invoice_issued", "billing.checkout_started", "billing.invoice_paid"} <= actions


def test_declined_and_mismatched_payments_leave_invoice_open(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _end_trial(app, org)
    _run(app)
    (inv,) = _get(app, Invoice, Invoice.organization_id == org)
    r = _pay(ca, inv.id, "decline")
    assert "did not go through" in _main(r)
    assert _get(app, Invoice, Invoice.id == inv.id)[0].status == "open"
    # a payment for less than the invoice total is refused
    with app.app_context():
        from app.tenancy import set_tenant
        set_tenant(org)
        i = db.session.get(Invoice, inv.id)
        p = Payment(organization_id=org, invoice_id=i.id, reference="HRM-short", provider="fake", amount=i.total)
        db.session.add(p)
        db.session.flush()
        assert svc.apply_verification(p, provider.Verification("HRM-short", "success", Decimal("10.00"), "GHS")) \
            is False
        assert p.status == "failed" and "mismatch" in p.failure_reason and i.status == "open"
        db.session.commit()


def test_grace_period_then_billing_suspension_and_reactivation_by_paying(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    efua = member_client(app, "efua@alpha.example.com")
    _end_trial(app, org)
    _run(app)
    _run(app, TODAY + timedelta(days=7))
    assert not _org(app, org).is_suspended  # still within grace
    assert "suspended" in _run(app, TODAY + timedelta(days=8))
    o = _org(app, org)
    assert o.billing_locked and "unpaid" in o.suspended_reason
    r = efua.get("/app/", follow_redirects=True)
    assert "paused for non-payment" in _main(r) and "Ask your organization administrator" in _main(r)
    assert ca.get("/app/employees/", follow_redirects=True).request.path == "/app/suspended"
    assert ca.get("/app/billing/").status_code == 200  # admins can still pay
    (inv,) = _get(app, Invoice, Invoice.organization_id == org)
    _pay(ca, inv.id, "momo")
    o = _org(app, org)
    assert o.status == "active" and not o.is_suspended
    assert _get(app, Payment, Payment.invoice_id == inv.id)[-1].channel == "mobile_money"
    assert efua.get("/app/").status_code == 200


# ---------------------------------------------------------------- renewals
def test_renewal_invoice_and_automatic_card_charge(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _activate(app, ca, org)
    (sub,) = _get(app, Subscription, Subscription.organization_id == org)
    end = sub.current_period_end
    assert "renewal invoice" not in _run(app, end - timedelta(days=10))
    assert "renewal invoice" in _run(app, end - timedelta(days=6))
    renewal = _get(app, Invoice, Invoice.organization_id == org, Invoice.status == "open")[0]
    assert renewal.period_start == end + timedelta(days=1)
    assert "card success" in _run(app, end + timedelta(days=1))
    (sub,) = _get(app, Subscription, Subscription.organization_id == org)
    assert sub.current_period_start == end + timedelta(days=1) and sub.status == "active"
    assert _get(app, Invoice, Invoice.id == renewal.id)[0].status == "paid"
    assert _get(app, Payment, Payment.invoice_id == renewal.id)[0].method == "saved_card"


def test_failed_card_renewal_goes_past_due_and_notifies(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _activate(app, ca, org)
    with app.app_context():
        s = db.session.scalar(db.select(Subscription).where(Subscription.organization_id == org)
                              .execution_options(skip_tenant_filter=True))
        s.card = {**s.card, "authorization_code": "AUTH_decline"}
        end = s.current_period_end
        db.session.commit()
    _run(app, end - timedelta(days=3))
    out = _run(app, end + timedelta(days=1))
    assert "card failed" in out and "past due" in out
    (sub,) = _get(app, Subscription, Subscription.organization_id == org)
    assert sub.status == "past_due"
    titles = [n.title for n in _get(app, Notification, Notification.organization_id == org)]
    assert any(t.startswith("Card payment failed") for t in titles)
    assert any(t == "Your subscription payment is overdue" for t in titles)


# ---------------------------------------------------------------- plan changes & limits
def test_upgrade_is_prorated_and_downgrade_waits_for_renewal(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _activate(app, ca, org)
    (sub,) = _get(app, Subscription, Subscription.organization_id == org)
    with app.app_context():
        from app.tenancy import set_tenant
        set_tenant(org)
        o = db.session.get(Organization, org)
        start, end = sub.current_period_start, sub.current_period_end
        mid = start + timedelta(days=(end - start).days // 2)
        inv = svc.change_plan(None, o, "business", "monthly", today=mid)
        total_days, left = (end - start).days + 1, (end - mid).days + 1
        expected = svc.money(Decimal(400) * left / total_days)
        assert inv.kind == "upgrade" and inv.subtotal == expected
        assert inv.total == inv.subtotal + inv.vat + inv.nhil + inv.getfund  # each tax rounded on its own
        assert o.plan == "professional"  # not until paid
        iid = inv.id
        db.session.commit()
    _pay(ca, iid)
    assert _org(app, org).plan == "business"
    (sub2,) = _get(app, Subscription, Subscription.organization_id == org)
    assert sub2.current_period_end == end  # an upgrade does not move the renewal date
    r = ca.post("/app/billing/plan", data={"plan": "starter", "interval": "annual"}, follow_redirects=True)
    assert "Change scheduled" in _main(r) and _org(app, org).plan == "business"
    _run(app, end - timedelta(days=2))
    renewal = _get(app, Invoice, Invoice.organization_id == org, Invoice.status == "open")[0]
    assert (renewal.plan, renewal.interval, renewal.subtotal) == ("starter", "annual", Decimal("1500.00"))


def test_employee_limits(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    with app.app_context():
        for i in range(26):
            db.session.add(Employee(organization_id=org, employee_number=f"LIM{i:03d}", first_name="Staff",
                                    last_name=f"No{i}", hire_date=date(2024, 1, 1), employment_type="permanent",
                                    employment_status="active"))
        db.session.commit()
        count = svc.employee_count(org)
    assert count >= 26
    r = ca.post("/app/billing/plan", data={"plan": "starter", "interval": "monthly"}, follow_redirects=True)
    assert f"You have {count} employees; Starter covers up to 25" in _main(r)
    ca.post("/app/billing/plan", data={"plan": "professional", "interval": "monthly"})
    _end_trial(app, org)
    _run(app)
    (inv,) = _get(app, Invoice, Invoice.organization_id == org)
    _pay(ca, inv.id)
    with app.app_context():
        for i in range(100 - count):
            db.session.add(Employee(organization_id=org, employee_number=f"MORE{i:03d}", first_name="More",
                                    last_name=f"No{i}", hire_date=date(2024, 1, 1), employment_type="permanent",
                                    employment_status="active"))
        db.session.commit()
    r = ca.post("/app/employees/new", data={"first_name": "One", "last_name": "Toomany", "gender": "female",
                                            "employment_type": "permanent", "hire_date": TODAY.isoformat()})
    assert "Professional plan covers up to 100 employees" in _main(r)


def test_cancel_at_period_end_then_restart(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _activate(app, ca, org)
    r = ca.post("/app/billing/cancel", follow_redirects=True)
    assert "will end at the close" in _main(r)
    (sub,) = _get(app, Subscription, Subscription.organization_id == org)
    assert "renewal invoice" not in _run(app, sub.current_period_end - timedelta(days=3))
    assert "cancelled" in _run(app, sub.current_period_end + timedelta(days=1))
    assert _org(app, org).status == "cancelled"
    r = ca.get("/app/", follow_redirects=True)
    assert "subscription has ended" in _main(r)
    r = ca.post("/app/billing/plan", data={"plan": "starter", "interval": "monthly"}, follow_redirects=True)
    inv = _get(app, Invoice, Invoice.organization_id == org, Invoice.status == "open")[0]
    assert inv.plan == "starter" and inv.period_start == TODAY
    _pay(ca, inv.id)
    assert _org(app, org).status == "active"


# ---------------------------------------------------------------- webhooks & provider
def _signed(app, body):
    raw = json.dumps(body).encode()
    sig = hmac.new(app.config["PAYSTACK_SECRET_KEY"].encode(), raw, hashlib.sha512).hexdigest()
    return raw, sig


def test_paystack_webhook_is_verified_and_idempotent(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _end_trial(app, org)
    _run(app)
    (inv,) = _get(app, Invoice, Invoice.organization_id == org)
    r = ca.post(f"/app/billing/invoices/{inv.id}/pay")
    ref = r.headers["Location"].rsplit("/", 1)[1]
    anon = app.test_client()
    body = {"event": "charge.success", "data": {
        "reference": ref, "status": "success", "amount": 18000, "currency": "GHS", "channel": "mobile_money",
        "authorization": {"channel": "mobile_money", "bank": "MTN", "last4": "1222", "reusable": False},
        "customer": {"email": "ama@alpha.example.com"}}}
    raw, sig = _signed(app, body)
    assert anon.post("/billing/webhooks/paystack", data=raw, content_type="application/json",
                     headers={"x-paystack-signature": "0" * 128}).status_code == 401
    assert anon.post("/billing/webhooks/paystack", data=raw, content_type="application/json",
                     headers={"x-paystack-signature": sig}).status_code == 200
    (inv,) = _get(app, Invoice, Invoice.id == inv.id)
    assert inv.status == "paid"
    pay = _get(app, Payment, Payment.reference == ref)[0]
    assert pay.channel_detail == "MTN •••• 1222"
    (sub,) = _get(app, Subscription, Subscription.organization_id == org)
    assert sub.card is None  # mobile money is not saved for renewals
    assert anon.post("/billing/webhooks/paystack", data=raw, content_type="application/json",
                     headers={"x-paystack-signature": sig}).status_code == 200  # replay: no double effect
    assert len(_get(app, AuditLog, AuditLog.action == "billing.invoice_paid")) == 1
    events = [e.outcome for e in _get(app, BillingEvent)]
    assert events[0].startswith("rejected") and events[1] == "invoice paid"
    raw2, sig2 = _signed(app, {"event": "charge.success", "data": {"reference": "nope"}})
    assert anon.post("/billing/webhooks/paystack", data=raw2, content_type="application/json",
                     headers={"x-paystack-signature": sig2}).status_code == 200


def test_paystack_api_requests(app, monkeypatch):
    seen = []

    class Resp:
        def __init__(self, data):
            self.data = data

        def read(self):
            return json.dumps({"status": True, "message": "ok", "data": self.data}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout):
        seen.append({"url": req.full_url, "method": req.get_method(),
                     "auth": req.get_header("Authorization"),
                     "json": json.loads(req.data) if req.data else None})
        if req.full_url.endswith("/initialize"):
            return Resp({"authorization_url": "https://checkout.paystack.com/abc", "reference": "R1"})
        return Resp({"status": "success", "amount": 42000, "currency": "GHS", "channel": "card",
                     "authorization": {"authorization_code": "AUTH_x", "card_type": "visa ", "last4": "4081",
                                       "exp_month": "12", "exp_year": "2030", "reusable": True, "channel": "card"},
                     "customer": {"email": "a@b.gh"}})
    monkeypatch.setattr("urllib.request.urlopen", fake)
    with app.app_context():
        app.config.update(PAYMENTS_PROVIDER="paystack", PAYSTACK_SECRET_KEY="sk_live_x")
        try:
            url = provider.initialize(reference="R1", email="a@b.gh", amount=Decimal("420.00"),
                                      callback_url="https://x/cb", metadata={"invoice": "HRM-1"})
            assert url == "https://checkout.paystack.com/abc"
            assert seen[-1]["url"] == "https://api.paystack.co/transaction/initialize"
            assert seen[-1]["auth"] == "Bearer sk_live_x"
            assert seen[-1]["json"]["amount"] == 42000 and seen[-1]["json"]["currency"] == "GHS"
            assert seen[-1]["json"]["channels"] == ["card", "mobile_money"]
            v = provider.verify("R1")
            assert seen[-1]["url"] == "https://api.paystack.co/transaction/verify/R1" and seen[-1]["method"] == "GET"
            assert v.status == "success" and v.amount == Decimal("420.00") and v.detail == "Visa •••• 4081"
            assert v.authorization["authorization_code"] == "AUTH_x"
            provider.charge_saved_card(authorization=v.authorization, email="a@b.gh", amount=Decimal("420.00"),
                                       reference="R2", metadata={})
            assert seen[-1]["url"] == "https://api.paystack.co/transaction/charge_authorization"
            assert seen[-1]["json"]["authorization_code"] == "AUTH_x" and seen[-1]["json"]["amount"] == 42000
        finally:
            app.config.update(PAYMENTS_PROVIDER="fake", PAYSTACK_SECRET_KEY="sk_test_hrmaster")


def test_fake_checkout_is_refused_in_production(app):
    with app.app_context():
        app.config["ENV_NAME"] = "production"
        try:
            with pytest.raises(provider.PaymentError):
                provider.initialize(reference="x", email="a@b.gh", amount=1, callback_url="", metadata={})
        finally:
            app.config["ENV_NAME"] = "testing"


def test_vat_can_be_switched_off(app):
    with app.app_context():
        app.config["BILLING_VAT_REGISTERED"] = False
        try:
            assert svc.taxes(Decimal("350")) == {"vat": Decimal("0.00"), "nhil": Decimal("0.00"),
                                                  "getfund": Decimal("0.00")}
        finally:
            app.config["BILLING_VAT_REGISTERED"] = True
        assert sum(svc.taxes(Decimal("3500")).values()) == Decimal("700.00")
        assert svc.period_for(date(2026, 1, 31), "monthly") == (date(2026, 1, 31), date(2026, 2, 27))
        assert svc.period_for(date(2026, 3, 1), "annual") == (date(2026, 3, 1), date(2027, 2, 28))


# ---------------------------------------------------------------- isolation & platform tools
def test_tenant_isolation_and_platform_tools(app, two_tenants):
    ca, cb, org = two_tenants["client_a"], two_tenants["client_b"], two_tenants["org_a"]
    _end_trial(app, org)
    _run(app)
    (inv,) = _get(app, Invoice, Invoice.organization_id == org)
    assert cb.get(f"/app/billing/invoices/{inv.id}").status_code == 404
    assert cb.post(f"/app/billing/invoices/{inv.id}/pay").status_code == 404
    assert "HRM-" not in _main(cb.get("/app/billing/"))
    assert ca.get("/platform/billing").status_code == 403
    root = make_superadmin(app)
    page = _main(root.get("/platform/billing"))
    assert inv.number in page and "Alpha School" in page
    r = root.post(f"/platform/billing/invoices/{inv.id}", data={"channel": "bank_transfer",
                                                                 "note": "GCB ref 88213"}, follow_redirects=True)
    assert "marked as paid" in _main(r)
    assert _get(app, Invoice, Invoice.id == inv.id)[0].status == "paid" and _org(app, org).status == "active"
    # extend a trial / set an Enterprise price
    org_b = two_tenants["org_b"]
    _end_trial(app, org_b)
    _run(app)
    (inv_b,) = _get(app, Invoice, Invoice.organization_id == org_b)
    root.post(f"/platform/organizations/{org_b}/billing", data={"action": "extend_trial", "days": "10"})
    assert _get(app, Invoice, Invoice.id == inv_b.id)[0].status == "void"
    assert _org(app, org_b).trial_period_open
    root.post(f"/platform/organizations/{org_b}/billing", data={"action": "enterprise", "price": "2500"})
    (sub_b,) = _get(app, Subscription, Subscription.organization_id == org_b)
    assert sub_b.plan == "enterprise" and sub_b.custom_monthly_price == Decimal("2500.00")
