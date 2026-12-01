# Stage 13 Completion Report: Employee Relations

**Release:** `v0.13.0` · **Date:** 29 Nov 2026 · **Status:** complete, acceptance criteria met

## 1. Objectives

Specification module M12 (employee relations):
- incidents;
- disciplinary cases;
- hearings;
- evidence;
- sanctions;
- appeals;
- grievances;
- a **confidential access list**.

Available on the Business plan and above. Other plans get a 402 upgrade page.

### Legal basis (Ghana)

- The **Labour Act, 2003 (Act 651)** still governs employment in Ghana:
  - fair and unfair termination are covered in Part VIII (sections 62–66);
  - unfair-termination complaints go to the National Labour Commission.
- A new Labour Bill was still being finalised in mid-2026 and has not been enacted. If it changes procedure, the defaults below are settings, not hard-coded rules.
- Act 651 does not set out a step-by-step disciplinary procedure; that usually comes from the employer's handbook or a collective agreement. HRMaster+ therefore enforces the **fair-procedure principles** behind a defensible decision rather than statutory timings:
  - the employee is told the allegation in writing;
  - they are given time to respond;
  - they are heard, with the right to be accompanied;
  - they receive a reasoned decision;
  - an independent person hears any appeal.
- This is not legal advice. Organizations should align the default response time (5 days), appeal window (10 days) and warning validity (6 or 12 months) with their own handbook or collective agreement.

## 2. Technical explanation

| Layer | Files |
|---|---|
| Models | `app/models/relations.py`: `ERCase` (`er_cases`), `CaseEvent` (`er_case_events`, append-only timeline), `CaseAccess` (`er_case_access`). Check constraints on every enum, including that a respondent can't be the subject. |
| Service | `app/services/relations.py`: the access rules, the procedure, letters, the registers and reports. |
| Blueprint | `app/blueprints/relations.py`: HR side at `/app/relations`, self-service at `/app/me/cases`. Letters and files are shared routes with their own checks. |
| Templates | `app/templates/relations/*` (13 pages and a macro file). |
| Permissions | `relations.manage` (HR Manager, Organization Administrator) and `relations.self` (new; all self-service roles). Per-case roles: handler, investigator, hearing panel, viewer. |

### Confidentiality (the access list)

**Who can see a case from the HR side:**
- **Never** the subject employee, or the person a grievance is about. This holds even if they are HR Managers or administrators, and is checked on every request and in every list, report and export.
- The **case handler**, and anyone on the case's **access list**.
- Other `relations.manage` holders, unless the case is **restricted**. A case involving a member of the HR team is restricted automatically and can't be un-restricted.

**What the subject employee sees:** only entries marked *shared*, through self-service:
- letters, their own responses and appeals, the suspension, the decision, and the withdrawal.
- A disciplinary case stays **invisible to the employee** until something is shared with them. A complaint investigated and dropped before any query is never shown to them.

**Investigation notes and evidence** are never shared.

**Encryption and logging:**
- Allegations, notes, responses, reasons, appeal grounds and frozen letters are **encrypted at rest** (Fernet).
- The audit log records actions and case references but **never allegation text**.
- **Every time someone opens a case** it is logged (at most once an hour per person and case).

**What a failed check reveals:** nothing. Someone without access gets a 404, so the case's existence isn't confirmed.

### Fairness rules enforced in the service

| Rule | Where |
|---|---|
| No warning or unpaid suspension until a query has been issued or a hearing recorded | `decide` |
| No demotion or dismissal until a hearing has been recorded | `decide` |
| No hearing while the employee is still within the time to answer a query (unless they have already responded) | `schedule_hearing` |
| An investigator can't decide the case | `decide` |
| An appeal is decided by someone other than the original decision-maker or the investigators | `decide_appeal` |
| Reasons are required for every decision and appeal decision | `decide`, `decide_appeal` |
| The employee can appeal only within the window; HR can record a paper appeal | `appeal` |
| A case can't be closed while the appeal window is open | `close` |
| Letters are frozen when issued (query, hearing invitation, outcome, appeal outcome) | `_letter` |
| A suspension pending investigation is not a sanction; it ends automatically with a decision or withdrawal | `suspend`, `_end_suspension` |

### Procedure

**Disciplinary:**
1. Opened by HR, or reported by a line manager.
2. Investigation, with notes and evidence.
3. Optional suspension on full pay.
4. **Query** (written allegations, with a response date). The employee answers online or on paper.
5. **Hearing invitation.** It states the right to bring a colleague or union representative and witnesses. Panel members get access to the case.
6. Hearing record.
7. **Decision**, chosen from:

   | Outcomes |
   |---|
   | No case to answer |
   | Counselling |
   | Verbal warning (6 months) |
   | Written warning (12 months) |
   | Final written warning (12 months) |
   | Unpaid suspension |
   | Demotion |
   | Dismissal |
   | Summary dismissal |

8. Appeal.
9. Appeal decision: upheld, varied (with a new outcome) or overturned.
10. Closed.

Withdrawal ("no further action") is possible at any point before a decision. "No case to answer" and "counselling" close the case at once, since there is nothing to appeal.

**Grievances:**
1. Raised in self-service (or recorded by HR), optionally naming the person it is about.
2. HR is notified and assigns a handler.
3. Investigation, then a meeting.
4. Outcome: upheld, partly upheld, not upheld, or resolved informally.
5. Appeal for partly upheld or not upheld outcomes.
6. Closed.

The employee can withdraw their own grievance; they can't withdraw a disciplinary case.

### Warnings register

A warning is *live* while the final outcome (after any appeal) is a warning and its expiry date hasn't passed. Live warnings appear:
- on the overview;
- in the warnings register;
- on the employee record, for people with access.

An overturned or varied appeal updates the expiry date, or removes the warning.

## 3. Features implemented

- **Relations overview:**
  - open cases, hearings, appeals to decide and live warnings;
  - "Needs attention": unassigned cases, overdue query responses, cases ready to close;
  - upcoming hearings and current suspensions.
- **Cases list:** search by reference, name or title (after decryption); filter by type and status.
- **Opening a case:**
  - disciplinary (category, severity, date, allegation) or grievance (raised by, about, outcome sought);
  - an option to restrict the case.
- **Case page:**
  - a progress stepper;
  - status alerts (suspension, query due or overdue, hearing time, appeal window);
  - the allegation, the decision box and the case file timeline (shared entries marked);
  - adding notes and evidence;
  - a "Next steps" panel offering only the actions valid at the current stage;
  - people with access: change handler, add investigator, panel member or viewer, restrict or un-restrict.
- **Letters:** printable, organization letterhead, "Private and confidential", reference `ER/YYYY/NNNN/n`.
- **Self-service ("Grievances & cases"):**
  - raise a grievance;
  - line managers can report a conduct issue about their own team;
  - the reporter gets no access to the case afterwards.
  - On a case, the employee can:
    - read the timeline and letters;
    - respond to a query with attachments;
    - acknowledge the decision (this doesn't waive the right to appeal);
    - appeal;
    - withdraw a grievance.
- **Warnings register** and **relations report:** by category, outcome and department; average days to decision; appeal success rate; CSV export (no allegation text; audited).
- **Employee record:** a confidential "Employee relations" card on the History tab, showing only cases you can access, with live warnings. For outcomes that change employment (dismissal, demotion, suspension), the case page links HR to record the change on the employee record; nothing changes automatically.
- **Integration:**
  - navigation: a "Relations" section, and "Grievances & cases" under Me;
  - 21 audit labels;
  - the dashboard roadmap now shows Stage 14 (documents);
  - 10 new icons.

Screenshots `190`–`211` are in `docs/screenshots/`.

## 4. Database changes

Migration `68e9a04f1c57` adds three tables:

| Table | Notes |
|---|---|
| `er_cases` | Unique reference per organization. Encrypted text columns. |
| `er_case_events` | Encrypted body and frozen letter. |
| `er_case_access` | One row per case and user. |

Verified on SQLite and PostgreSQL: upgrade, downgrade, re-upgrade, and `flask db check` ("No new upgrade operations detected").

## 5. Test results

| Suite | Tests | SQLite | PostgreSQL 16 |
|---|---|---|---|
| Stages 1–12 | 248 | ✅ | ✅ |
| Stage 13 (`tests/test_relations.py`) | 15 | ✅ | ✅ |
| **Total** | **263** | **263 passed** | **263 passed** — 90% coverage |

The Stage 13 tests cover:

- **Full disciplinary procedure, end to end:**
  - encryption at rest;
  - the case stays invisible to the employee until the query;
  - view auditing;
  - a sanction is refused before the employee is heard;
  - internal evidence is hidden from the employee;
  - query rules (due date, notification, letter content);
  - no hearing while the response is pending;
  - online response with a file;
  - hearing with a panel (panel access granted);
  - no record before the hearing has happened, no dismissal without a hearing;
  - decision with a 12-month expiry and appeal window;
  - no allegation text in the audit log;
  - warnings register and employee record card;
  - acknowledgement and appeal;
  - the original decider is refused on the appeal; another HR manager varies the decision to a verbal warning (expiry recalculated to 6 months);
  - letters stay frozen after the organization is renamed.
- **Closing:** "no case to answer" closes immediately; HR records a paper response; closing is refused inside the appeal window; reference numbering.
- **Confidentiality:**
  - an HR manager never sees a case about herself, and can't open one or be added to one;
  - such a case is restricted automatically;
  - restricted cases and the access list: an investigator can add notes but can't run the process or decide; removing access hides the case;
  - tenant isolation, with per-organization numbering.
- **Grievances:**
  - raised in self-service; HR is notified, the respondent is not, and the respondent can never see or be added to the case;
  - handler assignment and an appealable outcome;
  - an upheld grievance closes with no appeal;
  - the employee withdraws a grievance but can't withdraw a disciplinary case.
- **Managers:** a line manager reports a conduct issue for their own team only, and gets no access afterwards.
- **Suspensions:** suspension and lifting; a withdrawn case the employee never knew about stays invisible; the decision ends the interim suspension; unpaid suspension needs an end date.
- **Report and CSV:** no summaries exported, audited, and limited to cases the exporter can see; the record card is hidden from HR without access.
- **Guard test:** no duplicate class names in `forms.py` (see issues found).

**Browser walkthrough** (`walk13.py`, production gunicorn on PostgreSQL, Chrome; HR administrator, second HR manager and supervisor on desktop, employee on a 390 px phone) ran the whole flow:

1. upgrade page;
2. the supervisor reports a conduct issue;
3. HR opens a case, investigates, adds evidence, suspends on pay and issues a query;
4. the employee reads the query letter and responds on her phone;
5. HR schedules the hearing, records it and issues a written warning;
6. the employee acknowledges it and appeals;
7. the second HR manager varies it to a verbal warning;
8. the employee raises a grievance about her supervisor;
9. the supervisor's view shows nothing.

There were **0 console errors**. The only 4xx/5xx response was the intended 402 upgrade page.

Issues found and fixed during this stage:
- **Form name clash (would have broken production).** The new `SuspendForm` had the same name as the platform's tenant-suspension form in `forms.py`, which silently replaced it, so the platform couldn't suspend a tenant. Only the existing platform test caught it. The new form is now `CaseSuspendForm`, and a guard test fails on any duplicate class name.
- **Panel members couldn't run the case.** An HR manager added as a panel member lost the right to manage the case, because the panel role overrode the permission. Management now follows the HR permission; investigators are still barred from deciding.
- **Lifting a suspension.** Lifting it "today" still counted today as a suspended day. Interim suspensions now end the day before.
- **Letter greeting.** Without a title on record, the letter read "Dear Owusu,"; it now uses the full name.
- **Appeal reasons.** They weren't shown in the case's decision box.
- **Access form.** The role select defaulted to a blank "Select…"; it now defaults to investigator.

## 6. Acceptance checklist

| Criterion | Evidence |
|---|---|
| Confidential access list; involved people excluded | `test_hr_never_sees_own_case_and_auto_restriction`, `test_restricted_case_and_access_list`, grievance test |
| Employee heard before any sanction | `test_full_disciplinary_procedure` |
| Hearings with notice and the right to be accompanied | Hearing letter assertions |
| Evidence kept internal | Evidence and file access assertions |
| Sanctions with expiry; register | Warnings register, `warning_live`, appeal recalculation |
| Independent appeal | Original decider refused; second HR manager decides |
| Grievances raised by employees | `test_grievance_from_self_service` |
| Tenant-isolated | `test_tenant_isolation` |

## 7. Known limitations

| Limitation | Planned |
|---|---|
| No automatic reminders for query due dates, hearings or the end of the appeal window, and no warning expiry notices (shown in the app only) | Stage 17 (notifications: e-mail, SMS, scheduled reminders) |
| Dismissal, demotion and unpaid suspension don't change the employee record or payroll automatically. HR records the change from the link on the case. | Deliberate — HR confirms the change on the employee record |
| No anonymous grievances or whistle-blowing channel (the employee's identity is needed to investigate and reply) | On request |
| The defaults (response days, appeal days, warning months) are fixed in code; they can be changed per decision but not per organization | On request (per-organization policy settings) |
| Letters print to PDF from the browser; no e-signature or registered delivery | Stage 14 (documents and e-signature) |
| No retention or automatic purge of closed case files | Stage 22 (security and data protection: retention and erasure) |
| Search over titles decrypts the visible case list in memory; fine for hundreds of cases, not tens of thousands | Revisit with a search index if needed |

### Corrections to earlier reports

Several earlier reports pointed some limitations to the wrong later stages. The canonical plan in the product specification (section 9) is:

| Stage | Module |
|---|---|
| 14 | Documents |
| 15 | AI assistant |
| 16 | Analytics and reports |
| 17 | Notifications (e-mail, SMS, scheduled reminders) |
| 18 | Billing |
| 19 | PWA |
| 20 | API |
| 21 | Platform administration |
| 22 | Security |

The corrections:
- **"Stage 12 (workflows)"** in the Stage 7, 8, 9 and 11 reports was wrong: Stage 12 was training and did not include a workflow engine. The items affected are still open and are now listed together here:
  - delegating approvals while a manager is away;
  - routing HR requests to a department head first;
  - a separate overtime approval step;
  - turning appraisal recommendations into salary changes.
  They are candidates for a workflow step within Stage 16 or 17 and will be scheduled explicitly there.
- **"Stage 16 (scheduled jobs / background jobs)"** in the Stage 6, 7, 10 and 11 reports: automatic jobs (year-end carry-over, candidate retention clean-up, reminders) belong with notifications in **Stage 17**; heavy report computation belongs to **Stage 16**.
- **"Stage 15 (reporting)"** in the Stage 7 and 12 reports means **Stage 16**. The Stage 12 report and the dashboard roadmap have been corrected.
- **"Stage 17 (documents)"** in the Stage 9 and 10 reports means **Stage 14 (documents)**.

## 8. Decisions taken

1. **The subject and the respondent are excluded even if they're administrators.** Confidentiality takes precedence over role; a case involving HR staff is auto-restricted so their colleagues need explicit access.
2. **404 rather than 403 for confidential cases**, so access checks don't reveal that a case exists.
3. **Disciplinary cases are invisible to the employee until something is shared.** Investigating a complaint shouldn't alarm someone who turns out to have no case to answer.
4. **Fair-procedure checks are enforced in the service**, not only shown in the interface. The system won't issue a warning without a query or hearing, or a dismissal without a hearing.
5. **Frozen letters with sub-references** (`ER/2026/0002/3`): what the employee received can always be reproduced exactly.
6. **The original decision is kept alongside the final one after an appeal:** both are visible, and only the final outcome counts for the warnings register.
7. **Line managers can report but not follow cases:** it protects the employee from a manager who may be part of the problem.

## 9. Next stage: Stage 14, Documents and contracts

Document categories and versions, expiry and renewal reminders, generated letters from templates, and an adapter for an e-signature provider.
