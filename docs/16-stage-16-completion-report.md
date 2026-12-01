# Stage 16 Completion Report: Reports & Analytics

**Release:** `v0.16.0` · **Date:** 29 Nov 2026 · **Status:** complete. Two items are deliberately left for Stage 17 (§9).

## 1. Objectives

Specification module M15: dashboards (Chart.js), standard reports, filters, Excel/PDF/CSV export and scheduled reports. Analytics is part of the **Business** plan (GH₵750) and Enterprise.

The requirements carried over from earlier stages:
- figures must respect **RBAC and tenant isolation**, like every other screen;
- **department heads** see only their own departments;
- **small groups** must not reveal one person's pay, age or rating;
- **employee relations** stays out of analytics because cases are confidential.

## 2. Technical explanation

| Layer | Files |
|---|---|
| Models | `app/models/reports.py`: `ReportSchedule`, `ReportRecipient`, `ReportRun` (frozen, encrypted snapshot per recipient) |
| Service | `app/services/reports.py`: filters and date presets, scope, the ten report functions, CSV/Excel export, schedules and `run_due` |
| Blueprint | `app/blueprints/reports.py` at `/app/reports`; CLI command `flask reports run-scheduled [--date YYYY-MM-DD]` |
| Templates | `app/templates/reports/*`: catalogue, report view, print/PDF view, schedules, schedule form, delivered copies, upgrade page |
| Charts | Chart.js 4.6.2 vendored at `app/static/vendor/chartjs/` (MIT licence included); `app/static/js/charts.js` builds every chart from a `data-chart` JSON attribute, so there are still no inline scripts (CSP `script-src 'self'`) |
| Permissions | new `reports.all` (organization-wide figures: HR Manager, HR Officer, Finance Officer, Auditor, Administrator) and `reports.schedule` (HR Manager, Finance Officer, Department Head, Administrator). Existing `reports.view` opens analytics; `reports.payroll` is needed for payroll cost and money values |
| Dependency | `openpyxl 3.1.5` (pinned) for Excel export |
| Small change elsewhere | `attendance.period_summary()` accepts an explicit employee list, so analytics reuses the exact Stage 6 attendance rules instead of re-implementing them |

### One result, four outputs

Every report function returns one JSON-safe result: KPI tiles, chart specs, tables and notes. The same result drives:
- the screen;
- the print/PDF view;
- the CSV and Excel exports;
- the frozen copy stored for a scheduled run.

So the numbers on screen, in Excel and in a scheduled copy cannot drift apart.

### Scope rules

- **`reports.all`:** the whole organization.
- **Otherwise (department heads):** the departments the user heads, including sub-departments, using the Stage 5 `headed_department_ids`.
  - A department filter outside that scope is refused with a message and ignored.
  - With no headed department, the page explains why there is nothing to show; exports return 404.
- **Department filters use each employee's *current* department.** This is stated on the report. Payroll by department instead uses the department recorded on each payslip (as paid).

### Small-group suppression (`MIN_GROUP = 3`)

These figures show "—" when fewer than three people are behind them:
- average or median pay;
- average age and tenure by department;
- percentage of women by department;
- average performance scores;
- the rating distribution;
- the gender pay comparison (either group).

Counts and totals are not suppressed.

### Charts and colour

Charts follow a validated colour method:
- **Palette:** a fixed categorical palette, checked with a colour-vision-deficiency validator in light mode (on `#ffffff`) and dark mode (on the app's dark card colour, `#111827`). Every check passes. Some light-mode colours are below 3:1 contrast, so every chart has a **"Show data table"** alternative, and the print view always prints the table.
- **Colour follows the entity, never its rank.** Female/Male, Voluntary/Involuntary and each leave type keep their colour whatever the filter.
- **Ordinal data uses one hue.** The 1–5 performance ratings use a single blue ramp.
- **One value axis per chart**, with thin rounded bars, a 2px gap between stacked segments, and hover tooltips with a full-column hit area.
- **Dark mode uses separately chosen colour steps**, and charts restyle immediately when the theme is switched.

## 3. Features implemented

| Report | Main figures |
|---|---|
| Headcount | Headcount at period end and change since the start, joiners, leavers, turnover rate; 12-month month-end trend; by department and employment type; movement table by department |
| Turnover & exits | Leavers by month, stacked by exit type (voluntary, involuntary, retirement, death); turnover rate (period and annualised); voluntary share; early attrition (left within the first year); rate by department; list of leavers |
| New hires | Hires by month, department and employment type; share still employed; on probation now; list of hires |
| Workforce profile | Gender by department; age bands; length of service; average age; people within two years of the compulsory retirement age of 60 (Act 766) |
| Leave | Days taken by month (stacked by type) and by type, sick days, days per employee, pending requests; outstanding paid leave ("leave liability") in days and, with payroll access, in GH₵ (basic salary ÷ 21.67 working days) |
| Attendance & punctuality | Attendance rate, late arrivals and average minutes late, unexplained absences, overtime; rate by department; late arrivals by weekday; most frequent late arrivals |
| Payroll cost | Employer cost, gross, net, PAYE (including overtime and bonus tax), SSNIT; by month and by department; unadjusted gender pay comparison on median basic salary. **Approved runs only** |
| Training | Sessions, participants, hours, cost (participant fees plus a share of session costs), pass rate, average evaluation; by department, category and programme |
| Recruitment | Funnel (applied → screened → interviewed → offered → hired, "reached at least"), applications and hires by source, median time to hire, offer acceptance, open vacancies, by vacancy |
| Performance | Reviews completed, average score, share rated 4–5 and 1–2, open reviews in active cycles, rating distribution, average score by department |

Other features:
- **Filters:**
  - period presets (this or last month, this or last quarter, year to date, last 12 whole months, last calendar year) or custom dates; editing a date switches the selector to "Custom dates";
  - department (including sub-departments) and employment type;
  - validation: an inverted range is swapped, the span is capped at 3 years, and attendance is capped at 92 days, with an explanation.
- **Exports:**
  - **Excel:** a Summary sheet with filters, KPIs and notes, plus one sheet per chart and table, with number formats, frozen headers and column widths.
  - **CSV:** UTF-8 with BOM, sectioned.
  - **Print / PDF:** a clean, always-light page with the organization's name, "Prepared for …", a confidentiality and Act 843 footer, and every chart printed with its data table.
  - **Safety:** both file formats neutralise spreadsheet formula injection. For example, an exit reason starting `=HYPERLINK(` is written as text.
- **Audit:**
  - every export and print is recorded (`report.exported`);
  - opening the payroll report is recorded (`report.viewed`), as for a payroll register;
  - creating, changing, deleting and running a schedule are recorded.
- **Scheduled reports:**
  - a schedule records the report, a relative period (last week, last month, last quarter, year to date, last 12 months, last year), filters, frequency (weekly on Mondays, monthly on the 1st, quarterly) and recipients;
  - the daily cron job (`flask reports run-scheduled`, added to `hrmaster-reminders` in `render.yaml`) runs every schedule that is due;
  - **each recipient's copy is computed with that recipient's own permissions and scope**: a department head's copy shows only their departments, even on a schedule created by HR;
  - recipients who can no longer open the report are skipped, and the skip is shown on the schedule;
  - delivery is an in-app notification plus a frozen, encrypted copy under "Delivered to me", with Excel, CSV and print export;
  - copies are kept for 400 days, then purged by the same command;
  - "Run now" delivers immediately without moving the schedule;
  - department heads may schedule only for themselves;
  - deleting a schedule keeps the copies already delivered.
- **Catalogue page:**
  - headline tiles (headcount, joiners, leavers, turnover);
  - report cards by group;
  - a "Restricted" section: employee relations links to its own confidential report, and payroll shows as locked for people without payroll access.
- **Navigation and roadmap:** a new "Analytics" section in the sidebar, with an unread count on "Delivered to me". The dashboard roadmap now shows Stage 17 (Notifications) and Stage 18 (Billing).

## 4. Database changes

Migration `010988b81df8` adds three tables: `report_schedules`, `report_recipients` and `report_runs`.
- `report_runs.result` is encrypted (`EncryptedJSON`).
- Check constraints cover frequency, period and status.
- Recipients are unique per schedule.
- When a schedule is deleted, its runs keep their data (`schedule_id` is set to NULL).

Verified on SQLite and on PostgreSQL 16: upgrade, `flask db check` ("No new upgrade operations detected"), downgrade, re-upgrade and check again.

## 5. Test results

- **SQLite:** `python -m pytest`: **308 passed** (293 before this stage plus 15 new).
- **PostgreSQL 16:** **308 passed** on the full suite (`TEST_DATABASE_URL=postgresql://…/hrmaster_test`).
- **Lint:** the Stage 16 files pass `ruff --select F821,F811,F632,E9,F401,F841`.

`tests/test_reports.py` builds a small organization with exactly known figures: six employees, two exits, leave, a week of attendance, an approved and a draft payroll run, four applications, three appraisals and one training session. It checks:

1. **Plan gate:** Professional gets 402 on pages and exports, and the navigation link is hidden.
2. **Roles:**
   - employees and supervisors get 403;
   - an HR officer gets workforce reports but not payroll (403 on the page and export; the card is locked);
   - an auditor gets payroll but cannot schedule.
3. **Headcount, turnover and hires:**
   - exact KPIs: 4 at the end of the period, 2 joiners, 2 leavers, 50.0% turnover;
   - the trend, the breakdown by department, and stable series colours.
4. **Department-head scope:**
   - sees only Finance;
   - a filter outside the scope is refused;
   - payroll gives 403;
   - with no headed department, the page shows an empty state and exports give 404.
5. **Workforce profile and suppression:** the Operations average age is shown; the one-person Finance figures are hidden.
6. **Leave:**
   - pro-rata counting across the year boundary (5 + 3 days; the rejected request is ignored);
   - the liability of 52.5 days includes a joiner's pro-rated entitlement;
   - the GH₵ value is computed exactly and hidden without payroll access.
7. **Attendance:** 68.0% rate, 2 late arrivals, 8 absences, 3.0 overtime hours, and the 92-day clipping message.
8. **Payroll:**
   - only the approved run is included (GH₵14,500 gross; the draft is excluded);
   - small-department averages and the gender gap are suppressed;
   - viewing is audited.
9. **Recruitment:** funnel `[4, 3, 2, 1, 1]`, 20 days to hire, 100% offer acceptance, hires by source; the department head sees none of these.
10. **Performance and training:** score 4.03, distribution `[0,0,1,1,1]`, hidden for fewer than 3 reviews; training cost GH₵700, 16 hours, 50% pass rate, evaluation 4.50.
11. **Filters:** inverted range, unreadable dates, the 3-year cap, the employment-type filter, and preset date maths (last quarter, last 12 months, last week).
12. **Exports:**
    - CSV BOM and formula-injection guard;
    - the Excel workbook opens with openpyxl, with the expected sheets, values and number formats;
    - the print view is forced to the light theme;
    - three exports are audited.
13. **CSP:** no inline scripts; Chart.js and `charts.js` are loaded; every chart has a data table.
14. **Schedules:**
    - an employee cannot be a recipient;
    - a department head cannot schedule for others;
    - the CLI runs nothing before the due date, then delivers 2 copies;
    - the admin's copy shows 4 people and the department head's shows 1;
    - the next run date advances and a notification is sent;
    - recipients open only their own copy (another tenant gets 402/404); it is marked read and exports to Excel;
    - a recipient who lost access is skipped on "Run now";
    - deleting the schedule keeps its 3 copies.
15. **Tenant isolation:**
    - org B sees zero and none of org A's names or departments;
    - payroll shows GH₵0.00;
    - org A's department is refused as a filter.

### Browser walkthrough

A Playwright walkthrough (kept outside the repository, as in earlier stages) ran with Chrome against the production build (Gunicorn, PostgreSQL, production config). A seeding script created a 60-person Ghanaian logistics company: 6 departments, 11 exits, 12 approved payroll runs and one draft, 75 days of attendance, leave of four types, 4 vacancies and 74 applications, an appraisal cycle, and 4 training sessions.

- All ten reports rendered all their charts (each chart was checked to be drawn).
- Also exercised: tooltips, the data tables, filters, dark mode, Excel and CSV downloads, the print view, creating a schedule, running `flask reports run-scheduled` in production mode, the delivered copy, the department head's view, and mobile at 390px.
- Result: no console errors, no failed requests apart from the expected 402 and 403 pages, and **no horizontal overflow** on any page.

Screenshots `docs/screenshots/260`–`287`.

Issues found in the walkthrough and fixed:
- Large GH₵ figures wrapped inside the KPI tiles. Tiles now show compact amounts (GH₵ 89,476; GH₵ 2.86m), with the exact figure on hover; tables keep full precision.
- Count axes showed half-steps (0.5, 1.5); count charts now use whole-number ticks.
- Percentage charts were always stretched to 100%, flattening small turnover rates. They now go to 100% only when a value is above 50%.
- KPI and report cards inherited the stacked-card top margin, so the first tile was misaligned.
- Money columns wrapped in the print view. Numeric cells no longer wrap, and the print view uses a smaller table font.
- Row labels in the chart data tables were styled like column headers.
- On phones the KPI tiles are now two per row.

## 6. Acceptance checklist

| Requirement | Status |
|---|---|
| Dashboards with Chart.js | ✅ vendored Chart.js 4.6.2, no CDN, CSP intact |
| Standard reports | ✅ 10 reports across workforce, time, pay and development |
| Filters | ✅ period presets or custom dates, department (with sub-departments), employment type |
| Excel / CSV / PDF export | ✅ Excel (openpyxl), CSV; PDF through the browser's print-to-PDF on a dedicated print page |
| Scheduled reports | ✅ weekly, monthly or quarterly; per-recipient scope; in-app delivery; cron job |
| RBAC and tenant isolation | ✅ `reports.view`, `reports.all`, `reports.payroll`, `reports.schedule`; tested |
| Business plan gate | ✅ 402 upgrade page |
| Confidential data | ✅ small-group suppression; employee relations excluded; payroll views audited |
| Tests | ✅ 15 new; 308 total on SQLite and PostgreSQL |
| Responsive, dark mode, accessibility | ✅ 390px without overflow; dark palette validated separately; data tables for every chart |

## 7. Decisions taken

1. **Each scheduled copy is computed as its recipient.** A schedule never shows more than the recipient could open. This allows HR to send the same schedule to department heads safely.
2. **PDF means a print page, not a server-generated PDF.** It matches the payslip and letter approach from earlier stages, adds no heavy dependency (such as a headless browser or WeasyPrint with system libraries on Render), and prints charts sharply. A server-side PDF attachment belongs with e-mail delivery in Stage 17.
3. **"Last 12 months" means the 12 whole months up to the end of last month.** A month-on-month view is not distorted by a half-finished current month.
4. **Leave liability is valued at basic salary ÷ 21.67** (260 working days ÷ 12), and only for paid leave types that track a balance. This is a common, transparent convention, and it is stated on the page. The organization's actual policy (for example, whether gross pay is used) is a setting to add if customers ask.
5. **Turnover rate = leavers ÷ the average of the headcounts at the start and end.** This is the standard HR definition. The rate is also annualised for periods shorter than a year.
6. **The gender pay comparison is labelled "unadjusted".** It compares medians of current basic salaries; it does not control for role or grade, and it is suppressed for small groups.
7. **Department heads get `reports.schedule` but only for themselves.** Scheduling for others needs organization-wide reporting access.
8. **Two new permissions instead of role-name checks.** "Organization-wide" is `reports.all`, so administrators can grant it to custom roles later without code changes.

## 8. Security notes

- All report queries run through the tenant-scoped session. The isolation test confirms org B sees nothing of org A, including through department ids.
- Scheduled copies are encrypted at rest (`EncryptedJSON`), visible only to their recipient, and deleted after 400 days.
- Exports are audited with the filters used. Text cells in CSV and Excel are protected against formula injection.
- The print page is forced to the light theme and carries a confidentiality and Data Protection Act, 2012 (Act 843) footer.

## 9. Known limitations and next steps

| Item | Where it goes |
|---|---|
| Scheduled reports are delivered in-app only; no e-mail with an Excel or PDF attachment yet | Stage 17 (notifications: e-mail and SMS) |
| The workflow items listed in the Stage 13 report (delegating approvals, routing HR requests to a department head first, a separate overtime approval step, turning appraisal recommendations into salary changes) were "candidates for Stage 16 or 17". They are not analytics, so they are **moved to Stage 17**, alongside notifications and reminders | Stage 17 |
| Historical department moves are not re-attributed: department breakdowns use the current department (payroll uses the department on each payslip) | Later, using `EmployeeMovement` history, if customers need it |
| No custom report builder or saved custom views; the ten standard reports cover the specification | Possible Enterprise feature |
| Reports are computed on demand. They have been measured only with 60 employees here; at the Business plan's 300-employee limit, each report runs a handful of queries plus in-memory aggregation, and attendance is capped at 92 days. Caching is not needed yet | Revisit with real usage data |
| No public reporting API | Stage 20 (API) |
