# Stage 4 Completion Report: Employee Management

**Release:** `v0.4.0` · **Date:** 19 Nov 2026 · **Status:** complete, acceptance criteria met

## 1. Objectives

Give authorized HR users a complete, secure employee register: personal and employment records, restricted data, documents, contracts and employment history. Unauthorized users must not reach restricted information.

## 2. Technical explanation

- **Service layer** (`app/services/employees.py`) holds every rule: numbering, validation, scope, movements, contracts, files and export. Routes in `app/blueprints/employees.py` and `structure.py` stay thin, so recruitment (Stage 10), self-service (Stage 9) and the API (Stage 20) can reuse the same logic and audit trail.
- **Field-level encryption** (`app/security/crypto.py`):
  - Ghana Card, SSNIT number, TIN, bank account number, basic salary and salary history are stored as Fernet tokens (AES-128-CBC + HMAC-SHA256).
  - Keys come from `FIELD_ENCRYPTION_KEYS`. Multiple keys allow rotation without downtime (`flask crypto rotate`).
  - Ghana Card uniqueness uses a keyed HMAC **blind index**, so the number is never stored in clear.
  - A wrong key fails loudly (`DecryptionError`) instead of returning garbage.
- **Scope rules** (`scoped_employees`):
  - `employees.view_all` (Org Admin, HR Manager, HR Officer, Finance Officer) → the whole organization.
  - `employees.view` alone (Department Head, Supervisor) → only direct reports and staff of departments they head. This is driven by data (the department's head, each employee's supervisor), not by role names.
  - Employees and Auditors have no directory access.
- **Restricted data** (`employees.sensitive`: Org Admin, HR Manager, Finance Officer):
  - Without the permission, restricted fields are masked, removed from edit forms, ignored if posted anyway, and left out of exports.
  - Audit entries record *which* restricted fields changed, never their values.
- **Storage** (`app/storage.py`): a pluggable backend.
  - `database` (default): files in PostgreSQL, so they survive Render redeploys with no extra service.
  - `s3`: any S3-compatible store (AWS S3, Cloudflare R2, Backblaze B2).
  - Every file is validated by content, not by name: magic bytes for PDF/PNG/JPEG/WebP, ZIP structure for DOCX/XLSX, and macro-enabled Office files are rejected.
  - Photos are re-encoded, which strips EXIF/GPS data and corrects orientation.
  - Downloads stream through the app with `attachment`, `nosniff` and sandbox CSP headers, and each download is audited.
- **Numbering:** the per-organization prefix comes from the organization's initials (e.g. Grace Academy Kumasi → `GAK-0001`) and can be changed in Settings. A row lock prevents duplicates under concurrent saves on PostgreSQL. HR can enter legacy numbers when migrating; auto-numbering skips numbers already taken.

## 3. Features implemented

| Area | Delivered |
|---|---|
| Registration | Employee number (auto or legacy), title, names, gender, DOB (age check ≥ 14), marital status, nationality, email, phones, address, GhanaPost digital address (validated), emergency contact, passport photo |
| Employment | Department, position (must match department), supervisor (cycle-safe), employment type (permanent, contract, temporary, part-time, casual, intern, National Service, consultant), employment date, probation end (status "On probation") |
| Restricted | Ghana Card (format `GHA-123456789-0`, unique per organization), SSNIT, TIN, bank, branch, account number, basic salary and currency |
| Profile | Tabs: Overview, Employment, History, Contracts, Documents; direct reports; service length; contract expiry badge |
| Movements | Promotion (optional salary change), transfer (department / position / supervisor), confirmation, suspension, reinstatement, resignation, termination, retirement, death in service. Exits deactivate the linked login, end active contracts and clear department-head roles |
| History | Full movement log: department history, position history, status history, and salary history (restricted users only) |
| Contracts | Types, reference, start/end, linked signed copy; a new contract supersedes the old one; expiring-in-30-days badge and dashboard count |
| Documents | 10 categories, title, expiry date, confidential flag (restricted users only), upload / view / download / delete |
| ID cards | Printable CR80 front and back with logo, photo, number, position, department and return address; "Print or save as PDF" |
| List | Search (name, number, email, phone, full name), filters (department, current/former/status, type), sort (name, number, newest, department), pagination |
| Export | CSV with UTF-8 BOM (Ghanaian characters such as Ɛ and Ɔ open correctly in Excel), formula-injection protection, restricted columns only for permitted users, audited |
| Structure | Departments (code, parent, head, close/reopen with safeguards), positions (department, grade, archive/restore) |
| Self-service link | "Invite to self-service" creates a login invitation linked to the employee record |
| Dashboard | Headcount, new hires this month, exits this month, contracts expiring, staff by department, gender split, setup checklist steps |
| Settings | Employee number prefix |
| CLI | `flask crypto generate-key`, `flask crypto rotate` |

## 4. Database changes

Migration `65134ccb2be9`:
- **New tables:** `departments`, `positions`, `employees`, `employee_movements`, `employment_contracts`, `employee_documents`.
- **New columns:** `organizations.employee_number_prefix` / `employee_number_seq`, `invitations.employee_id`, `stored_files.backend` / `storage_key`. `stored_files.data` becomes nullable (S3 rows).
- **Constraints:** unique `(organization_id, employee_number)`, `(organization_id, ghana_card_hash)`, `(organization_id, name)` and `(organization_id, code)` for departments, and `(organization_id, department_id, title)` for positions. Check constraints on statuses and types.
- **Upgrade path:** the circular key departments ↔ employees is added after both tables exist. The upgrade was verified on a database holding Stage 3 data.

## 5. Test results

| Suite | Tests | SQLite | PostgreSQL 16 |
|---|---|---|---|
| Stage 3 suites (auth, onboarding, isolation, RBAC, team, platform, security, migrations) | 77 | ✅ | ✅ |
| Employees: numbering, validation, encryption at rest, masking, scope, movements, exits, contracts, photos, documents, S3 (moto), list/search/sort, export, ID card, structure, dashboard, key rotation | 27 | ✅ | ✅ |
| Employee tenant isolation: URL tampering (GET and POST), cross-tenant references, lists/search/export/dashboard | 5 | ✅ | ✅ |
| **Total** | **109** | **109 passed** | **109 passed** — 92% coverage |

Manual verification:
- Upgrade and downgrade of both migrations, and `flask db check` (no drift), on both databases.
- A production-mode Gunicorn run with a scripted Chrome session: 3 departments, 5 positions and 6 employees created, then photo upload, PDF upload, promotion with salary change, contract, ID card, CSV download, and desktop + 390 px mobile views. **No console errors or CSP violations.**

## 6. Acceptance checklist

| Criterion | Evidence |
|---|---|
| Authorized HR users register, update, search and manage employees | `test_register_employee_*`, `test_promotion_transfer_and_history`, `test_list_search_filter_sort` |
| Unauthorized users cannot access restricted employee information | `test_restricted_fields_masked_and_not_editable_without_permission`, `test_confidential_documents_require_sensitive_permission`, `test_employee_role_has_no_directory_access`, `test_department_head_and_supervisor_scope` |
| Strict tenant isolation | `tests/test_employee_isolation.py` (5 tests, 20+ endpoints) |
| Protected document access and secure uploads | `test_documents_upload_validation_download_and_delete` |
| Audit trails | created, updated, promoted, transferred, status changes, contracts, photo, document upload/download/delete, ID card, export |
| Ghana Card restricted and secure | encryption at rest, blind index, masking, uniqueness tests |

## 7. Known limitations

| Limitation | Planned |
|---|---|
| Plan employee limits (Starter 25, etc.) are not enforced yet | Stage 18 (billing) |
| Bulk import from Excel/CSV not built (manual entry or legacy numbers only) | Stage 5 add-on, or on request |
| Department hierarchy is stored (parent) but there is no organogram chart yet; a department head sees only direct members, not sub-departments | Stage 5 |
| Contract-expiry and probation reminders show in the UI; no email/SMS yet | Stage 17 |
| Document version control and e-signatures | Stage 14 |
| Attendance, leave and payroll summaries on the profile are placeholders | Stages 6–8 |
| ID card has no QR/barcode yet | Stage 6 (attendance kiosks) |
| Employees cannot yet view their own record (self-service) | Stage 9 |
| Uploaded files are not virus-scanned (type validation only) | Stage 22 (ClamAV or provider scanning) |

## 8. Decisions taken (please confirm or change)

1. **Employee number format:** organization initials + 4-digit sequence (`GAK-0001`), prefix editable in Settings, legacy numbers allowed.
2. **Finance Officer** can see restricted fields (they need salary and bank details for payroll). **HR Officer** cannot. Change this in `app/security/permissions.py`, then run `flask rbac sync`.
3. **Default storage is PostgreSQL.** Switch to `STORAGE_BACKEND=s3` with Cloudflare R2 or Backblaze B2 once document volume grows; existing files keep working.

## 9. Next-stage dependencies (Stage 5: organization structure)

Builds on `departments.parent_id` and `head_employee_id` and on `employees.supervisor_id`: organogram view, reporting-line chart, sub-department scope for heads, job grades as a managed list, and staff allocation reports.
