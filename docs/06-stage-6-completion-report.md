# Stage 6 Completion Report: Attendance & Time Management

**Release:** `v0.6.0` · **Date:** 22 Nov 2026 · **Status:** complete, acceptance criteria met

## 1. Objectives

Accurate, traceable attendance linked to the right employee and organization. Covers daily attendance, clock-in/out, breaks, lateness, early departure, overtime, absence, corrections, shifts and schedules, public holidays, weekend rules, reports, and a biometric device integration framework.

## 2. Technical explanation

- **Engine** (`app/services/attendance.py`): every record is recomputed from its raw times whenever anything changes, so stored results always match the current rules. That includes times, schedules and holidays.
  - **Schedule for a day:** the latest effective-dated assignment for that employee, else the organization's default schedule.
  - **Workday:** the schedule includes that weekday and the date is not a holiday.
  - **Late:** clock-in after start + grace. Minutes are counted from the scheduled start, so 08:25 against 08:00 is 25 minutes late.
  - **Early departure:** clock-out before end − grace.
  - **Worked:** span − breaks. Recorded breaks are used; otherwise the schedule's unpaid break is deducted on days of 5 hours or more.
  - **Overtime:** worked − scheduled minutes on workdays, or all worked time on rest days and holidays. It counts only from the schedule's threshold upward.
  - **Night shifts:** when the end time is earlier than the start time, the shift ends the next day. A clock-out after midnight attaches to the open shift.
  - **Absence is computed, not stored.** It means a scheduled workday with no clock-in that is not a holiday. Adding or removing a holiday, or changing a schedule, therefore updates absence immediately. Stage 7 will exclude approved leave.
- **Time zones:** instants are stored in UTC. The work date and all schedule rules use the organization's time zone, which a test checks with Africa/Nairobi (UTC+3).
- **Ghana public holidays** (`app/holidays/ghana.py`): the 14 statutory holidays under Act 601 as amended by Act 1142 (2025), checked against Ministry of the Interior announcements.
  - Holidays falling Tuesday–Thursday are observed on Friday (from 30 June 2025); weekend holidays move to Monday.
  - New Year's Day, Christmas, Boxing Day and the Eids are not moved.
  - Easter is computed.
  - The Eids follow the lunar calendar, so HR adds them when they are announced.
  - Generated dates are proposals HR can edit, because the President sets final observance by Executive Instrument.
- **Device framework** (`app/integrations/biometric.py`): each source has an adapter that produces normalized punches. Deduplication, employee matching (by **time-clock ID**) and calculation are shared by all of them. Raw punches are kept for audit.
  - **ZKTeco / compatible (ADMS push):** `/iclock/cdata` handshake and ATTLOG upload, built from the published protocol. The device is identified by its registered serial number, with an optional IP allow-list.
  - **REST API:** a per-device bearer token (shown once, stored hashed, can be rotated) and a JSON batch of up to 5,000 punches.
  - **CSV import:** auto-detects ZKTeco-style exports (`AC-No.,Time,State`) and `employee_number,date,clock` sheets, with `,`/`;`/tab delimiters. Re-importing the same file is safe.
  - **Precedence:** human-verified times (manual entries and approved corrections) are never overwritten by later device punches.
- **Security:**
  - The device endpoints run without browser sessions. They authenticate the device, then set *that device's* tenant context. A test proves another organization's device cannot create attendance for your staff.
  - Employees can't approve their own corrections.
  - Supervisors review only people in their scope.
  - Manual edits keep before/after values in the audit log.

## 3. Features implemented

| Requirement | Delivered |
|---|---|
| Daily attendance | Register by date and department: present, late, clocked in, absent, not yet due, rest day, holiday; quick filters; per-employee month view |
| Clock-in / clock-out | Self-service "My attendance" page with a live clock in the organization's time zone, IP recorded, mobile tab bar shortcut |
| Break management | Start/end break; recorded breaks replace the default unpaid break |
| Late arrival / early departure | Per-schedule grace periods, minutes counted, badges in register and history |
| Overtime | Threshold per schedule; rest-day and holiday work counted as overtime |
| Absence tracking | Computed from schedules and holidays; register, reports, month summary |
| Correction requests | Employee request (up to 60 days back), supervisor/HR approval or rejection with note, notifications both ways, cancel |
| Shift scheduling / work schedules | Multiple schedules, working-day picker, night shifts, default schedule, effective-dated assignment to a department (incl. sub-departments) or one person |
| Public holidays | One-click Ghana statutory holidays per year, custom days (statutory or organization), recalculation on change |
| Weekend rules | Working days per schedule (e.g. Mon–Fri, Mon–Sat, 7-day security rota) |
| Attendance reports | Period summary per employee (scheduled, present, rate, late, absent, early, worked, overtime, missing clock-outs), totals, CSV export |
| Biometric integration | Device registry, ADMS push, REST API, CSV import, unmatched-ID review and reprocessing, latest punches view |
| Manual management | HR can record, edit or delete any day (audited, marked "manual") |
| Dashboard | "Today's attendance" card for managers |

## 4. Database changes

Migration `0f8f7be5a334`:
- **New tables:** `work_schedules`, `schedule_assignments`, `holidays`, `attendance_records` (unique per organization + employee + date; check out ≥ in), `attendance_breaks`, `attendance_corrections`, `biometric_devices` (unique serial number and token hash), `attendance_punches` (unique per organization + time-clock ID + instant, for deduplication).
- **New column:** `employees.biometric_id`, unique per organization.

Verified up/down and `flask db check` on SQLite and PostgreSQL.

## 5. Test results

| Suite | Tests | SQLite | PostgreSQL 16 |
|---|---|---|---|
| Stages 1–5 | 123 | ✅ | ✅ |
| Stage 6 (`tests/test_attendance.py`) | 31 | ✅ | ✅ |
| **Total** | **154** | **154 passed** | **154 passed** — 92% coverage |

The Stage 6 tests cover:
- **Calculations:** 6 parameterized workday cases (late, grace, overtime, threshold, early, early within grace), rest-day work, night shift, time zone, recorded breaks, validation.
- **Ghana holiday rules:** checked against the official 2025/2026 observances.
- **Holidays in use:** loading (idempotent), holiday work, recalculation on delete, countries without a calendar.
- **Clocking:** the full clock cycle, unlinked users, suspended staff.
- **Corrections:** approval with notifications, scope, rejection, cancellation, 60-day limit.
- **Register and reports:** register states and scope, period report and CSV.
- **Schedules:** validation, a single default, department assignment with recalculation and closure of the previous assignment.
- **Devices:** ADMS push (handshake, upload, duplicates, unmatched IDs, reprocessing), device security (IP allow-list, disable, duplicate serial), REST API (token, errors, rotation), manual-over-device precedence, CSV imports (ZKTeco and employee number).
- **Permissions, tenant isolation and the dashboard card.**

Production-mode browser check: schedules, 2026 holidays plus Eid, 7 staff, a CSV import covering 9 days, an API device, employee clock-in, a correction request approved by a supervisor, register, reports, month view and the 390 px mobile clock. **No console errors or CSP violations.**

**Bug found and fixed during testing:** the "serial number required for ADMS devices" check never ran, because `Optional()` stops validation on empty fields. It is now a form-level check, covered by a test.

## 6. Acceptance checklist

| Criterion | Evidence |
|---|---|
| Records are accurate | Parameterized calculation tests, night shift, time zone, holiday and rest-day rules |
| Records are traceable | Source (web / manual / correction / device / import) on each record; raw punches kept; audit before/after for edits; correction history |
| Linked to the correct employee | Matching by time-clock ID unique per organization; unmatched punches held for review, never guessed |
| Linked to the correct organization | `test_attendance_tenant_isolation`, including a cross-tenant device injection attempt |
| Real device framework, not one assumed protocol | Adapter interface with ADMS, REST and CSV adapters |

## 7. Known limitations

| Limitation | Planned |
|---|---|
| ADMS push follows the published protocol but has **not yet been tested against a physical ZKTeco terminal**. Verify with one device first (the report shows received punches) | Verify during pilot |
| ADMS devices are identified by serial number only (protocol limitation); use the IP allow-list and HTTPS | Stage 22 review |
| Approved leave is not yet excluded from absences | Stage 7 |
| No geofencing or selfie on web clock-in (IP recorded only) | Stage 19 (PWA) |
| No rotating rosters (e.g. 4-on/4-off auto-generated); assignments are date ranges | On request |
| Overtime is measured, not yet approved or paid | Stage 8 payroll (overtime approval + rates) |
| Holiday list is Ghana-only; other countries add holidays manually | Add providers per market |
| Large organizations (5,000+ staff) loading long report periods compute in-request | Stage 16 (background reports) |

## 8. Decisions taken

1. **Lateness is counted from the scheduled start once the grace period is exceeded** (arriving at 08:25 against 08:00 with 10 minutes' grace = 25 minutes late). This is the common payroll convention; change it in `recalculate()` if your policy counts from the end of the grace period.
2. **A day's unpaid break is deducted automatically** on days of 5 hours or more when no break is recorded.
3. **Absence is computed, not stored,** so it always reflects the current schedules and holidays.
4. **Corrections can go back 60 days;** older fixes are done by HR directly (audited).

## 9. Next stage: Stage 7, Leave management

Leave types (annual, sick, maternity, paternity, compassionate, study, unpaid, custom), entitlements and accrual, balances, application → supervisor / department-head approval → HR, cancellation, leave calendar, department overview and reports. Approved leave will mark register days as "On leave" and exclude them from absences, and unpaid leave will feed payroll in Stage 8.
