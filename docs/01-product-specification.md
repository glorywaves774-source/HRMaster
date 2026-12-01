# HRMaster+ — Product Specification & Technical Architecture (Stage 1)

*Human Resource Management. Simplified.*

| Item | Value |
|---|---|
| Product | HRMaster+ |
| Category | Multi-tenant Human Resource Management SaaS (HRMS) |
| Initial market | Ghana |
| Expansion | International — country-specific rules are data, not code |
| Business model | Subscription SaaS, priced by plan and employee count; enterprise add-ons |
| Positioning | Premium enterprise HR platform |
| Document status | v1.0 — baseline for Stages 2–25 |

---

## 1. Product vision

HRMaster+ gives every organization (private companies, NGOs, schools, hospitals, government institutions, SMEs and large corporations) a secure, independent workspace in which to run the full employee lifecycle: hire → onboard → manage → pay → develop → separate.

### Product objectives

1. Digitize HR operations and remove paper registers.
2. Centralize employee records in one authoritative source.
3. Automate payroll and Ghana statutory deductions (PAYE, SSNIT Tier 1/2), using a rules engine that can take on other countries.
4. Improve attendance management, including biometric devices.
5. Simplify leave and performance management.
6. Produce accurate, permission-aware HR reports.
7. Give employees self-service on desktop and mobile.
8. Reduce administrative workload through workflows and reminders.
9. Host many organizations on one platform with strict isolation.
10. Provide secure access from anywhere.

---

## 2. Business requirements

| ID | Requirement |
|---|---|
| BR-1 | An organization can sign up, configure its workspace and start a free trial without contacting sales. |
| BR-2 | Revenue comes from recurring subscriptions (monthly/annual), tiered by plan and employee count. |
| BR-3 | Ghana-first: GHS currency, Ghana Card, GRA PAYE, SSNIT, Ghana public holidays, Paystack/Hubtel/MoMo payments. |
| BR-4 | International-ready: country, currency, timezone, statutory rules and leave policies are configurable per organization. |
| BR-5 | Platform operators manage tenants and billing without default access to tenant employee data. |
| BR-6 | Data protection obligations (Ghana Data Protection Act, 2012 — Act 843) are designed in from the start; legal compliance is confirmed by legal review before launch. |
| BR-7 | Add-on revenue: payroll processing, premium recruitment, custom branding, implementation/onboarding services. |

### Proposed launch pricing (not market-validated)

| Plan | Monthly (GHS) | Intended size | Key inclusions |
|---|---|---|---|
| Starter | GH₵150 | up to 25 employees | Employees, attendance, leave, self-service |
| Professional | GH₵350 | up to 100 employees | + Payroll (PAYE/SSNIT), performance, documents |
| Business | GH₵750 | up to 300 employees | + Recruitment, training, employee relations, analytics, API |
| Enterprise | Custom | 300+ | + SSO, dedicated support, custom branding, SLA, on-boarding services |

Annual billing: 2 months free (proposed). All plans begin with a 14-day trial.

---

## 3. User roles

### Platform level (no tenant)

| Role | Purpose |
|---|---|
| Super Administrator | Manages tenants, plans, platform configuration and platform staff. |
| Platform Support Administrator | Helps tenants. May open a time-limited, audited **support session** only when a tenant admin grants consent. |
| Platform Finance Administrator | Subscriptions, invoices, revenue reporting. No employee data. |

### Organization level (always bound to one tenant)

| Role | Summary |
|---|---|
| Organization Administrator | Owns the workspace: settings, branding, users and roles, all modules. |
| HR Manager | Full HR operations: employees, attendance, leave, performance, recruitment, training, relations, HR reports. |
| HR Officer | Registers and updates employees, manages documents, processes HR requests. |
| Finance Officer (Accountant) | Payroll processing, payroll and statutory reports, payment records. |
| Department Head | Sees own department(s); approves leave; reviews attendance; performance reviews. |
| Supervisor | Sees direct reports; reviews attendance; approves assigned requests; gives feedback. |
| Employee | Self-service: own profile, payslips, leave, attendance, documents, announcements. |
| Auditor | Read-only access to audit logs and reports, with no edit rights. |

The **permission matrix** is defined in code (`app/security/permissions.py`), seeded into the database (`roles`, `permissions`, `role_permissions`) and enforced on the server for every route. Hiding a button is a convenience only. Scope rules (own record / own team / own department / whole organization) are applied in the service layer.

---

## 4. Personas & key journeys

| Persona | Context | Primary journeys |
|---|---|---|
| **Ama, HR Manager**, private school (80 staff), Kumasi | Excel and paper files; month-end chaos | Onboards school → imports staff → runs leave and attendance → sends payroll to bursar |
| **Kwame, Finance Officer**, NGO (45 staff), Accra | Calculates PAYE/SSNIT in spreadsheets | Reviews payroll run → approves → exports bank schedule, PAYE and SSNIT reports |
| **Dr. Mensah, Department Head**, hospital | Approves leave on paper; shift rosters | Mobile approval of leave; views team attendance; completes appraisals |
| **Efua, Employee**, any org | Wants payslips and leave balance without visiting HR | Logs in on phone → checks payslip → applies for leave → tracks approval |
| **Kofi, Organization Admin**, SME | Owner-manager; wants control and low cost | Signs up → creates workspace → invites HR/finance → chooses plan → pays via MoMo |
| **Platform Super Admin** (HRMaster+ team) | Operates the SaaS | Monitors tenants, suspends non-paying tenants, reviews revenue |

### Journey: organization sign-up (Stage 3 — implemented)

```
Landing page → Create account (name, email, password)
  → Onboarding: organization name, type, country, timezone, currency, size
  → Workspace created (unique slug), 14-day trial, user becomes Organization Admin
  → Organization dashboard → Settings (branding, logo) → Team (invite HR, finance…)
```

### Journey: leave request (Stage 7)

```
Employee applies → balance checked → routed to Supervisor/Dept Head per policy
  → approve/reject (notification) → balance updated → attendance calendar updated → payroll (unpaid leave)
```

### Journey: monthly payroll (Stage 8)

```
Period opened → inputs (salary structures, allowances, attendance/overtime, unpaid leave, loans)
  → calculate with effective-dated statutory rule set (version recorded)
  → review → approve (Finance + Org Admin) → lock → payslips published to ESS
  → PAYE, SSNIT, bank schedule, accounting export
```

---

## 5. Functional requirements by module

Each module lists its main capabilities and the stage that delivers it. Modules marked **★** are enterprise extras from the product direction.

| # | Module | Key capabilities | Stage |
|---|---|---|---|
| M1 | Identity & access | Sign-up, login, logout, password hashing, sessions, CSRF, lockout, invitations, RBAC, MFA (later) | 3, 22 |
| M2 | Tenancy & organization | Workspaces, onboarding, branding/logo, settings, suspension, audit logs | 3, 21 |
| M3 | Organization structure | Departments, positions, job grades, reporting lines, organogram | 5 |
| M4 | Employee management | Biodata, Ghana Card (encrypted, restricted), photos, employment info, history, documents, ID cards, movements (promotion, transfer, resignation, termination, retirement), export | 4 |
| M5 | Attendance & time | Clock-in/out, breaks, lateness, overtime, shifts, schedules, public holidays, corrections, **biometric device framework** (adapter per vendor) | 6 |
| M6 | Leave | Leave types, entitlements, balances, accrual, multi-step approval, calendar, policies by org/country | 7 |
| M7 | Payroll | Salary structures, allowances, deductions, overtime, bonuses, **effective-dated statutory rule sets** (GH PAYE bands, SSNIT 13.5% / 5.5% split, Tier 2), runs, approval, lock, reversal, payslips, statutory and bank reports | 8 |
| M8 | Employee self-service | Profile, payslips, leave, attendance, documents, requests, announcements | 9 |
| M9 | Recruitment | Vacancies, public job page, applications, CVs, pipeline stages, interviews, scoring, offers, **convert candidate → employee** | 10 |
| M10 | Performance | Cycles, templates, KPIs/objectives, self → supervisor → dept head → HR review, scoring, development plans | 11 |
| M11 | Training & development | Programmes, calendar, providers, nominations, approvals, costs, certificates, skills inventory, evaluations | 12 |
| M12 | Employee relations | Incidents, disciplinary cases, hearings, evidence, sanctions, appeals, grievances — confidential ACL | 13 |
| M13 | Documents & contracts | Categories, versions, expiry & renewal reminders, generated letters, e-signature provider adapter | 14 |
| M14 | AI HR assistant | Policy Q&A, drafting, summaries — permission-filtered retrieval, no autonomous employment decisions | 15 |
| M15 | Reporting & analytics | Dashboards (Chart.js), standard reports, filters, Excel/PDF/CSV export, scheduled reports | 16 |
| M16 | Notifications | In-app, email, SMS, push; templates; delivery logs; retries | 17 |
| M17 | Subscription & billing | Plans, trial, employee-based pricing, Paystack/Hubtel (webhook-verified), invoices, grace period, suspension | 18 |
| M18 | Mobile / PWA | Installable PWA, employee-first mobile UI, API for future native apps | 19 |
| M19 | Integrations & API | REST API, API keys/OAuth, scopes, rate limits, webhooks, integration logs | 20 |
| M20 | Platform administration | Tenants, plans, revenue, usage, announcements, consent-based support access | 21 |
| ★ | Staff loans | Loan requests, approval, repayment schedule → payroll deduction | 8 (ext.) |
| ★ | Asset allocation | Asset register, assignment to employees, return on exit | 14 (ext.) |
| ★ | Staff welfare | Welfare contributions, benefits claims | 8 (ext.) |
| ★ | HR task management | Tasks assigned to HR staff; onboarding/offboarding checklists | 9 (ext.) |
| ★ | Announcements | Org-wide / department announcements | 17 |

---

## 6. Module interactions & dependencies

```mermaid
flowchart LR
  IAM[M1 Identity & Access] --> TEN[M2 Tenancy]
  TEN --> ORG[M3 Org Structure]
  ORG --> EMP[M4 Employees]
  EMP --> ATT[M5 Attendance]
  EMP --> LEAVE[M6 Leave]
  LEAVE --> ATT
  ATT --> PAY[M7 Payroll]
  LEAVE --> PAY
  EMP --> PAY
  REC[M9 Recruitment] -->|hire| EMP
  EMP --> PERF[M10 Performance]
  PERF --> TRN[M11 Training]
  EMP --> REL[M12 Relations]
  EMP --> DOC[M13 Documents]
  PAY --> ESS[M8 Self-service]
  LEAVE --> ESS
  ATT --> ESS
  DOC --> ESS
  NOTIF[M16 Notifications] -.-> LEAVE & PAY & DOC & REC
  RPT[M15 Reports] -.reads.-> EMP & ATT & LEAVE & PAY & REC & PERF & TRN
  AI[M14 AI Assistant] -.permission-filtered reads.-> RPT & DOC
  BILL[M17 Billing] --> TEN
  API[M19 API] -.-> EMP & ATT
```

| Module | Hard dependencies | Feeds |
|---|---|---|
| Employees | Tenancy, Org structure | Every downstream module |
| Attendance | Employees, shifts, holidays | Payroll (overtime, absence), reports |
| Leave | Employees, org structure (approvers) | Attendance calendar, payroll (unpaid leave) |
| Payroll | Employees, compensation, attendance, leave, statutory rule sets | Payslips, ESS, statutory/bank reports, accounting export |
| Recruitment | Org structure (positions) | Employees (conversion, no re-keying) |
| Performance | Employees, org structure (review chain) | Training needs, promotions |
| Billing | Tenancy | Feature gating (plan limits) across all modules |

---

## 7. Non-functional requirements

| Area | Requirement |
|---|---|
| Security | OWASP ASVS L2 target; server-side authorization on every request; CSRF on every form; hashed passwords (scrypt); sensitive fields (Ghana Card, salary, bank) encrypted at rest; audit trails on every change |
| Tenant isolation | Organization ID on every tenant row; automatic ORM tenant filter; write guard; scoped lookups; automated isolation tests in CI |
| Privacy | Least privilege; confidential ACL for relations cases; platform staff need tenant consent; data retention and export/delete procedures (Act 843) |
| Performance | P95 page < 500 ms for 10k-employee tenants; payroll for 5,000 employees < 2 min (background job) |
| Availability | 99.5% target at launch on Render; daily backups, tested restore |
| Scalability | Stateless web tier (Gunicorn workers); Redis + Celery workers for payroll, reports and notifications |
| Usability | Responsive (mobile/tablet/desktop), light & dark mode, WCAG 2.1 AA contrast, keyboard accessible |
| Localization | Currency, timezone, date format per org; English first; i18n-ready strings |
| Maintainability | App factory, blueprints per module, service layer, migrations for every schema change, tests per feature |
| Observability | Structured logs, request IDs, error tracking (Sentry-compatible), audit log |

---

## 8. System architecture

```mermaid
flowchart TB
  subgraph Clients
    B[Browser — desktop/tablet]
    M[Mobile PWA]
    X[3rd-party / native apps via REST API]
    D[Biometric terminals]
  end
  subgraph Render
    W[Gunicorn + Flask app\nblueprints · services · RBAC · tenant guard]
    Q[Celery workers\npayroll · reports · notifications · device sync]
    C[(Redis\nqueue · cache · rate limits)]
    P[(PostgreSQL\nall tenants, organization_id on every row)]
  end
  S[(Object storage\nS3-compatible: photos, documents)]
  PAY[Paystack / Hubtel / Stripe]
  MSG[Email · SMS · Push providers]
  AIP[AI provider]
  B & M --> W
  X --> W
  D -->|adapter / import| W
  W --> P
  W --> C
  C --> Q
  Q --> P
  W & Q --> S
  PAY -->|signed webhooks| W
  Q --> MSG
  W --> AIP
```

### Application layering

```
app/
  blueprints/<module>/   routes + forms (thin)
  services/              business logic, workflows, calculations
  models/                SQLAlchemy models (TenantScopedMixin)
  security/              permission matrix, decorators
  tenancy.py             tenant context, ORM filter, write guard
  storage.py             file storage abstraction (local → S3)
  templates/ static/     design system + module UIs
```

---

## 9. Multi-tenancy design

**Model:** shared database, shared schema, `organization_id` column on every tenant-owned table. This is the cheapest model to run on Render, and the guards below protect it:

1. **Schema:** `organization_id` is `NOT NULL`, indexed, with a foreign key to `organizations`. Composite unique keys include it (e.g. `(organization_id, employee_number)`).
2. **Request context:** the tenant comes from the authenticated user, never from a URL or form field.
3. **Automatic read filter:** a SQLAlchemy `do_orm_execute` hook adds `WHERE organization_id = :current` to every ORM query on tenant-scoped models.
4. **Write guard:** a `before_flush` hook rejects inserts/updates whose `organization_id` differs from the current tenant.
5. **Scoped lookups:** `get_scoped_or_404()` for every id taken from a URL.
6. **Permission check:** `@permission_required(...)` on every route.
7. **Platform bypass:** only via an explicit `tenant_bypass()` context, used by platform-admin code paths and always audited.
8. **Tests:** two-tenant fixtures that try cross-tenant reads, writes and URL tampering.

Future option: PostgreSQL Row-Level Security as a fourth database-level layer.

---

## 10. Database plan (all stages)

Every table marked **T** carries `organization_id` (FK, NOT NULL, indexed).

| Domain | Tables |
|---|---|
| Platform | `organizations`, `plans`, `subscriptions`, `payments`, `invoices`, `platform_settings` |
| Identity | `users` (T, nullable org for platform staff), `roles`, `permissions`, `role_permissions`, `invitations` (T), `api_keys` (T) |
| Audit | `audit_logs` (T, nullable for platform events) |
| Structure | `departments` (T), `positions` (T), `job_grades` (T) |
| Employees | `employees` (T), `employee_documents` (T), `employment_contracts` (T), `employee_movements` (T), `emergency_contacts` (T) |
| Attendance | `shifts` (T), `work_schedules` (T), `attendance_records` (T), `attendance_corrections` (T), `public_holidays` (country/T), `biometric_devices` (T), `device_sync_logs` (T) |
| Leave | `leave_types` (T), `leave_policies` (T), `leave_balances` (T), `leave_applications` (T), `leave_approvals` (T) |
| Payroll | `statutory_rule_sets` (country, effective_from, version, JSON rules), `pay_components` (T), `salary_structures` (T), `employee_compensation` (T), `payroll_periods` (T), `payroll_runs` (T), `payroll_lines` (T, with `rule_set_version` and `calculation_breakdown` JSON), `payslips` (T), `staff_loans` (T) |
| Recruitment | `vacancies` (T), `applicants` (T), `applications` (T), `interviews` (T), `assessments` (T), `offers` (T) |
| Performance | `appraisal_cycles` (T), `appraisal_templates` (T), `objectives` (T), `appraisals` (T), `appraisal_reviews` (T) |
| Training | `training_programmes` (T), `training_providers` (T), `nominations` (T), `certificates` (T), `skills` (T) |
| Relations | `cases` (T), `case_events` (T), `case_access` (T), `grievances` (T) |
| Documents | `documents` (T), `document_versions` (T), `document_categories` (T) |
| Comms | `notifications` (T), `notification_deliveries` (T), `announcements` (T) |
| Integrations | `integration_credentials` (T, encrypted), `webhook_endpoints` (T), `integration_logs` (T) |
| Assets/welfare | `assets` (T), `asset_assignments` (T), `welfare_schemes` (T) |

Conventions: integer primary keys; `created_at`/`updated_at` on every table; soft status columns rather than hard deletes for HR records; `ON DELETE RESTRICT` for HR history and `CASCADE` only for pure child rows; every schema change through Alembic migrations.

---

## 11. Security architecture

| Control | Design |
|---|---|
| Authentication | Email + password (scrypt hash), MFA via TOTP (Stage 22), lockout after 5 failures for 15 min, secure password reset tokens |
| Sessions | Server-signed cookies, `HttpOnly`, `Secure`, `SameSite=Lax`, 8-hour lifetime, session protection "strong" |
| CSRF | Flask-WTF on every POST; JSON API uses token auth instead |
| Authorization | Permission matrix + scope rules; deny by default |
| Tenant isolation | See §9 |
| Input validation | WTForms validators server-side; length limits; enumerations |
| Output encoding | Jinja2 autoescape; strict Content-Security-Policy (no inline scripts) |
| Uploads | Allow-list of extensions + content sniffing (Pillow for images), size limit, random filenames, served only through authorized routes |
| Sensitive data | Field-level encryption (Fernet/KMS key) for Ghana Card, bank and salary; masked display |
| Audit | Append-only `audit_logs` (who, what, when, IP, user agent, details) |
| Secrets | Environment variables only; `.env` never committed |
| Transport | HTTPS on Render; HSTS |
| Platform staff | No default tenant data access; consent-based, time-boxed, audited support sessions |
| Compliance | Act 843 register with the Data Protection Commission; data processing agreement for tenants; legal review before launch |

---

## 12. Integration requirements

| Integration | Approach | Stage |
|---|---|---|
| Biometric devices (ZKTeco, Suprema, Hikvision, etc.) | Adapter interface per vendor (push/pull SDK or CSV import); no assumption of a common protocol | 6, 20 |
| Paystack / Hubtel (GH), Stripe (intl.) | Server-side initialization; **signed webhook** verification is the only source of truth | 18 |
| Email (SMTP / Postmark / SES), SMS (Hubtel, mNotify, Twilio), Push (Web Push) | Provider interface + delivery logs + retries | 17 |
| Accounting (QuickBooks, Xero, Sage) | Journal export (CSV) first, then API | 8, 20 |
| AI provider | Configurable provider, per-tenant usage limits, permission-filtered context | 15 |
| Object storage | S3-compatible (AWS S3, Cloudflare R2, Backblaze B2) | 4, 24 |
| E-signature | Provider adapter (e.g. Dropbox Sign/DocuSign) | 14 |
| Identity / Ghana Card verification | NIA services where available | 20 |

---

## 13. Development roadmap

The 25-stage master plan is canonical. The product-direction roadmap maps onto it as follows:

| Phase | Master stages | Product-direction stages | Deliverable |
|---|---|---|---|
| Foundation | 1 Spec · 2 Design · 3 Core Flask | 1, 2, 3 (landing + auth), 4 (multi-tenancy), 5–6 (base super-admin & org management) | **This release** |
| HR operations | 4 Employees · 5 Structure · 6 Attendance · 7 Leave | 7, 8 | Core HRIS |
| Payroll & workforce | 8 Payroll · 9 ESS · 10 Recruitment · 11 Performance · 12 Training · 13 Relations · 14 Documents | 9–12 | Full HRMS |
| Intelligence | 15 AI · 16 Analytics · 17 Notifications | 13 | Insight & comms |
| SaaS business | 18 Billing · 19 PWA · 20 API · 21 Platform admin | 14 | Commercial SaaS |
| Production | 22 Security · 23 QA · 24 Deployment · 25 Launch | 15, 16 | Go-live |

Recommended path: finish Stages 4–8 next (employees → structure → attendance → leave → payroll) before AI, mobile or billing.

---

## 14. Deployment strategy

- **Source control:** one GitHub repository, one commit (and tag) per completed stage, migrations committed.
- **Hosting:** Render web service (Gunicorn) + Render PostgreSQL; `render.yaml` blueprint; later a Render background worker (Celery) + Render Key Value (Redis).
- **Release flow:** push to `main` → Render auto-deploy → `flask db upgrade` runs before Gunicorn starts.
- **Storage:** production uploads go to S3-compatible object storage; Render's disk is ephemeral.
- **Environments:** development (SQLite/Postgres), test (SQLite + Postgres), production (Postgres).
- **Backups:** Render managed Postgres backups plus a periodic logical dump to object storage; quarterly restore test.
