# Stage 20 Completion Report: Public API, Webhooks and Accounting Exports

**Release:** `v0.20.0` · **Date:** 30 Nov 2026 · **Status:** complete. Imports into real Xero and QuickBooks accounts were not tried (§9).

## 1. Objectives

Let organizations connect HRMaster+ to the rest of their systems:
- a **REST API** that ERPs, intranets and time-clock vendors can read from and write to;
- **webhooks**, so those systems hear about new hires, exits, leave and payroll as they happen instead of polling;
- **accounting exports**: a balanced payroll journal for Xero, QuickBooks Online or any CSV-importing package, plus invoice exports for bookkeeping and the VAT return.

As advertised on the pricing page, the API and webhooks are part of the **Business** and **Enterprise** plans. Payroll journals come with payroll (**Professional** and above).

## 2. Technical explanation

| Layer | Files |
|---|---|
| Models | `app/models/integrations.py`: `ApiKey` (SHA-256 hash only, prefix, scopes, expiry, IP allow-list, per-minute window, usage), `ApiIdempotency`, `WebhookEndpoint` (encrypted secret, events, active, failure count), `WebhookDelivery` (encrypted payload, status, attempts, next attempt, last response), `AccountingSettings` |
| API keys | `app/services/integrations.py`: 8 scopes; `create_key` (token `hrm_live_…`/`hrm_test_…` plus 256 random bits, shown once); `authenticate` (revoked, expired, IP, suspended workspace, plan, key owner still active with `integrations.manage`); `hit` — an atomic `UPDATE … RETURNING` rate-limit counter that is safe across Gunicorn workers |
| REST API | `app/blueprints/api_v1.py` at `/api/v1`. CSRF-exempt because it accepts only bearer keys, never cookies. Each request sets the tenant from the key, so the existing ORM tenant filter isolates data. Also: scope decorator, `Idempotency-Key`, cursor pagination, JSON errors (including 404/413/500 anywhere under `/api/`), `Cache-Control: no-store`, rate-limit headers |
| Serializers | `app/api/serializers.py`, shared by the API and webhooks |
| Catalogue | `app/api/spec.py`: one list of endpoints that produces both `/api/v1/openapi.json` (OpenAPI 3.1) and the `/developers` page, so the two can't drift apart |
| Webhooks | `app/services/webhooks.py`. Events are raised from `audit.record` (`EVENT_FOR_ACTION`), so every audited change emits without touching each module. Covered below |
| Accounting | `app/services/accounting.py`: the nine-line journal built from the approved payslips, optional department split, refused if unbalanced; generic, Xero and QuickBooks CSV formats; JSON for the API; invoice CSV for the workspace (as supplier bills) and the platform (VAT return) |
| UI | `app/blueprints/integrations.py` and `templates/integrations/*`. Covered below |
| Billing | `/app/billing/invoices.csv` and `/platform/billing/invoices.csv?from=&to=` |
| Payroll | An "Accounting" card on approved runs (review or download the journal) |
| Audit | `audit.record` attributes API changes to the key's creator and adds `via_api_key: <prefix>`. 11 new audit labels |
| Time clocks | The Stage 6 device-token endpoint shared the path `/api/v1/attendance/punches`. The new API now owns that URL and hands any bearer token without the `hrm_` prefix to the old handler, so clocks in the field keep working. Existing device tests pass unchanged |
| Permission | `integrations.manage` (organization administrators get it automatically) |
| Ops | `render.yaml`: the mailer cron (every 5 min) also runs `flask webhooks deliver`; the daily cron runs `flask webhooks purge`. New settings: `API_RATE_LIMIT_PER_MINUTE`, `WEBHOOK_BACKEND`, `WEBHOOK_ALLOW_HTTP` and `WEBHOOK_ALLOW_PRIVATE` (the last two are for development only) |

**Webhook delivery and retries**
- Delivery is queued in the user's transaction and sent by the cron (or immediately for a test or resend).
- Signature: HMAC-SHA256 of `t.body`, sent as `HRMaster-Signature: t=…,v1=…`.
- Retries after 1 min, 5 min, 30 min, 2 h, 6 h, 12 h and 24 h. Redirects are not followed.
- An endpoint is turned off after 40 consecutive failures, and administrators are notified.

**Integrations pages**
- An overview of keys, endpoints and accounting.
- Key creation, with the token shown once and a copy button.
- Webhook form, endpoint page (deliveries filter, test event, secret reveal and rotation, delete) and a payload view.
- Accounting settings and journal preview.
- A public developer reference.

## 3. Features implemented

### REST API v1

| Area | Endpoints |
|---|---|
| Basics | `GET /` — organization and the key's own details |
| Structure | `GET /departments`, `GET /positions` |
| Employees | `GET /employees` (filters: status, department, employee number, `updated_since`), `GET /employees/{id}`, `POST /employees`, `PATCH /employees/{id}`. Sensitive fields need `employees:sensitive`; the plan's employee limit applies |
| Leave | `GET /leave/types`, `GET /leave/requests`, `GET /leave/requests/{id}`, `POST /leave/requests` (normal approvals, balance and overlap rules), `GET /leave/balances` |
| Attendance | `GET /attendance/records` (93-day window); `POST /attendance/punches` (up to 500; employee ID, number or biometric ID; timestamps without an offset are read in the organization's time zone; duplicates ignored; records marked `api`) |
| Payroll | `GET /payroll/runs`, `/payroll/runs/{id}`, `/payroll/runs/{id}/payslips` (accounts masked unless sensitive), `/payroll/runs/{id}/journal`. **Drafts are never exposed** |
| Docs | `GET /openapi.json`, plus the `/developers` page |

### Webhooks

There are 11 events, plus `ping`:
- `employee.created`, `employee.updated` (lists the field names that changed, not their values), `employee.status_changed`, `employee.transferred`, `employee.promoted`;
- `leave.requested`, `leave.approved` (also when HR records leave directly), `leave.rejected`, `leave.cancelled`;
- `payroll.approved`, `payroll.reversed`.

How they behave:
- Each message has an envelope with an event ID, which stays the same across retries.
- Messages carry **no** Ghana Card, SSNIT, TIN, bank or salary data.
- Deliveries are logged (status, HTTP code, time taken, first 500 characters of the response), can be resent, and are kept 30 days.

### Accounting
- GL code and name for each of the nine journal lines; Xero tax-rate name; department tracking name; narration template.
- The journal reads from the payslips:
  - **debits:** gross pay, employer SSNIT and employer Tier 3;
  - **credits:** PAYE (including overtime and bonus tax), SSNIT Tier 1, Tier 2, Tier 3, other deductions and net pay.
- Xero format: `*Narration, *Date, Description, *AccountCode, *TaxRate, *Amount, TrackingName1, TrackingOption1`; dates as dd/mm/yyyy; credits as negative amounts.
- QuickBooks Online format: `Journal No, Journal Date, Account Name, Debits, Credits, Description, Class`.
- CSV cells that start with a formula character are neutralized, so a spreadsheet can't run them.
- Every export is audited.

## 4. Database changes

Migration `1dd9eed7a1f5` adds five tables:
- `api_keys`
- `api_idempotency`
- `webhook_endpoints`
- `webhook_deliveries`
- `accounting_settings`

`attendance_records.source` may now be `api`; it is a string column, so no schema change was needed. Verified on SQLite and PostgreSQL 16: upgrade, check, downgrade, upgrade, check.

## 5. Test results

- **SQLite:** **363 passed** (347 plus 16 new in `tests/test_integrations.py`).
- **PostgreSQL 16:** 363 passed.
- **Lint:** ruff is clean on the new files.

The new tests cover:
1. **Plan gate:** Starter and Professional are refused; a key stops working after a downgrade (`plan_required`).
2. **Keys:**
   - the token is shown once and never listed, and only the hash is stored;
   - authentication works with no session cookie;
   - every response carries `no-store` and rate-limit headers;
   - missing, garbage or revoked keys are refused with the right code;
   - unknown `/api/` paths answer in JSON.
3. **Expiry, key owner and IP:** expired keys; a key whose owner is deactivated; an allow-list that refuses or allows; invalid CIDR entries rejected.
4. **Tenant isolation and scopes:** another organization's employee gives 404; lists contain only your own staff; writes and payroll need their scopes; sensitive fields appear only with `employees:sensitive`; that scope can't be granted on its own.
5. **Creating employees:**
   - an idempotent retry returns the same ID with `Idempotent-Replayed`; reusing the key with a different body gives 422; exactly one row is created;
   - the audit entry names the admin and the key prefix;
   - validation (missing fields, bad choices, unknown or read-only fields, non-JSON bodies, sensitive data without the scope).
6. **Updating employees:** a changed phone is saved; the staff number can't be changed; names can't be blanked.
7. **Pagination and rate limiting:** cursor pages without overlap; bad cursor or limit refused; the 4th request at a limit of 3 gets 429 with `Retry-After`.
8. **Leave and attendance:**
   - leave types; a submitted request becomes pending; the pending days appear in balances; unknown types are refused;
   - punches by staff number create a record marked `api`; a replay counts as duplicates;
   - the attendance window and punch age are validated.
9. **Payroll API:** drafts are hidden; run totals; masked bank details; the journal balances and has the expected lines.
10. **Accounting settings and journal formats:**
    - finance officers can manage accounting but not API keys; codes longer than Xero allows are refused;
    - the Xero CSV sums to zero, carries department tracking and the chosen tax rate;
    - the QuickBooks CSV balances; the generic CSV has totals; the preview page works;
    - every export is audited; employees and other organizations are refused.
11. **Invoice exports:** the workspace CSV contains only its own invoices plus a total; the platform CSV covers every organization; workspace users can't reach the platform export.
12. **Webhook URL safety:** `http://`, loopback, the cloud metadata address, private networks, `localhost` and URLs with credentials are refused; a host name that resolves to a private address is refused at delivery.
13. **Webhook delivery:**
    - only subscribed endpoints in the same organization get an event;
    - no sensitive fields in the payload;
    - the signature verifies, and fails with the wrong secret or a changed body;
    - an HTTP 500 schedules a retry, which succeeds with the same event ID;
    - `changed_fields` lists `phone`;
    - the delivery log and payload pages work; other organizations get 404.
14. **Endpoint management:**
    - test ping, resend and secret rotation;
    - the endpoint turns off after 40 failures, with an audit entry and a banner;
    - a disabled endpoint gets no new events; deleting it removes its deliveries.
15. **Leave and payroll events:** `payroll.approved` carries the totals; a leave request submitted through the API emits `leave.requested`.
16. **OpenAPI and the developer page:** every path in the OpenAPI document exists as a Flask route; the developer page renders.
17. **Permissions:** an HR officer without `integrations.manage` gets 403 and has no menu item.

### Browser walkthrough

The walkthrough ran with Playwright and Chrome against the production build (Gunicorn, PostgreSQL 16, `APP_ENV=production`) and a local webhook receiver that checks signatures. Only for this walkthrough, `WEBHOOK_ALLOW_HTTP` and `WEBHOOK_ALLOW_PRIVATE` were set so it could reach `127.0.0.1`.

1. A new workspace on Business with three employees in two departments and an approved October 2026 payroll.
2. Integrations overview (`350`); new API key form (`351`); key created, with the token shown once (`352`).
3. Webhook endpoint created (`353`). "Send test event" gave HTTP 200 and the receiver verified the signature.
4. As an external system calling the API:
   - `GET /` returned the scopes, with `X-RateLimit-Remaining: 119`;
   - `GET /employees?limit=2` paginated, with `sensitive: null`;
   - `POST /employees` returned 201, and the retry with the same `Idempotency-Key` returned the same ID with `Idempotent-Replayed: true`;
   - a missing field returned 422 naming the field;
   - the payroll journal API returned 16,498.00 = 16,498.00 over 6 lines;
   - 2 punches produced 1 record;
   - a leave request was created as pending;
   - a bad key returned 401 `invalid_key`.
5. `flask webhooks deliver` sent `employee.created` and `leave.requested`, and the receiver **verified all three signatures**, including the earlier ping.
6. Endpoint page with deliveries (`354`) and the payload view (`355`).
7. Accounting settings set to Xero with a department split (`356`). The journal preview balanced, with Finance and Operations lines (`357`). The Xero CSV downloaded and its amounts net to zero.
8. Overview (`358`); developer reference (`359`, `360`); mobile at 390px: integrations, accounting, developers and webhook (`361`–`364`).

Result: no console errors, no failed requests and no horizontal overflow.

Polish found in the walkthrough and fixed:
- Card headers squeezed their buttons on phones; they now wrap.
- The endpoint URL heading was oversized, and "28 ms" wrapped onto its own line.
- The approved-runs list was cramped in the side column.
- The journal footer link had stray spacing.

Bug fixes found by the tests:
- Literal-IP webhook URLs slipped through: `WebhookError` is a `ValueError`, so the "not an IP" handler swallowed it.
- Deleting an endpoint left orphaned deliveries on SQLite; the deletion now goes through the ORM cascade.
- A test compared the audit `target_id` (a string) to an integer, which PostgreSQL rejects.

## 6. Acceptance checklist

| Requirement | Status |
|---|---|
| Public REST API with authentication | ✅ bearer keys, 8 scopes, expiry, IP allow-list, owner and plan checks |
| Tenant isolation and RBAC | ✅ tenant set from the key; ORM filter; scopes; audit attribution |
| Reliability | ✅ idempotency keys, cursor pagination, per-key rate limits, JSON errors |
| Documentation | ✅ OpenAPI 3.1 plus a developer page generated from the same catalogue |
| Webhooks | ✅ 11 events, signed, retried, logged, resend, auto-disable, URL safety |
| Accounting exports | ✅ balanced payroll journal (generic, Xero, QuickBooks; department split); invoice CSVs |
| Backwards compatibility | ✅ Stage 6 time-clock tokens keep working on the same URL |
| UI | ✅ responsive integrations pages; journal card on payroll runs |
| Tests | ✅ 16 new; 363 total on both databases |

## 7. Decisions taken

1. **Events come from the audit trail.** Every important change is already audited with its target, so one hook covers every module, and future audited actions can become events with one line.
2. **Webhooks never carry sensitive data.** A receiver URL is less trusted than an API key. A receiver that needs salary or bank details fetches them through the API with a scoped key.
3. **A key acts for its creator.** The audit trail names a person, and a key dies when that person leaves or loses the permission, so no orphaned keys stay live after staff turnover.
4. **SHA-256 for key hashes.** Tokens carry 256 random bits, so a slow password hash adds nothing and would slow every request.
5. **The rate limit lives in the database.** One atomic `UPDATE … RETURNING` per request is correct across Gunicorn workers and Render instances, without adding Redis.
6. **Drafts are not in the API.** Only approved or reversed payroll is exposed, so integrations never act on figures still changing.
7. **The journal is built from payslips, not stored run totals.** The department split always adds up to the run, and an unbalanced journal is refused rather than exported.
8. **Formats:** Xero and QuickBooks Online are the packages most used by Ghanaian SMEs; generic CSV covers Sage and Tally import templates. Their column layouts were checked against the vendors' published import templates.

## 8. Security notes

- **Keys:** never stored in plain text; shown once; prefixes in logs and audit details.
- **Bearer only:** the API accepts no cookies, so CSRF doesn't apply.
- **Containment:** an IP allow-list and expiry limit the damage if a key leaks.
- **Webhook URLs:**
  - HTTPS only;
  - checked on save and again at every delivery (DNS is resolved and every address must be public);
  - redirects aren't followed; 10-second timeout; responses read up to 2 KB only.
  - Residual risk: DNS rebinding between the check and the connection is not fully closed (§9).
- **Webhook signing:** secrets are encrypted at rest and can be rotated; signatures carry a timestamp, so receivers can reject replays (sample code is on the developer page).
- **Stored data:** idempotency responses and webhook payloads are encrypted at rest.
- **CSV safety:** exports neutralize formula-injection prefixes.

## 9. Known limitations and next steps

| Item | Plan |
|---|---|
| Imports into live Xero and QuickBooks accounts were not tried from here. The formats follow the vendors' import templates and the files balance | Check with a pilot customer's accounts |
| DNS rebinding between the address check and the connection is not fully prevented (urllib connects by host name for TLS) | Pin the resolved IP with a custom HTTPS connection; or use an egress proxy on Render |
| Employee status changes (exits, suspensions) can't be made through the API, because they have pay and access consequences | Add later with explicit payloads if customers ask |
| No OAuth or "app marketplace"; keys are per organization | When third-party apps appear |
| Webhook events for recruitment, training and documents are not yet emitted | One line each in `EVENT_FOR_ACTION` once payloads are defined |
| Journals cover payroll only (not expense claims or loans) | With future finance modules |

**Next: Stage 21 — multi-country and localisation** (payroll rule sets beyond Ghana, currencies and languages).
