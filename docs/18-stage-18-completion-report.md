# Stage 18 Completion Report: Billing & Subscriptions

**Release:** `v0.18.0` · **Date:** 29 Nov 2026 · **Status:** complete. The live Paystack connection is unverified from this environment (§9).

## 1. Objectives

Turn the four price points (Starter GH₵150, Professional GH₵350, Business GH₵750, Enterprise custom) into a working subscription business:
- a trial that converts;
- correct **Ghana tax invoices**;
- payment by **card or mobile money**;
- renewals, upgrades and downgrades;
- the plans' employee limits;
- a fair, reversible process for non-payment;
- tools for HRMaster+ staff.

## 2. Technical explanation

| Layer | Files |
|---|---|
| Models | `app/models/billing.py`: `Subscription` (one per organization; saved card encrypted), `Invoice` (numbered `HRM-YYYY-NNNNNN`, frozen seller and bill-to snapshots, VAT/NHIL/GETFund columns), `Payment` (unique Paystack reference; checkout, saved card or manual), `BillingEvent` (webhook log). `Organization.suspension_kind` tells a billing pause from a staff suspension |
| Payments | `app/services/payments.py`: Paystack REST calls with the standard library (`/transaction/initialize`, `/transaction/verify/{ref}`, `/transaction/charge_authorization`), amounts in pesewas, HMAC-SHA512 webhook signatures; a `fake` provider for development and tests that is **refused in production** unless `ALLOW_FAKE_PAYMENTS` is set |
| Billing | `app/services/billing.py`: prices, taxes, periods, invoices, plan changes (trial switch, pro-rated upgrade, downgrade at renewal, restart after cancellation), checkout, settlement, saved-card renewal, the daily run (trial reminders, trial-end invoice, renewal invoice 7 days ahead, automatic card charge, past-due, grace, billing suspension), employee limits |
| Blueprint | `app/blueprints/billing.py`: `/app/billing/` (overview, plan, details, auto-renew, card, cancel/resume), invoices and pay, the Paystack callback, the test checkout, `POST /billing/webhooks/paystack` (CSRF-exempt, signature-checked), platform pages (`/platform/billing`, manual payment, void, trial extension, Enterprise price); CLI `flask billing run [--date]` |
| Access | `billing.manage` (organization administrator) and `billing.view` (finance officer). `billing_required` lets administrators reach billing while the workspace is paused for non-payment; everyone else sees the pause page |
| Limits | `employees.create_employee` checks the plan's employee limit |
| UI | `billing/index.html`, `invoice.html` (printable tax invoice), `test_checkout.html`, `platform.html`; an overdue banner in the app layout; trial badge links; a billing variant of the suspended page; a billing card on the platform organization page; a "Billing" topic in notification settings |
| Deployment | `render.yaml`: Paystack and seller variables, and `flask billing run` in the daily cron. `.env.example` and the README variables table are updated |

### Prices and taxes

- **Prices exclude tax.**
  - Monthly prices are Starter GH₵150, Professional GH₵350 and Business GH₵750.
  - Yearly is 10 × monthly, so two months are free.
  - Enterprise uses a monthly price that platform staff set.
- **Taxes follow the VAT Act, 2025 (Act 1151), effective 1 January 2026:**
  - VAT 15%, NHIL 2.5% and GETFund Levy 2.5%, all on the same taxable value, so 20% in total;
  - the 1% COVID-19 levy was repealed and is not charged.
- **Example:** a Professional month is GH₵350.00 + 52.50 + 8.75 + 8.75 = **GH₵420.00**.
- **Rounding:** each tax is rounded to the pesewa separately, and the invoice shows each one.
- **Not VAT-registered?** `BILLING_VAT_REGISTERED=false` removes the taxes and changes the invoice wording.

### Lifecycle

| Situation | What happens |
|---|---|
| Trial (14 days) | Any self-serve plan can be chosen and switched freely. Nothing is charged. Up to 300 employees. A reminder goes out 3 days before the end |
| Trial ends | An invoice is issued for the chosen plan (Starter if none), from that day. The subscription becomes past due, with a 7-day grace period |
| Invoice paid (checkout, webhook or manual) | The subscription becomes active and the period is set. The workspace is reactivated if it was paused. A reusable **card** is saved for renewals; mobile money is not, because Paystack renews only cards |
| 7 days before renewal | A renewal invoice is issued, including any scheduled downgrade or switch between monthly and yearly. Administrators are notified |
| Renewal day | A saved card is charged automatically (if auto-renew is on). If the charge fails, administrators are notified |
| Period ended unpaid | Past due, with 7 days' grace and reminders every 3 days |
| Grace over | The workspace is **paused for billing**. Staff see a pause page; administrators can still sign in and pay, which reactivates it at once. Nothing is deleted |
| Upgrade | Takes effect once the pro-rated difference is paid. The renewal date doesn't move |
| Downgrade | Starts at the next renewal. Refused if the organization has more employees than the smaller plan allows |
| Cancel | Takes effect at the end of the current period and can be withdrawn until then. The workspace then becomes "cancelled", with its data kept; choosing a plan restarts it from a new invoice |
| Staff suspension | Billing pauses for that organization; staff decisions win over billing |

## 3. Features implemented

- **Billing page:**
  - the current plan, price, period and renewal date, and any scheduled change;
  - employee usage against the plan limit;
  - a plan picker with a monthly/yearly toggle and the features of each plan;
  - an Enterprise contact link;
  - "To pay" with **Pay now**;
  - the saved card, auto-renew on/off and removing the card;
  - billing details (name, e-mail, address, customer TIN or Ghana Card PIN, printed on invoices);
  - cancel and resume;
  - invoice history.
- **Tax invoice page:**
  - the seller's name, address and TIN;
  - bill-to details, including the customer TIN;
  - lines, subtotal, VAT, NHIL, GETFund and total;
  - a reference to Act 1151;
  - paid, unpaid or void status, and the payment history;
  - **Print / PDF** (print styles hide the app chrome).
- **Payment:**
  - Paystack checkout (cards; MTN MoMo, Telecel Cash, AirtelTigo Money), with a callback page that **verifies with Paystack** before giving value;
  - a webhook (`charge.success`) that rejects bad signatures with 401, ignores unknown references with 200 (so Paystack stops retrying), and is idempotent on replays;
  - an amount and currency check: an underpayment is refused and audited.
- **Test checkout** for development and walkthroughs: pay by test card (optionally saving it), pay by test mobile money, or decline.
- **Banners and pages:** an "overdue" banner for billing administrators on every page; a "Trial ended · Pay to continue" badge; a pause page that explains non-payment and offers "Go to billing".
- **Platform staff ("Billing" in the platform navigation):**
  - all invoices, with paid and outstanding totals, and recent webhooks with their signature result and outcome;
  - **record a manual payment** (bank transfer, cheque, cash, mobile money outside Paystack);
  - void an invoice;
  - **extend a trial** (also voids an unpaid trial invoice and lifts a billing pause);
  - set the **Enterprise** price.
- **Notifications:** a "Billing" topic. Administrators are told about invoices, payments, failed card charges, the trial ending, overdue payments and the pause.
- **Audit:** invoice issued, checkout started, invoice paid, payment mismatch, plan changed, cancel scheduled or withdrawn, card removed, billing details changed, invoice voided, trial extended, Enterprise price set, and organization suspended for billing.

## 4. Database changes

Migration `3745321ece0f`:
- **New tables:** `subscriptions`, `invoices` (unique number), `payments` (unique reference), `billing_events`.
- **New column:** `organizations.suspension_kind`. Existing suspended organizations are back-filled as `platform`, so they are not mistaken for billing pauses.

Verified on SQLite and PostgreSQL 16: upgrade, check, downgrade, upgrade, check.

## 5. Test results

- **SQLite:** **337 passed** (322 plus 15 new in `tests/test_billing.py`).
- **PostgreSQL 16:** **337 passed**. The first full run found one order-dependent test (it picked the first subscription row without filtering by organization; PostgreSQL returned another organization's). The test was fixed, and `tests/test_billing.py` was re-run on both databases.
- **Lint:** the Stage 18 files pass `ruff --select F821,F811,F632,E9,F401,F841`.

The new tests cover:
1. **Access:** administrators manage billing; the finance officer can view but not change it; employees get 403; the navigation link is present.
2. **Trial:** switching plan is free and unlocks the plan's modules (reports go from 402 to 200), and no invoice is issued.
3. **Trial-end invoice:**
   - exact taxes (350.00 → 52.50 / 8.75 / 8.75 → 420.00) and the number format;
   - grace period, invoice page wording and the overdue banner;
   - test checkout that saves the card;
   - paid, active, the period set, the card stored and the actions audited.
4. **Refused payments:** a declined payment and an underpayment both leave the invoice open.
5. **Grace and pause:**
   - no pause within the grace period;
   - paused on day 8;
   - staff are sent to the pause page, administrators can still open billing;
   - paying by mobile money reactivates the workspace.
6. **Renewal by card:** the invoice is issued 7 days ahead (not 10); the saved card is charged on the renewal day; the period moves on.
7. **Failed card renewal:** past due, with the failure and overdue notifications.
8. **Plan changes:**
   - a pro-rated upgrade (exact amount), with the plan unchanged until paid and the renewal date kept;
   - a downgrade and yearly switch scheduled and applied on the renewal invoice (GH₵1,500 Starter yearly).
9. **Employee limits:** a downgrade below the employee count is refused; the 101st employee on Professional is refused with a clear message.
10. **Cancellation:** no renewal invoice, the workspace becomes cancelled after the period, and choosing a plan again restarts it.
11. **Webhook:**
    - a bad signature gets 401 and is logged;
    - a valid `charge.success` pays the invoice; the mobile money details are recorded but not saved for renewals;
    - a replay has no double effect (one audit entry);
    - an unknown reference gets 200.
12. **Paystack requests** (with `urlopen` mocked): initialize (pesewas, GHS, channels, bearer key), verify (GET, parsing the reusable card), and charge_authorization.
13. **Production safety:** the fake checkout is refused in production.
14. **Tax switch and periods:** VAT can be switched off; period arithmetic handles month ends and leap-free years.
15. **Isolation and platform tools:**
    - another organization can neither view nor pay an invoice (404);
    - tenants can't open the platform billing pages (403);
    - platform staff record a manual payment (which reactivates the organization), extend a trial (voiding the trial invoice) and set an Enterprise price.

### Browser walkthrough

A Playwright walkthrough with Chrome ran against the production build (Gunicorn, PostgreSQL, production config, with `ALLOW_FAKE_PAYMENTS` so the test checkout could stand in for Paystack). It covered:
- choosing Professional yearly during the trial, and saving billing details with a TIN;
- the trial ending through `flask billing run`, then the overdue banner and the invoice;
- paying by card and saving it;
- upgrading to Business (pro-rated GH₵4,000 + taxes for a full year, paid by test mobile money);
- scheduling a downgrade, and the invoice print view;
- a second organization that didn't pay being paused on day 8, and its pause page and billing page;
- platform billing, recording a manual bank-transfer payment (which reactivated it), and the organization billing card;
- mobile (390px) billing and invoice pages, and dark mode.

Result: no unexpected console errors (only the expected 403 for the paused workspace), no failed requests, and **no horizontal overflow**. Screenshots `docs/screenshots/320`–`338`.

Issues found in the walkthrough and fixed:
- **Mobile pages were 512–569px wide.** The invoice history table forced its column wider than the screen. Stacked columns now shrink, and the invoice header stacks on phones.
- **Wrong dates in the wording.** "Renews on" and "Change scheduled: from" showed the last day of the period; they now show the first day of the next one.
- **A "0 days left in trial" badge appeared after the trial ended.** It is now "Trial ended · Pay to continue".
- **No link to pay in the alerts.** The overdue and paused alerts now link straight to the invoice.

## 6. Acceptance checklist

| Requirement | Status |
|---|---|
| Plans and prices (Starter, Professional, Business, Enterprise) | ✅ monthly and yearly; Enterprise priced by staff |
| Trial and conversion | ✅ 14 days, free plan switching, reminders, invoice at the end |
| Ghana tax invoices | ✅ VAT 15% + NHIL 2.5% + GETFund 2.5% on the same base (Act 1151); seller and customer TIN; printable |
| Card and mobile money payments | ✅ Paystack checkout, verification, signed webhooks |
| Automatic renewal | ✅ saved reusable cards; invoice-by-invoice for mobile money |
| Upgrades and downgrades | ✅ pro-rated upgrade; downgrade at renewal, guarded by employee count |
| Plan limits | ✅ employee limit enforced (300 during the trial) |
| Non-payment | ✅ 7-day grace, billing pause, administrators can still pay, instant reactivation, no data loss |
| Platform tools | ✅ invoices, webhooks, manual payments, voids, trial extension, Enterprise price |
| RBAC, tenant isolation, audit | ✅ tested |
| Tests | ✅ 15 new; 337 total |

## 7. Decisions taken

1. **Invoices plus Paystack checkout, not Paystack "Subscriptions".** Paystack's subscription objects renew cards only, but many Ghanaian organizations pay by mobile money. Invoices work for every payment method and every accounting process. Cards are renewed automatically with `charge_authorization` when Paystack marks the authorization reusable.
2. **Prices exclude tax** and invoices show VAT, NHIL and GETFund separately, as Ghanaian businesses expect on a tax invoice.
3. **The trial unlocks trying every self-serve plan**, with a 300-employee ceiling. It is the honest way to let customers judge Business features before paying.
4. **A billing pause is reversible and self-service.** Administrators keep access to billing, and data is never deleted.
5. **The webhook trusts the signed payload; the redirect verifies through the API.** Both paths go through one idempotent settlement function.
6. **The first invoice's period starts on the day it is issued**, not on the payment date. Paying late within the grace period doesn't extend the period.

## 8. Security notes

- **Webhooks:** checked with HMAC-SHA512 over the raw body using a constant-time comparison. Invalid signatures get 401 and are logged without being processed. The route is CSRF-exempt because Paystack can't send a token, and the signature replaces it.
- **Amounts and currency are checked** before giving value; an underpayment is refused and audited.
- **Saved cards** hold only Paystack's authorization code, the last four digits, brand and expiry, and that data is **encrypted**. Card numbers never reach HRMaster+.
- **Payment references** are random (`HRM-<invoice>-<10 hex>`) and unique, so a reference can't be guessed and paid against another invoice. Callback lookups are tenant-scoped.
- **The fake provider is refused in production** unless explicitly allowed, so an unconfigured production server can't give value without payment.

## 9. Known limitations and next steps

| Item | Where it goes |
|---|---|
| **No live call to Paystack was possible from this environment.** The integration follows Paystack's documented endpoints (initialize, verify, charge_authorization; HMAC-SHA512 webhooks with `x-paystack-signature`; amounts in subunits), and the tests check the exact requests. Before going live, make a test-mode payment with Paystack test keys and register the webhook URL | At deployment |
| The Paystack webhook IP allow-list is not enforced; the signature is the control | Optional hardening |
| **Invoices are not yet submitted to the GRA's E-VAT system.** Large VAT-registered businesses may be required to issue E-VAT invoices; the integration depends on GRA accreditation of the platform operator | Before charging VAT at scale |
| No refunds or credit notes in the app; voiding covers invoices issued in error | Platform tools, when needed |
| Card expiry reminders are not sent; a failed renewal falls back to invoice-and-pay | Small addition |
| Billing amounts are not yet in the analytics reports (revenue, MRR) | Platform dashboard, later |
| Invoices print to PDF through the browser; no server-side PDF e-mail attachment | Stage 19 (PDF generation, together with payslip PDFs) |

**Next: Stage 19 — mobile app (PWA): install on phones, offline clock-in, push notifications, and payslip and invoice PDFs.**
