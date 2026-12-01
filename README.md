# HRMaster+

**Human Resource Management. Simplified.** A multi-tenant HR SaaS platform for organizations in Ghana, built to expand internationally.

Python 3.12 · Flask 3 · SQLAlchemy 2 · PostgreSQL · Gunicorn · Render

| Status | |
|---|---|
| Current release | `v0.20.0`: Stages 1–20 complete (specification, design system, foundation, employees, organization structure, attendance, leave, Ghana payroll, employee self-service, recruitment, performance management, training and development, employee relations, documents and contracts, AI HR assistant, reports and analytics, notifications, billing, installable app and PDFs, public API and integrations) |
| Tests | 363 passing on SQLite and PostgreSQL 16 |
| Next | Stage 21: Multi-country and localisation |

Documentation:
[Product specification](docs/01-product-specification.md) ·
[Design system](docs/02-design-system.md) ·
[Stage 1–3 report](docs/03-stage-3-completion-report.md) ·
[Stage 4 report](docs/04-stage-4-completion-report.md) ·
[Stage 5 report](docs/05-stage-5-completion-report.md) ·
[Stage 6 report](docs/06-stage-6-completion-report.md) ·
[Stage 7 report](docs/07-stage-7-completion-report.md) ·
[Stage 8 report](docs/08-stage-8-completion-report.md) ·
[Stage 9 report](docs/09-stage-9-completion-report.md) ·
[Stage 10 report](docs/10-stage-10-completion-report.md) ·
[Stage 11 report](docs/11-stage-11-completion-report.md) ·
[Stage 12 report](docs/12-stage-12-completion-report.md) ·
[Stage 13 report](docs/13-stage-13-completion-report.md) ·
[Stage 14 report](docs/14-stage-14-completion-report.md) ·
[Stage 15 report](docs/15-stage-15-completion-report.md) ·
[Stage 16 report](docs/16-stage-16-completion-report.md) ·
[Stage 17 report](docs/17-stage-17-completion-report.md) ·
[Stage 18 report](docs/18-stage-18-completion-report.md) ·
[Stage 19 report](docs/19-stage-19-completion-report.md) ·
[Stage 20 report](docs/20-stage-20-completion-report.md) ·
API reference: `/developers` on a running instance (OpenAPI at `/api/v1/openapi.json`)

![Employee profile](docs/screenshots/31-employee-profile.png)

---

## What works today

- Public landing page with pricing → sign-up → organization onboarding → 14-day trial
- Secure login (scrypt hashing, lockout, CSRF, strict CSP), profile and password change
- Organization dashboard, users & roles (invite, change role, deactivate), settings, logo and branding, audit log, notifications, search
- 11 roles and a 42-permission matrix enforced on the server
- Strict tenant isolation (automatic ORM filter, write guard, scoped lookups, platform-staff isolation)
- **Employee management:** registration with automatic numbering (e.g. `GAK-0001`), Ghana Card / SSNIT / TIN / bank / salary encrypted at rest, photos, documents, contracts, promotions, transfers, exits, employment history, printable ID cards, CSV export, search/filter/sort
- **Organization structure:** department hierarchy with heads, organization chart (departments and reporting lines, chart or list, printable), job grades with salary bands, approved posts and vacancies, bulk staff reassignment; department heads see their whole branch, supervisors their reporting line
- **Attendance & time:** web clock-in/out with breaks, shifts and schedules (incl. night shifts), lateness / early-departure / overtime rules, Ghana public holidays (Act 601 as amended 2025), daily register, correction requests with supervisor approval, period reports + CSV, time clocks (ZKTeco ADMS push, REST API, CSV import)
- **Leave management:** Ghana-default policies (Act 651), custom types, accrual and pro-rating, derived balances, adjustments and carry-over, line manager → HR approval, cancellations, HR recording, leave calendar, balance reports + CSV; approved leave shows as "On leave" in attendance
- **Ghana payroll** (Professional plan and above): effective-dated PAYE bands (Act 1111 → Act 1178 from 1 Sep 2026), SSNIT Tier 1/2 with 2026 limits, Tier 3, bonus/overtime/non-resident/casual rules, recurring allowances and deductions, unpaid-leave proration, overtime from attendance, CSV inputs, four-eyes approval and lock, reversal, payslips (ESS, printable), bank/mobile money, PAYE, SSNIT and journal reports; pay figures encrypted at rest
- **Employee self-service:** mobile-first home (clock in, leave balances, latest pay, quick actions), profile changes approved by HR (bank changes need evidence and a restricted-data approver), letters with reference numbers (employment, salary, introduction), document requests and enquiries, employee document uploads with HR review, targeted announcements with acknowledgement tracking, annual tax summary, HR request desk
- **Recruitment** (Business plan and above): vacancies linked to positions and establishment, a public careers site per organization (`/careers/<org>/`) with consent and spam protection, applicant pipeline board, panel interviews with independent scoring, offers with a secure online acceptance link, one-click conversion of the hired candidate into an employee, and candidate anonymisation (Data Protection Act, 2012)
- **Performance management** (Professional plan and above): appraisal templates (objectives/competency weighting), cycles by department with eligibility preview, objectives with KPIs and weights, self → manager → department head → HR review chain with returns, weighted scoring, HR calibration with a reason, development plans, acknowledgement, cycle dashboard, CSV results, printable record and performance history
- **Training and development** (Business plan and above): programmes and providers, a training calendar, self-requests approved by the line manager, manager/HR nominations with places and a waiting list, attendance and results, automatic certificates with expiry tracking, employee-uploaded certificates verified by HR, a skills inventory, participant feedback, cost reports + CSV, and nomination from appraisal development plans
- **Documents & contracts** (Professional plan and above): a versioned policy library with audiences (everyone, chosen departments, HR only) and per-version acknowledgements; letter templates with safe merge fields and seven standard Ghana templates; letters frozen with a SHA-256 fingerprint and printable on letterhead; electronic signatures through a provider adapter (built-in signing with password re-entry, typed name and tamper detection, certificate of completion); an expiry and renewal list with daily reminders (`flask documents send-reminders`)
- **AI HR assistant** (Professional plan and above, off until an administrator turns it on): policy questions answered from the organization's own library with numbered sources, permission-filtered (people only get answers from documents they can open) and limited to the asker's own leave; search mode when no AI provider is configured; drafting of announcements, letter templates, job adverts and e-mails; cached plain-language summaries; plan allowances, per-user daily limits, encrypted history with automatic deletion
- **Reports & analytics** (Business plan and above): ten standard reports — headcount, turnover, new hires, workforce profile, leave and leave liability, attendance, payroll cost, training, recruitment and performance — with Chart.js dashboards, date/department/employment-type filters, Excel, CSV and print-to-PDF exports, and scheduled reports delivered in-app. Department heads see only their departments; small groups are suppressed for pay, age and rating averages.
- **Notifications** (all plans): every in-app notification can also be e-mailed or sent by SMS, per person and per topic; e-mail through Resend (HTTPS) or any SMTP relay, SMS through Hubtel or Arkesel (off until the organization turns it on, with a monthly cap); an encrypted outbox with retries and a delivery log; forgot-password by e-mail; e-mailed invitations; scheduled reports by e-mail with an optional Excel attachment; a daily "waiting for your approval" digest; and approval delegation while a manager is away. Confidential case updates and pay amounts never leave the app.
- **Billing & subscriptions**: 14-day trial in which any plan can be tried; monthly or yearly plans (yearly = two months free); GH₵ tax invoices with VAT 15%, NHIL 2.5% and GETFund 2.5% (Act 1151); payment by card or mobile money through Paystack, with saved-card auto-renewal; pro-rated upgrades and downgrades at renewal; plan employee limits; a 7-day grace period, then a billing pause that administrators can lift by paying; platform tools for manual payments, voids, trial extensions and Enterprise pricing.
- **Installable app & PDFs**: HRMaster+ installs on Android, iPhone and desktop as an app (web app manifest + service worker); employees can clock in and out with no connection and the punches sync later (marked as offline for supervisors); web push notifications per device; payslips as password-protected PDFs (date of birth or staff number), optionally e-mailed when payroll is approved; tax invoices as PDFs.
- **API & integrations** (Business and Enterprise): REST API at `/api/v1` with scoped, expiring, IP-restrictable keys, cursor pagination, idempotent POSTs, rate limits and an OpenAPI 3.1 document; signed webhooks (HMAC-SHA256) for employee, leave and payroll events with retries, delivery log and redelivery; payroll journals for Xero, QuickBooks Online or generic CSV (optionally split by department); invoice CSV exports for bookkeeping and the VAT return.
- **Employee relations** (Business plan and above): confidential disciplinary and grievance cases with a per-case access list (the employee and anyone complained about are always excluded; cases involving HR staff are auto-restricted), investigation notes and evidence, suspension pending investigation, query → response → hearing → decision → appeal with frozen letters, fair-procedure checks (no sanction before the employee is heard; independent appeal), warnings register with expiry, grievances and manager conduct reports from self-service, report + CSV; all case text encrypted and every case view audited
- Platform console for the SaaS operator: tenant overview, suspend/reactivate, platform audit log
- Light/dark mode; desktop, tablet and mobile layouts

## Project structure

```
hrmaster/
├── app/
│   ├── __init__.py            # application factory, hooks, error handlers, CLI
│   ├── config.py              # Development / Testing / Production config
│   ├── extensions.py          # db, migrate, login_manager, csrf
│   ├── tenancy.py             # tenant context, ORM filter, write guard, bypass
│   ├── storage.py             # validated file storage (DB backend; S3 next)
│   ├── forms.py               # WTForms with server-side validation
│   ├── models/                # Organization, User, Role, Permission, AuditLog, …
│   ├── security/              # permission matrix + decorators
│   ├── services/              # accounts, audit, rbac, notifications
│   ├── blueprints/            # public, auth, onboarding, dashboard, organization, team, account, platform
│   ├── templates/             # layouts, components (macros), pages
│   └── static/                # tokens.css, app.css, app.js, Lucide icon sprite
├── migrations/                # Alembic migrations (commit these!)
├── tests/                     # pytest suite
├── docs/                      # specification, design system, reports, screenshots
├── wsgi.py · gunicorn.conf.py · render.yaml
├── requirements.txt · requirements-dev.txt · .env.example
```

---

## Run locally on Windows

You need [Python 3.12](https://www.python.org/downloads/) (tick **"Add python.exe to PATH"** during install), [Git for Windows](https://git-scm.com/download/win), and optionally [PostgreSQL](https://www.postgresql.org/download/windows/). Use **PowerShell**.

```powershell
# 1. Get the code (from the ZIP, or clone once it is on GitHub)
cd $HOME\Projects
Expand-Archive .\hrmaster-v0.3.0.zip -DestinationPath .
cd hrmaster

# 2. Virtual environment
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
# If PowerShell blocks the script:  Set-ExecutionPolicy -Scope CurrentUser RemoteSigned

# 3. Dependencies
pip install -r requirements-dev.txt

# 4. Environment
Copy-Item .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"   # paste into SECRET_KEY in .env
notepad .env
```

In `.env`, either keep `DATABASE_URL` pointing to your local PostgreSQL (create the database first, e.g. `createdb -U postgres hrmaster`), or **delete the `DATABASE_URL` line** to use SQLite (`instance\hrmaster-dev.db`).

```powershell
# 5. Encryption key for restricted employee data (paste into FIELD_ENCRYPTION_KEYS in .env)
flask crypto generate-key

# 6. Database
flask db upgrade
flask rbac sync
flask create-superadmin            # your platform owner account (prompts for details)

# 7. Run
flask run --debug                  # http://127.0.0.1:5000
```

Open http://127.0.0.1:5000, click **Start free trial**, and create your first organization. Sign in with the super admin account to open the **platform console** at `/platform/`.

### Run the tests

```powershell
pytest                                    # fast, in-memory SQLite
$env:TEST_DATABASE_URL="postgresql://postgres:YOURPASS@localhost:5432/hrmaster_test"
pytest                                    # same suite on PostgreSQL
Remove-Item Env:TEST_DATABASE_URL
```

---

### Connecting time clocks

In **Time clocks → Register device** choose how the device sends punches:

| Type | Setup |
|---|---|
| ZKTeco / ADMS push | On the terminal: *Comm → Cloud Server Setting*, server = your HRMaster+ domain, HTTPS on. Register the device's serial number and (recommended) its public IP. Test one device first: firmware varies. |
| REST API | HRMaster+ issues a token once. POST JSON punches to `/api/v1/attendance/punches` with `Authorization: Bearer <token>` (works for any device, vendor cloud or forwarder). |
| CSV import | Export the attendance log from the device software and upload it. ZKTeco-style (`AC-No.,Time,State`) and `employee_number,date,clock` layouts are recognised. |

Set each employee's **Time-clock ID** (enrolment number) on their record so punches can be matched.

## Put it on GitHub

1. On github.com, create a new **private** repository named `HRMaster` with no README, .gitignore or licence. The project already has these.
2. In PowerShell, from the project folder:

```powershell
git init -b main
git add .
git commit -m "Stages 1-3: specification, design system, Flask foundation"
git tag v0.3.0
git remote add origin https://github.com/<your-username>/HRMaster.git
git push -u origin main --tags
```

If the ZIP already contains a `.git` folder (it does: one commit per stage), skip `git init`/`add`/`commit` and just add the remote and push.

`.env`, the `instance/` folder and databases are git-ignored. Never commit secrets.

## Deploy to Render

The repository includes a **Blueprint** (`render.yaml`) that creates both the PostgreSQL database and the web service.

1. Sign in to https://dashboard.render.com and connect your GitHub account.
2. **New → Blueprint**, select the `HRMaster` repository, and approve the resources:
   - `hrmaster-db`: PostgreSQL, Frankfurt (closest Render region to Ghana), `basic-256mb` plan
   - `hrmaster`: Python web service, `starter` plan
   - `hrmaster-reminders`: a cron job that runs `flask documents send-reminders`, `flask assistant purge-history`, `flask reports run-scheduled`, `flask billing run`, `flask notifications remind`, `flask notifications purge` and `flask notifications deliver` every day at 06:00 (Accra time = UTC). It reminds HR and employees about expiring documents, contracts ending, probation reviews, policy reviews and unsigned e-signature requests, at most once a week per item. It copies the web service's keys, so it can read encrypted fields.
   - `hrmaster-mailer`: a cron job that runs `flask notifications deliver` every 5 minutes, sending queued e-mails and SMS with retries. Password-reset and invitation e-mails are also sent immediately by the web service.
   - All are paid. Render's free PostgreSQL expires after 30 days, which would delete your data; cron jobs are billed for the minutes they run.
3. When prompted, enter:
   - `FIELD_ENCRYPTION_KEYS` (**required**): run `flask crypto generate-key` on your PC and paste the output. **Store a copy offline (e.g. a password manager).** If the key is lost, encrypted Ghana Card, SSNIT, TIN, bank and salary data cannot be recovered.
   - `SALES_EMAIL` (optional; leave empty to hide the "Contact sales" link).
   - `ANTHROPIC_API_KEY` (optional): turns on generated answers, drafting and summaries in the HR assistant. Without it the assistant runs in search mode (matching passages only). Each organization must still switch the assistant on and accept the data-sharing terms.

   `SECRET_KEY` and `BLIND_INDEX_KEY` are generated automatically, and `DATABASE_URL` is wired from the database.
4. Each deploy runs:
   ```
   pip install -r requirements.txt
   flask db upgrade && flask rbac sync && gunicorn -c gunicorn.conf.py wsgi:app
   ```
   so migrations and roles are always current before traffic is served.
5. Create the platform owner account once: open the service → **Shell**, then run
   ```
   flask create-superadmin
   ```
6. **Verify the deployment:**
   - `https://<service>.onrender.com/healthz` returns `{"status":"ok"}`
   - register a test organization, invite a user, upload a logo, add an employee with a photo and a document
   - **Manual Deploy → Deploy latest commit**, then confirm that the organization, users, logo, employee photo and documents are still there (they persist in PostgreSQL, or in S3 if configured)
7. **Custom domain:** Settings → Custom Domains → add `app.yourdomain.com`, then create the CNAME record Render shows you at your DNS provider. Render issues the HTTPS certificate automatically.

### Environment variables

| Variable | Required | Description |
|---|---|---|
| `APP_ENV` | yes | `production` on Render, `development` locally |
| `SECRET_KEY` | yes (prod) | ≥ 32 random characters; app refuses to start in production without it |
| `DATABASE_URL` | yes (prod) | PostgreSQL URL (`postgres://` and `postgresql://` are both accepted) |
| `FLASK_APP` | yes (CLI) | `wsgi.py` |
| `WEB_CONCURRENCY` | no | Gunicorn workers (default 2) |
| `TRIAL_DAYS` | no | Default 14 |
| `ALLOW_SELF_SIGNUP` | no | `false` disables public registration |
| `ANTHROPIC_API_KEY` | no | Enables AI answers, drafting and summaries (Stage 15). Unset: search mode |
| `APP_BASE_URL` | yes for e-mail | Public address used for links in e-mails sent by cron jobs, e.g. `https://hrmaster.onrender.com` |
| `EMAIL_FROM` / `EMAIL_FROM_NAME` | yes for e-mail | A sender address verified with your e-mail provider |
| `RESEND_API_KEY` | no | E-mail through Resend's HTTPS API (works on free Render services, which block SMTP ports) |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` | no | E-mail through any SMTP relay (needs a paid Render instance for ports 465/587) |
| `EMAIL_BACKEND` | no | `resend`, `smtp`, `console` (log only) or `none`; chosen automatically from the keys above |
| `HUBTEL_CLIENT_ID` / `HUBTEL_CLIENT_SECRET` or `ARKESEL_API_KEY` | no | SMS gateway (Ghana). `SMS_BACKEND` picks one explicitly |
| `SMS_SENDER_ID` | no | Default sender ID (each organization can set its own registered ID) |
| `PAYSTACK_SECRET_KEY` | yes for payments | Paystack secret key. Register the webhook `https://<your-domain>/billing/webhooks/paystack` in the Paystack dashboard. Without it, production refuses online payments |
| `BILLING_SELLER_NAME` / `BILLING_SELLER_ADDRESS` / `BILLING_SELLER_TIN` / `BILLING_SELLER_EMAIL` | yes for invoices | The seller details printed on invoices |
| `BILLING_VAT_REGISTERED` | no | `true` (default) adds VAT 15% + NHIL 2.5% + GETFund 2.5% to invoices |
| `BILLING_GRACE_DAYS` | no | Days after an unpaid period ends before the workspace is paused (default 7) |
| `API_RATE_LIMIT_PER_MINUTE` | no | Requests per minute per API key (default 120) |
| `WEBHOOK_ALLOW_HTTP` / `WEBHOOK_ALLOW_PRIVATE` | no | Development only: allow `http://` and private/loopback webhook URLs. Leave unset in production |
| `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` / `VAPID_SUBJECT` | no | Web push. Generate with `flask pwa vapid-keys`; without them push is hidden |
| `AI_PROVIDER` | no | `anthropic` (default when a key is set) or `none` |
| `AI_MODEL` | no | Default `claude-haiku-5-5` |
| `AI_MAX_OUTPUT_TOKENS` / `AI_TIMEOUT_SECONDS` | no | Defaults 900 tokens / 30 seconds |
| `ESIGN_EXTERNAL_PROVIDER` | no | Name of an external e-signature service, for information only — no external integration ships in this release, so signing uses the built-in provider |
| `LOGIN_MAX_ATTEMPTS` / `LOGIN_LOCKOUT_MINUTES` | no | Default 5 / 15 |
| `SALES_EMAIL` | no | Contact address for the Enterprise plan |
| `FIELD_ENCRYPTION_KEYS` | yes (prod) | Fernet key(s) for restricted employee fields; comma-separated, newest first. Rotate: prepend a new key, run `flask crypto rotate`, then remove the old one |
| `BLIND_INDEX_KEY` | yes (prod) | Secret for the Ghana Card uniqueness index. Set once, never change |
| `STORAGE_BACKEND` | no | `database` (default; files in PostgreSQL) or `s3` |
| `S3_BUCKET`, `S3_ENDPOINT_URL`, `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | when `s3` | Any S3-compatible store (AWS S3, Cloudflare R2, Backblaze B2) |
| `TEST_DATABASE_URL` | no | Run the test suite against PostgreSQL |

---

## Development rules (from the master plan)

- One commit and tag per completed stage; migrations live in the repo (`flask db migrate -m "…"`, review, then `flask db upgrade`).
- Every tenant-owned model inherits `TenantScopedMixin`. Take ids from URLs via `get_scoped_or_404()`.
- Every route uses `@permission_required(...)`. Add new permissions to `app/security/permissions.py`, then `flask rbac sync`.
- Record data changes with `audit.record(...)`.
- No inline `<script>` or `on*=` handlers (a test enforces this). Use `data-*` hooks in `app.js`.
- Write tests for every feature, and run them on PostgreSQL before releasing.
- Payroll rates were verified against GRA and SSNIT publications on 22 Nov 2026 (see the Stage 8 report). Before the first live payroll, run a parallel month against your current payroll and compare payslips; when GRA or SSNIT publish a change, add a new rule set in `app/payroll/rules.py`.

## Licence

Proprietary. © HRMaster+. Lucide icons © Lucide contributors (ISC).
