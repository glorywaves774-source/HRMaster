# Stage 7 Completion Report: Leave Management

**Release:** `v0.7.0` · **Date:** 22 Nov 2026 · **Status:** complete, acceptance criteria met

## 1. Objectives

Configurable leave policies with Ghana-compliant defaults, reliable balances, a clear approval workflow (line manager → HR), a leave calendar, and leave that flows into attendance (and, from Stage 8, payroll).

## 2. Technical explanation

- **Policies** (`LeaveType`): unit (working days or calendar days), paid/unpaid, accrual (up front, monthly, or per request), annual entitlement, maximum per request, carry-over cap, eligibility after N months of service, gender restriction, attachment required, HR approval required, minimum notice, allow negative balance, legal note, sort order, archive.
- **Ghana defaults** (one click, idempotent), following the Labour Act 2003 (Act 651):

  | Type | Default | Basis |
  |---|---|---|
  | Annual | 15 working days, eligible after 12 months, carry over up to 5 | Act 651 s.20 minimum |
  | Sick | 10 working days, medical certificate required | Organization policy (Act 651 requires a certificate, not a day count) |
  | Maternity | 98 calendar days per request (14 weeks), female, HR approval | Act 651 s.57 minimum is 12 weeks (+2 for abnormal/multiple births); 14 weeks set as a common practice default, editable |
  | Paternity | 5 working days, male | Organization policy — not yet statutory |
  | Compassionate | 5 working days | Organization policy — not yet statutory |
  | Study | 30 working days, HR approval, 14 days' notice | Organization policy |
  | Unpaid | per request, HR approval | Organization policy |

  Each default carries a legal note shown to HR. All values are editable.
- **Balances are derived, never stored:** `entitlement + adjustments − approved − pending`. Nothing can drift out of sync when a request is cancelled, rejected or edited.
  - Entitlement is pro-rated by months served in the year of hire, honours `eligible_after_months`, and accrues monthly for monthly-accrual types.
  - Adjustments are typed (`adjustment`, `carry_over`, `opening`) with a reason, an author and an audit log entry. Opening balances let organizations migrate from another system.
- **Day counting** uses each employee's own work schedule and the organization's holidays (Stage 6 `Calendar`). Working-day leave skips rest days and public holidays; calendar-day leave counts every day. A request spanning 31 Dec–Jan is split across the two leave years.
- **Approval workflow:**
  1. Step 1 — **line manager**: the employee's supervisor, otherwise the head of the nearest department up the hierarchy. If neither exists or has no user account, the request goes straight to HR.
  2. Step 2 — **HR**, only for types that require it (maternity, study, unpaid by default).
  - Rejection requires a note. The balance is re-checked at approval time. Employees cannot approve their own requests.
  - Approvers and the employee are notified in-app at each step.
- **Validation:** dates in order; backdating limited to 7 days for self-service (HR can record any past leave); minimum notice; attachment; gender; maximum per request; overlap with another pending/approved request; balance (unless negative balances are allowed); eligibility.
- **Cancellation:** employees can cancel pending requests, and approved requests that have not started. HR can cancel any approved request (with note).
- **Attendance integration:** approved leave marks days as **On leave** in the register, the employee's month view and the "My attendance" page, removes them from absences and from "scheduled" days in reports, and reports count paid and unpaid leave days separately.
- **Security:** every table is tenant-scoped (ORM filter + write guard). Visibility follows Stage 5 scope: employees see their own, managers their branch, HR everyone. Attachments are validated by content sniffing and served only to people who can see the request.

## 3. Features implemented

| Requirement | Delivered |
|---|---|
| Leave types | 7 Ghana defaults + custom types; create, edit, archive |
| Entitlements & accrual | Up front / monthly / per request; pro-rating; service eligibility |
| Balances | Live per-employee balances, organization balance table with CSV export, adjustments and opening balances |
| Carry-over | Year-end carry-over capped per type; safe to run twice |
| Apply for leave | Self-service form with live balances, attachment upload, relief officer, mobile tab bar shortcut |
| Approvals | Manager → HR workflow, approvals inbox, decision notes, notifications |
| Cancellation | Rules above |
| HR recording | Record leave on behalf of an employee, optionally as already approved (paper forms, back-dated sick leave) |
| Leave calendar | Month grid by department, approved and pending, weekend/holiday-aware |
| Overview | Who is on leave today (with relief officer), upcoming leave, pending requests |
| Dashboard | Leave card (pending approvals, on leave today) |
| Attendance | "On leave" state, excluded from absence, leave columns in reports |

Screenshots: `docs/screenshots/80-leave-policies.png` to `89-mobile-leave.png`.

## 4. Database changes

Migration `cf303b01af80`, which adds four tables:
- `leave_types`: unique code per organization.
- `leave_adjustments`
- `leave_requests`: end ≥ start; days ≥ 0.
- `leave_approvals`: unique per request and step.

Verified up/down and `flask db check` on SQLite and PostgreSQL. No permission changes were needed: the `leave.apply`, `leave.approve` and `leave.manage` permissions already existed in the matrix from Stage 3.

## 5. Test results

| Suite | Tests | SQLite | PostgreSQL 16 |
|---|---|---|---|
| Stages 1–6 | 154 | ✅ | ✅ |
| Stage 7 (`tests/test_leave.py`) | 17 | ✅ | ✅ |
| **Total** | **171** | **171 passed** | **171 passed** — 91% coverage |

The Stage 7 tests cover:
- **Policies:** Ghana defaults (idempotent).
- **Calculation:** entitlement rules (pro-rating, eligibility, monthly accrual), day counting across weekends, holidays and year boundaries, calendar-day maternity.
- **Workflow:**
  - Manager approval and two-step HR approval.
  - Rejection needs a note and restores the balance.
  - Routing to HR when there is no manager, with the department head as fallback.
  - Request validation, sick leave with a certificate, cancellation.
- **Integration:** attendance shows "on leave", adjustments, carry-over.
- **Access:** page permissions, tenant isolation (including cross-tenant record attempts), dashboard card.

**Browser check (production mode, run as different users):**
- Loaded policies; an employee applied; the manager approved; a two-step study leave request went through.
- Checked the calendar, balances and CSV, and the 390 px mobile view.
- **No console errors or CSP violations.**

**Bugs found and fixed during testing:**
- Leave attachments were silently dropped, because the form read only `request.form`. It now reads files too, and this is covered by a test.
- Calendar cells were highlighted on weekends inside working-day leave.
- Cards in the main/aside grid stretched to equal height.

## 6. Acceptance checklist

| Criterion | Evidence |
|---|---|
| Balances are always correct | Derived balances; tests for approval, rejection, cancellation, adjustment, carry-over |
| Approval follows the organization's hierarchy | Supervisor → department-head fallback → HR tests |
| Ghana-compliant defaults | Act 651 minimums for annual and maternity leave; legal notes on each type |
| Leave reflected in attendance | `test_approved_leave_shows_in_attendance` |
| Tenant-isolated | `test_leave_tenant_isolation` |

## 7. Known limitations

| Limitation | Planned |
|---|---|
| Notifications are in-app only; no email or SMS yet | Stage 17 (notifications) |
| The leave year is the calendar year (no April–March leave years) | Add a setting on request |
| Whole days only; no half days or hourly leave | On request |
| Unpaid leave is counted but does not yet reduce pay | Stage 8 (payroll) |
| Carry-over is run by HR; it does not run automatically at year end | Stage 16 (background jobs) |
| Ghana's pending Labour Bill would add statutory paternity and compassionate leave and extend maternity leave. It had not been enacted at the time of writing, so defaults follow Act 651 | Update the defaults when it is passed |
| No delegation of approvals while a manager is away | Stage 12 (workflows) |
| Auditors do not see leave records (their role covers audit logs and reports only) | Leave reports for auditors in Stage 15 (reporting) |

## 8. Decisions taken

1. **Balances are derived, not stored,** so they cannot go out of sync.
2. **Pending requests reserve balance,** to stop employees from double-booking days.
3. **Self-service backdating is limited to 7 days;** HR records older leave.
4. **Working days follow each employee's own schedule** (a Mon–Sat worker spends 6 days for a full week).
5. **Maternity leave defaults to 14 weeks** (above the 12-week statutory minimum) because many employers already give this and the Labour Bill proposes it. HR can set 84 days if they prefer the legal minimum.

## 9. Next stage: Stage 8, Ghana payroll

Effective-dated PAYE bands and SSNIT rates (Tier 1/2/3), allowances and deductions, unpaid-leave and overtime inputs, payroll runs with approval, payslips, bank and statutory schedules (GRA, SSNIT). Current GRA and SSNIT rates will be verified against official sources first.
