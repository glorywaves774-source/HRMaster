# Stage 12 Completion Report: Training and Development

**Release:** `v0.12.0` · **Date:** 29 Nov 2026 · **Status:** complete, acceptance criteria met

## 1. Objectives

Specification module M11 (training and development):
- a catalogue of courses and providers;
- scheduled sessions with places, venues and costs;
- nominations: self-requests approved by the line manager, plus manager and HR nominations;
- attendance and results;
- certificates with expiry tracking;
- a skills inventory;
- training costs;
- training history on the employee record;
- a link from Stage 11 development plans.

Available on the Business plan and above, as set out in the plan table. Other plans get a 402 upgrade page.

## 2. Technical explanation

| Layer | Files |
|---|---|
| Models | `app/models/training.py`: `TrainingProvider`, `TrainingProgramme`, `TrainingSession`, `Nomination` (`training_nominations`), `Certificate`, `EmployeeSkill` — all tenant-scoped, with check constraints on every status and enum |
| Service | `app/services/training.py`: all business rules (nominate, decide, withdraw, waiting list, completion, certificates, skills, cost report) |
| Blueprint | `app/blueprints/training.py` at `/app/training`, plan gate in `before_request` |
| Templates | `app/templates/training/*` (13 pages and a macro file) |
| Permissions | `training.self` (new, self-service roles), `training.manage` (HR Manager and above); line managers decide for their own reports |

### How a place is confirmed

1. **Self-request** (open sessions only): status `pending`, sent to the employee's line manager. This uses the same rule as leave and appraisals: the supervisor, else the nearest department head. If there is none, the request goes to HR.
2. **Manager or HR nomination:** confirmed straight away.
3. **Approval or nomination when the session is full:** the person goes on the **waiting list**. When a confirmed person withdraws, the earliest waiting nominee is promoted automatically and notified.
4. The per-person cost is **snapshotted** when a place is confirmed, so later price changes don't rewrite history.
5. Nobody can approve their own request. A declined request must have a reason, which the employee sees.

### Completing a session

HR records attendance (attended or absent), a result (passed, not passed, or attended with no assessment) and an optional score for every confirmed participant. Completion is refused until all of these are recorded and the session has started. On completion:

- **Certificates** are issued for passed participants when the programme awards one. Expiry is computed from the programme's validity (month-end safe: 31 Jan + 1 month = 28/29 Feb).
- **Skills** listed on the programme are recorded or upgraded to *Intermediate*. Skills are never downgraded.
- A **linked development-plan action** (Stage 11) is marked *done*.
- Anyone still pending or waitlisted is released with an explanation.
- Participants are notified and asked to rate the course (1–5 plus a comment). Only participants who completed it can rate it.

### Certificates

- HR can record certificates; these are verified automatically.
- Employees can upload certificates they already hold (for example a DVLA or ICAG certificate). These stay **unverified** until HR verifies them, and HR is notified.
- Files are checked by content (`sniff_document`) and stored through the existing encrypted file store.
- A file can be downloaded only by its owner and by HR; anyone else gets 404.
- "Expiring" means expired, or due within 60 days. This shows on the overview and on the filtered certificates list.

### Cost report

For completed sessions ending in the chosen year:
- the cost is each attendee's snapshotted per-person cost plus the session's own cost (venue, facilitator fee);
- absentees cost nothing;
- by department, each attendee also carries an equal share of the session cost.

The report is also available as a CSV export, which is audited.

## 3. Features implemented

- **HR overview:** pending requests, expiring certificates, year-to-date completions and spend, upcoming sessions, certificates needing attention.
- **Programmes and providers:**
  - programme details: code, category, delivery, hours, cost, certificate and validity, skills, and mandatory flag;
  - programmes can be archived and restored;
  - only http(s) websites are accepted for providers.
- **Sessions:**
  - dates, venue, trainer, places, session cost, and whether the session is open for requests or by nomination only;
  - edit, cancel with a reason (everyone booked is notified), and a roster.
- **Nominating:**
  - multi-select with a filter box;
  - managers see and nominate their own team only;
  - from an appraisal's development plan, the **Nominate** button goes to the calendar and preselects the employee.
- **Training calendar:** sessions grouped by month, places left, "Request a place", and the user's own status.
- **Training approvals** for line managers and HR, with a count in the sidebar.
- **My training (self-service):** bookings with withdraw, history with results, rating form, certificates with upload, and skills.
- **Certificates:** All, Expiring and To-verify filters; verify; view file; record for an employee.
- **Skills inventory:** search by skill and minimum level, popular-skill chips, and recording a skill with a level and evidence.
- **Cost report:** by programme and by department, with a CSV export.
- **Employee record:** a "Training and qualifications" card on the History tab (sessions, certificates with expiry, skills).
- **Integration:**
  - audit labels for all 14 training actions;
  - the dashboard roadmap now shows Stage 13 (employee relations) and Stage 16 (reports and analytics).
- **Housekeeping:** two icons used since earlier stages (`building-2`, `check-circle-2`) were missing from the sprite and rendered blank; they're now included.

Screenshots `170`–`187` are in `docs/screenshots/`.

## 4. Database changes

Migration `ae83ffbe8880` adds six tables:

| Table | Unique constraint |
|---|---|
| `training_providers` | name, per organization |
| `training_programmes` | code, per organization |
| `training_sessions` | — |
| `training_nominations` | one per session and employee |
| `certificates` | — |
| `employee_skills` | one per employee and skill |

Verified on SQLite and PostgreSQL: upgrade, downgrade, and `flask db check` ("No new upgrade operations detected").

## 5. Test results

| Suite | Tests | SQLite | PostgreSQL 16 |
|---|---|---|---|
| Stages 1–11 | 228 | ✅ | ✅ |
| Stage 12 (`tests/test_training.py`) | 20 | ✅ | ✅ |
| **Total** | **248** | **248 passed** | **248 passed**, 91% coverage |

The Stage 12 tests cover:

- **Access:** the Starter and Professional plan gates; RBAC (an employee is refused all management pages); tenant isolation (pages, withdraw and cancel; cross-tenant nomination is ignored; the same programme code is allowed in another tenant).
- **Programmes and providers:** creation and validation, a duplicate code, a `javascript:` website rejected, archive.
- **Sessions:** date validation.
- **Requests and approvals:** self-request → manager approval with a nav count, notification and audit; a duplicate request; self-approval refused; declining without a reason refused; by-nomination sessions.
- **Waiting list:** placement when full and promotion on withdrawal; managers limited to their own team.
- **Completion:**
  - certificates with expiry, skills, results and scores;
  - absentees and released requests;
  - results and attendance required, future sessions refused, failed participants get no certificate;
  - cancellation;
  - the development-plan link.
- **Certificates and skills:** self-upload, rejection of bad file content, verification, file access, HR records, skill search.
- **Cost report:** figures checked by hand (2 × GH₵250 + GH₵600 = GH₵1,100; the absentee costs nothing), and the CSV.
- **Dates:** month-end date maths.

**Browser walkthrough** (`walk12.py`, production gunicorn on PostgreSQL, Chrome; HR on desktop, manager on desktop, employee on a 390 px phone) ran the whole flow:

1. upgrade page;
2. providers, programmes and sessions;
3. the employee requests a place from her phone, and the manager approves;
4. HR nominates onto a full session (waitlisted);
5. HR nominates four people to fire safety, records one absence and a score, and completes it: 3 certificates issued;
6. the employee rates the course and uploads a certificate;
7. HR verifies it and records a skill;
8. HR checks the cost report (GH₵1,350 = 3 × 150 + 900; Operations 900, Finance 450 including the session share), the overview, and the employee history.

There were **0 console errors**. The only 4xx/5xx response was the intended 402 upgrade page.

Issues found and fixed during this stage:
- **Edit forms:** a programme form with a duplicate code crashed (500) because the unsaved object was passed back to the template. All three edit forms now keep the original object.
- **Nomination form:** one ineligible employee made the whole form invalid. Selections are now filtered against the allowed list.
- **Completed sessions:** they showed "Confirmed 0/20". They now show "Attended 3 / 4".
- **Layout:**
  - on the approvals page, the Decline button wrapped onto its own line, and a missing position left a stray "· ·";
  - the department bars on the cost report ran to the card edge;
  - the skills search controls stacked;
  - linked stat cards showed their numbers in link blue.

## 6. Acceptance checklist

| Criterion | Evidence |
|---|---|
| Manager approval for self-requests; no self-approval | `test_self_request_and_manager_approval` |
| Places respected; fair waiting list | `test_capacity_waitlist_and_withdraw_promotes` |
| Attendance and results recorded before closing | `test_complete_session_issues_certificates_and_skills`, `test_cannot_complete_future_session` |
| Certificate expiry tracked | Completion test, `test_self_uploaded_certificate_needs_verification` |
| Costs reported correctly | `test_cost_report_and_csv` (hand-checked), walkthrough |
| Linked to development plans | `test_development_plan_nomination_marks_action_done` |
| Tenant-isolated | `test_tenant_isolation` |

## 7. Known limitations

| Limitation | Planned |
|---|---|
| Certificate expiry reminders show in the app (overview, filters, employee record) but no scheduled notification or e-mail is sent | Stage 17 (notifications: e-mail and scheduled reminders) |
| Mandatory programmes are flagged, but there's no compliance matrix (who must take what by role, and who is overdue) | Stage 16 (reporting and analytics) |
| No training budget per department, or alert when one is exceeded | Stage 16 |
| No calendar (.ics) invites; sessions don't block attendance or leave | Stage 17 |
| No integration with external e-learning platforms (SCORM/LMS) | On request |
| Training costs aren't posted to payroll or accounts; the CSV is for finance | Stage 20 (integrations and API) |
| Skill levels are a fixed 4-step scale | On request |

## 8. Decisions taken

1. **The same line-manager rule as leave and appraisals:** one reporting line across modules.
2. **Manager and HR nominations are confirmed straight away**; only self-requests need approval. The nominator is the approver.
3. **Per-person cost is snapshotted at confirmation:** historical reports don't change when prices change.
4. **Session costs are shared equally among attendees** in the department view, so departments aren't charged for absentees.
5. **Training gives Intermediate (level 2); higher levels come from assessment:** attending a course isn't proof of expertise.
6. **Self-uploaded certificates stay "unverified"** until HR checks the original, but they still count for expiry tracking.
7. **A failed result issues no certificate or skills**, but the attendance and its cost still count.

## 9. Next stage: Stage 13, Employee relations

Grievances, disciplinary cases (query → response → hearing → outcome), warnings with expiry, case confidentiality, and an employee-relations history on the employee record.
