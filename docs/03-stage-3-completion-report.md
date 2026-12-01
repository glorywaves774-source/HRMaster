# Stages 1–3 Completion Report

**Release:** `v0.3.0` · **Date:** 18 Nov 2026 · **Status:** Stages 1, 2 and 3 complete, acceptance criteria met

## 1. Stage objectives

| Stage | Objective | Deliverable |
|---|---|---|
| 1 | Product discovery & technical specification | `docs/01-product-specification.md` |
| 2 | UI/UX design system | `docs/02-design-system.md`, `app/static/`, `app/templates/components/` |
| 3 | Core Flask foundation | Working multi-tenant SaaS foundation (this codebase) |

## 2. Technical explanation

- **App factory** (`app/__init__.py`) with config classes (`app/config.py`), blueprints per area, and a service layer in `app/services/`.
- **Multi-tenancy** (`app/tenancy.py`): shared schema with `organization_id` on every tenant table, enforced by four independent layers:
  1. SQLAlchemy `do_orm_execute` hook adds the tenant filter to every SELECT/UPDATE/DELETE;
  2. `before_flush` write guard raises `TenantViolation` on cross-tenant writes and auto-assigns new rows to the current tenant;
  3. explicit `get_scoped_or_404()` for every id taken from a URL;
  4. permission checks.
  
  Platform staff run in a *platform* context that sees **no** tenant rows unless code opens an explicit `tenant_bypass(reason)`.
- **RBAC** (`app/security/permissions.py`): 42 permissions × 11 roles (3 platform, 8 organization, including Auditor), validated at import, synchronised to the DB by `flask rbac sync`, enforced by `@permission_required`. Seniority ranks stop privilege escalation: users can only grant roles at or below their own, and the last Organization Administrator cannot be removed.
- **Auth:** scrypt password hashing, password policy, account lockout (5 failures → 15 min), generic error messages, open-redirect protection, POST-only logout, deactivated users are signed out on their next request, "strong" session protection.
- **Invitations:** 7-day single-use links; only a SHA-256 hash of the token is stored.
- **Audit:** append-only `audit_logs` with actor, action, target, IP, user agent and JSON details for every sign-in and change.
- **Storage** (`app/storage.py`): logos are validated by content (Pillow), re-encoded to strip metadata, and stored in PostgreSQL, so they **survive Render redeploys**. The interface is ready for an S3-compatible backend in Stage 4.
- **Security headers:** strict CSP (no inline scripts), X-Frame-Options DENY, nosniff, Referrer-Policy, HSTS + Secure cookies in production.

## 3. Features implemented

- [x] Public landing page with modules, segments and GHS pricing (Starter GH₵150 / Professional GH₵350 / Business GH₵750 / Enterprise custom)
- [x] Registration → organization onboarding (type, country, currency, time zone, size) → 14-day trial
- [x] Login, logout, lockout, password change, profile
- [x] Organization dashboard (KPIs, setup checklist, team by role, recent activity, roadmap)
- [x] Users & roles: search, filter, paginate, invite, change role, deactivate/reactivate, revoke invitation
- [x] Organization settings and branding (logo upload, brand colour)
- [x] Organization audit log with filters
- [x] In-app notifications (welcome, role changed, invitation accepted), notification centre, mark all read
- [x] Workspace search (people)
- [x] Platform console: KPIs, organization list/detail, suspend (with reason) and reactivate, platform audit log
- [x] `flask create-superadmin`, `flask rbac sync`, `/healthz`
- [x] Light/dark/system theme, collapsible sidebar, tablet rail, mobile drawer + tab bar, responsive tables

## 4. Database changes

Migration `2f5b4edc9544` creates `organizations`, `users`, `roles`, `permissions`, `role_permissions`, `invitations`, `audit_logs`, `notifications`, `stored_files`. Constraint names are deterministic. Check constraints cover org status and role scope. Composite index `(organization_id, created_at)` on audit logs. The circular FK `organizations.logo_file_id → stored_files` is added after both tables exist, in batch mode so it also works on SQLite.

## 5. Test results

| Suite | Tests | SQLite | PostgreSQL 16 |
|---|---|---|---|
| Authentication | 12 | ✅ | ✅ |
| Onboarding (incl. acceptance journey) | 5 | ✅ | ✅ |
| **Tenant isolation** (HTTP + ORM + schema) | 18 | ✅ | ✅ |
| RBAC matrix (every org role × protected routes) | 12 | ✅ | ✅ |
| Team & invitations | 10 | ✅ | ✅ |
| Platform administration | 7 | ✅ | ✅ |
| Security (headers, CSP, CSRF, uploads, config) | 12 | ✅ | ✅ |
| Migrations (upgrade/downgrade/no drift) | 1 | ✅ | — (verified manually with `flask db check`) |
| **Total** | **77** | **77 passed** | **77 passed** — 93% line coverage |

Also verified manually:
- `flask db upgrade` → `downgrade base` → `upgrade` → `flask db check` on SQLite and PostgreSQL;
- `flask rbac sync` is idempotent;
- a production-mode Gunicorn run with a scripted Chrome walkthrough (register → onboard → invite → accept in a second browser → branding → team → confirm dialog → audit → dark mode → mobile 390px → tablet 900px → platform console → suspended/403/404 pages) produced **no console errors or CSP violations**.

## 6. Acceptance checklist

| Criterion | Status |
|---|---|
| Users can register, log in, create an organization and access a protected dashboard | ✅ `test_full_signup_journey_reaches_protected_dashboard` |
| Tenant isolation passes automated tests | ✅ 18 isolation tests on SQLite **and** PostgreSQL |
| Server-side permission matrix (not hidden buttons) | ✅ `test_routes_enforce_permission_matrix` (all 8 org roles) |
| CSRF protection | ✅ `test_csrf_is_enforced_when_enabled` |
| Audit logging | ✅ |
| Responsive shell, light/dark | ✅ screenshots in `docs/screenshots/` |
| Render-ready | ✅ `render.yaml`, `gunicorn.conf.py`, `/healthz`, production config validation |

## 7. Known limitations (documented, not hidden)

| Limitation | Planned in |
|---|---|
| Invitation links are copied manually; there is no email delivery yet | Stage 17 (notifications/email provider) |
| No password-reset-by-email yet; an administrator can deactivate a user and re-invite them | Stage 17 / 22 |
| No MFA yet | Stage 22 |
| Login is protected by per-account lockout; per-IP rate limiting needs Redis | Stage 22 |
| Plan change/billing is shown but not purchasable; trial expiry is not enforced yet | Stage 18 |
| Custom per-organization roles are not supported (system roles only) | Later stage |
| Consent-based support access for platform staff | Stage 21 |
| S3-compatible object storage for employee photos/documents | Stage 4 |
| CSP allows inline *styles* (used for tenant brand colour); scripts are strict | Review in Stage 22 |
| Legal compliance (Act 843) not claimed; needs legal review | Stage 22 |

## 8. Next-stage dependencies (Stage 4 — Employee management)

- Uses `TenantScopedMixin`, `get_scoped_or_404`, `permission_required("employees.*")` (permissions already in the matrix).
- Needs: an S3-compatible storage backend (bucket + keys as env vars), and a field-encryption key (`FIELD_ENCRYPTION_KEY`) for Ghana Card / salary fields.
- Decision needed: the employee-number format (e.g. `GA-0001`, per-org prefix, configurable).
