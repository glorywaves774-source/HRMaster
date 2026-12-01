# Stage 9 Completion Report: Employee Self-Service

**Release:** `v0.9.0` · **Date:** 23 Nov 2026 · **Status:** complete, acceptance criteria met

## 1. Objectives

Give every employee a mobile-first place to:
- see their day, leave, pay and news;
- keep their personal details up to date (with HR approval);
- request letters and documents;
- send certificates to HR.

On the HR side: a single inbox to process those requests, and targeted announcements with read and acknowledgement tracking.

## 2. Technical explanation

- **Self-service home** (`/app/me/`). Employees whose role is purely self-service get this page as their dashboard at `/app/`. Managers and HR keep the HR dashboard and reach their own home from "Me → My home". It shows:
  - clock in and out (returns to the home page);
  - annual and sick leave balances;
  - the latest net pay (Professional plan and above);
  - quick actions (letters, update details, upload, ask HR, leave);
  - announcements and open requests.
- **Profile changes** (`ProfileChangeRequest`):
  - **Sections:** contact, address, emergency contact, name and marital status, bank and payment.
  - **Validation:** phone numbers, e-mail addresses and GhanaPost digital addresses are checked. Digital addresses are normalised, e.g. `ga1234567` → `GA-123-4567`.
  - **Only changed fields are sent**, as old → new pairs. There is one pending request per section, and the employee can cancel it.
  - **The employee record is not touched until HR approves.**
  - **Name changes** require evidence.
  - **Bank changes** require a bank statement or letter, and an approver with restricted-data access. The approval page carries a fraud-check prompt. After approval the employee gets a security notification ("if you did not ask for this, contact HR immediately"), and draft payroll runs are flagged for recalculation.
  - If HR edited a field after the request was made, the approval reports the overwrite.
  - Change details are stored **encrypted** (they can contain account numbers).
- **HR requests and letters** (`HRRequest`):
  - **Types:** employment confirmation, salary confirmation, introduction letter, copy of a document, general enquiry. Each type has its own required fields.
  - **Letters:** HR previews the letter (watermarked "not issued"), then issues it with a signatory name and title and an optional extra paragraph.
  - **Issued letters** get a sequential reference (`HR/2026/0001`), allocated safely under concurrent issuing. The content is **snapshotted and encrypted**, so later changes to the employee record never alter an issued letter. Employees print or save it as PDF.
  - Letters address the employee by name rather than with pronouns.
  - **Salary letters** can only be seen and issued by users with restricted-data access.
  - **Other request types:** HR responds (with an optional attachment) or declines with a reason.
  - At most 10 open requests per employee.
- **Documents:**
  - **Visibility:** HR uploads now have a "visible to the employee" option, on by default. Confidential documents are never visible to employees.
  - **Employee uploads** (certificate, ID, CV, medical, other) go into a review queue. HR accepts them, or returns them with a reason.
  - All uploads are checked by content (Stage 4 storage rules) and served with `nosniff` and a sandboxing Content-Security-Policy.
- **Announcements:**
  - **Audience:** everyone, or one department including its sub-departments.
  - **Options:** a category, pinning, an expiry date, drafts, archiving, and "acknowledgement required".
  - **When published,** the audience is notified once.
  - **Tracking:** read receipts and acknowledgements per user, with reach statistics and a list of who hasn't acknowledged yet.
  - **Message text** is escaped plain text with paragraphs, so no HTML from authors is ever rendered.
- **Annual tax summary** (`/app/payroll/me/tax/<year>`): month-by-month gross, SSNIT, chargeable income, tax and net pay from approved payroll, with totals. It is printable and clearly labelled as not a GRA certificate.
- **HR desk** (`/app/requests/`): tabs for requests, profile changes, documents and history, with live counts in the sidebar and a dashboard card. **Nobody can approve their own request or change.**
- **Permissions (new):**

  | Permission | Given to |
  |---|---|
  | `profile.self`, `requests.self` | Every self-service role |
  | `requests.manage` | HR Manager, HR Officer and Org Admin |

  Bank changes and salary letters additionally require `employees.sensitive`, so an HR Officer can't see them. All new tables are tenant-scoped.

## 3. Features implemented

| Requirement (M8) | Delivered |
|---|---|
| Profile | View own record (masked ID and account numbers); approval-based updates for 5 sections |
| Payslips | Existing (Stage 8) + annual tax summary + latest pay on home |
| Leave / attendance | Balances and clock-in on home; existing pages |
| Documents | Shared documents, employee uploads with HR review |
| Requests | 5 request types; letters with reference numbers; responses with attachments |
| Announcements | Targeted, pinned, expiring, acknowledgement tracking |
| Mobile | Mobile-first home and pages; tab bar Home / Clock / Leave / Alerts / Me |

Screenshots: `docs/screenshots/110-mobile-ess-home.png` to `127-ess-home-desktop-dark.png`.

## 4. Database changes

Migration `5cc9b07a2480`:
- **New tables:** `profile_change_requests`, `hr_requests` (unique reference per organization), `announcements`, `announcement_reads` (unique per announcement and user).
- **New columns on `employee_documents`:** `shared_with_employee`, `submitted_by_employee`, `review_status` (checked), `review_note`, `reviewed_by_id`, `reviewed_at`.

Existing documents default to "approved" and "shared"; confidential ones stay hidden from employees. Verified up/down and `flask db check` on SQLite and PostgreSQL.

## 5. Test results

| Suite | Tests | SQLite | PostgreSQL 16 |
|---|---|---|---|
| Stages 1–8 | 198 | ✅ | ✅ |
| Stage 9 (`tests/test_ess.py`) | 12 | ✅ | ✅ |
| **Total** | **210** | **210 passed** | **210 passed** — 91% coverage |

The Stage 9 tests cover:
- **Home:** the home page as the employee dashboard, and the clock returning there; the unlinked-user guidance.
- **Profile changes:** a contact change through approval; a bank change needing evidence and a restricted approver, encrypted at rest, with the security notice and the switch to mobile money; self-approval blocked; name-change evidence; digital address normalisation; cancellation.
- **Letters and requests:** reference sequencing, the frozen snapshot and the preview watermark; salary-letter access and encryption; responses with attachments, decline and cancel.
- **Documents:** visibility of confidential and unshared documents; content-sniffing rejection; the review queue.
- **Announcements:** department audiences, drafts, expiry, acknowledgement, HTML escaping.
- **Isolation and pages:** tenant isolation; every page renders; no full account number on the bank form.

**Browser check (production mode on PostgreSQL):**
- The employee, on a 390 px phone: accepted the invite, used the home page, profile, bank and contact changes, requested a salary letter and uploaded a certificate.
- HR, on desktop: reviewed and approved both changes, issued the letter and accepted the certificate.
- The employee then viewed and printed the letter and acknowledged the policy announcement. HR checked the acknowledgement stats and dashboard, and the dark mode home page.
- **No console errors and no 4xx/5xx responses.**

**Fixed during testing:**
- The HR desk's profile-changes tab crashed when it had items (`extract` is not a Jinja filter). The tests only loaded it empty; a test now covers it.
- The letter addressee lost its line breaks (single-line field → two-line text area).
- Two leave tests from Stage 7 depended on the date: in late November a "25-day" request crosses into the next year, so neither year runs out of balance. They are now independent of the date.
- One leave test checked the old employee dashboard card, which is now the self-service home.

## 6. Acceptance checklist

| Criterion | Evidence |
|---|---|
| Employees can't change their own record directly | Contact/bank tests: the record changes only after approval |
| Restricted data is protected | Bank changes and salary letters hidden from HR Officer; encrypted request data; masked numbers |
| No self-approval | `test_cannot_approve_own_change…` |
| Letters are reproducible | Reference + frozen snapshot test |
| Announcements reach the right people | Department audience + notification tests |
| Tenant-isolated | `test_ess_tenant_isolation` |

## 7. Known limitations

| Limitation | Planned |
|---|---|
| Letters are printed or saved as PDF from the browser; there is no server-side PDF, digital signature or QR verification yet | Stage 17 (documents) |
| Letter wording is fixed (three templates + one optional paragraph per letter); organizations can't edit the templates | Letter template editor, Stage 17 |
| Notifications are in-app only (no e-mail or SMS) | Stage 17 |
| Profile changes don't cover next of kin, dependants or qualifications as structured data (qualifications are uploaded as documents) | Stage 13 (training/qualifications) |
| No workflow routing (e.g. a department head before HR) for requests | Stage 12 (workflows) |
| Announcements are plain text: no images or attachments | On request |
| The tax summary is the employer's record, not a GRA certificate | By design |

## 8. Decisions taken

1. **Approval for every profile change** (not just bank details): HR stays the owner of record accuracy, which matters for SSNIT and GRA filings.
2. **Restricted approvers for bank changes, plus evidence:** payroll diversion through fake bank-change requests is a common fraud.
3. **Frozen letter snapshots:** an issued letter must say what it said on the day it was issued.
4. **Self-service-only users get the home page at `/app/`:** one clear landing page per role.

## 9. Next stage: Stage 10, Recruitment

Vacancies linked to positions and establishment, a public careers page per organization, applications with CV upload, a pipeline board, interview scheduling and scoring, and offer letters that convert to employee records.
