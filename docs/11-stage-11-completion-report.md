# Stage 11 Completion Report: Performance Management

**Release:** `v0.11.0` · **Date:** 23 Nov 2026 · **Status:** complete, acceptance criteria met

## 1. Objectives

Specification module M10:
- cycles and templates;
- KPIs and objectives;
- the review chain: **self → supervisor → department head → HR review**;
- scoring;
- development plans.

Available on the Professional plan and above, as set out in the plan table.

## 2. Technical explanation

- **Templates:**
  - The weight of objectives against competencies is set per template (default 60/40).
  - Competencies are editable, each with a description. The standard template has eight: job knowledge, quality of work, productivity, communication, teamwork, initiative, attendance and punctuality, integrity.
  - Each template sets the minimum and maximum number of objectives, and whether there is a self-assessment and a department-head review.
  - A template used by a launched cycle is locked, so past results stay explainable.
- **Cycles:**
  - **Settings:** period, due dates for each step, the whole organization or one department (including sub-departments), and minimum service at the end of the period (default 3 months, so very new staff are left out).
  - **Lifecycle:** Draft (shows exactly who will be included) → Launch → Closed.
  - **Launching:**
    - one appraisal is created per employee, snapshotting their position and department;
    - the reviewers are resolved;
    - everyone is notified, and each manager gets one summary notification.
  - **Closing** makes unfinished appraisals read-only.
- **Review chain**, one appraisal per employee:

  | Stage | Who acts |
  |---|---|
  | Objectives | Employee and manager draft them (weights must total 100%); the **manager agrees** them |
  | Self-assessment | Employee rates each objective and competency 1–5, with evidence and an overall comment |
  | Manager review | Line manager rates each item next to the employee's self-ratings, and records strengths, areas to improve, an overall comment, a recommendation and a development plan |
  | Department head review | Head of the department above the manager endorses or comments (optional, per template) |
  | HR review | HR checks the calculated rating, may **calibrate** it **only with a written reason**, comments and completes |
  | Completed | Employee sees the result, acknowledges it and may record agreement or disagreement |

  - **Who reviews:**
    - The reviewer is the employee's line manager: their supervisor, otherwise the nearest department head — the same rule as leave.
    - The second reviewer is the head of the department above the reviewer.
    - If nobody fits, HR reviews.
  - **Every step can be returned with a note.** The person the appraisal goes back to is notified, and the note is shown at the top.
  - **Employees without a login** skip self-assessment automatically. A manager can also skip it with a reason (e.g. long leave).
  - **Nobody can review or complete their own appraisal.** HR cannot complete their own; another HR user must.
- **Scoring:**
  - **Objectives** = Σ(weight × rating) / 100.
  - **Competencies** = the average rating.
  - **Overall** = the two combined using the template weights.
  - **Final rating** = the overall score rounded half-up to 1–5:

    | Rating | Label |
    |---|---|
    | 1 | Unsatisfactory |
    | 2 | Needs improvement |
    | 3 | Meets expectations |
    | 4 | Exceeds expectations |
    | 5 | Outstanding |

  - Calibrations are flagged in the reports and the audit log.
- **Confidentiality:** an employee sees their manager's ratings and comments only once the appraisal is completed. HR calibration reasons are never shown to the employee.
- **Development plan:** needs, the type of action (training, coaching, mentoring, on-the-job, certification), the agreed action and a due date. Both the employee and the manager can update progress (planned, in progress, done).
- **Reporting:**
  - **Cycle dashboard:** completion percentage, items waiting with managers and with HR, number calibrated, rating distribution, average by department, and a filterable list.
  - **Results CSV:** protected against spreadsheet formula injection.
  - **Printable appraisal record** with signature lines.
  - **Performance history** on the employee record, visible to HR only.
  - **"Your turn" badges** in the menu and lists.
- **Access:**

  | Permission | Can see |
  |---|---|
  | `performance.self` | Own appraisals |
  | `performance.review` | Team appraisals where they are the reviewer or second reviewer |
  | `performance.manage` | Cycles, templates and every appraisal |

  Every table is tenant-scoped.

## 3. Features implemented

| Requirement (M10) | Delivered |
|---|---|
| Cycles | Draft preview, launch, due dates, department scope, minimum service, close |
| Templates | Weights, competencies, objective limits, optional steps, locked when in use |
| KPIs / objectives | Measure, target and weight; agreement step; 100% weighting rule |
| Self → supervisor → department head → HR | Full chain with returns, skips, HR fallback, no self-approval |
| Scoring | Weighted, transparent, calibration with a reason |
| Development plans | Actions with type, due date and progress |
| History & reports | Employee history, cycle dashboard, CSV, printable record |

Screenshots: `docs/screenshots/150-appraisal-templates.png` to `162-team-appraisals.png`.

## 4. Database changes

Migration `72658e68afcf` adds:
- `appraisal_templates` (unique name per organization)
- `appraisal_cycles` (unique name per organization)
- `appraisals` (unique per cycle and employee)
- `objectives`
- `development_actions`

Verified up/down and `flask db check` on SQLite and PostgreSQL.

## 5. Test results

| Suite | Tests | SQLite | PostgreSQL 16 |
|---|---|---|---|
| Stages 1–10 | 221 | ✅ | ✅ |
| Stage 11 (`tests/test_performance.py`) | 7 | ✅ | ✅ |
| **Total** | **228** | **228 passed** | **228 passed** — 90% coverage |

The Stage 11 tests cover:
- **Access:** the plan gate; permissions (peer, employee, reviewers); tenant isolation.
- **Templates:** validation; the lock on templates in use.
- **Full chain:**
  - eligibility, launch and the reviewers it resolves;
  - the objective weight rule, notifications and stage locks;
  - incomplete self-assessments refused, and the manager review hidden from the employee until completion;
  - the scoring maths, checked against hand-calculated figures;
  - calibration requiring a reason; acknowledgement; development progress;
  - CSV, history and print.
- **Returns and edge cases:** returns at every stage; the second-reviewer and HR fallbacks; automatic skip for employees without a login; uncalibrated completion.
- **Self-completion and closing:** HR cannot complete their own appraisal; closing freezes appraisals.
- **Pages:** every page renders for HR, manager and employee.

**Browser check (production mode on PostgreSQL):**
- HR launched a cycle.
- The employee set three objectives and completed her self-assessment on a 390 px phone.
- Her manager agreed the objectives and reviewed her, adding a development action.
- The department head endorsed the review, and HR completed it.
- The employee acknowledged the result on her phone.
- Figures were checked by hand: objectives 4.10, competencies 4.25, overall 4.16 → 4 "Exceeds expectations".
- **No console errors and no 4xx/5xx responses.**

**Found and fixed during testing:**
- **Stepper overflow:** on phones, the six-step progress bar was wider than the screen (513 px against 390 px). Phones now show only the current step's label. This also fixes the payroll and recruitment steppers.
- **Comment boxes:** the self-assessment comment boxes were unstyled on mobile.
- **Template variable clash:** recruitment and performance both defined a `recommendation_labels` template variable, so recruitment showed appraisal labels. Caught by the recruitment tests; renamed.
- **Set literals:** set expressions used in templates aren't supported by Jinja; replaced with a `has(...)` helper.

## 6. Acceptance checklist

| Criterion | Evidence |
|---|---|
| Review chain as specified | `test_full_appraisal_chain_and_scoring` |
| Fair, explainable scores | Scoring test; calibration requires a reason and is audited |
| Confidential until completed | Employee-view assertions in the chain test |
| No self-review / self-completion | `test_hr_cannot_complete_own_and_closing_freezes` |
| Tenant-isolated | `test_permissions_and_isolation` |

## 7. Known limitations

| Limitation | Planned |
|---|---|
| No automatic reminders as due dates approach (in-app notifications are sent only at each step) | Stage 16 (scheduled jobs) / Stage 17 (e-mail) |
| No 360° or peer feedback | On request |
| No continuous check-ins or mid-year review between cycles (run a separate mid-year cycle instead) | On request |
| Recommendations (increment, promotion) don't automatically create salary changes or promotions; HR applies them in the employee record | Stage 12 (workflows) |
| Development actions are not yet linked to training courses | Stage 12 (training) |
| The rating labels (1–5) are fixed; templates can't define their own scale | On request |

## 8. Decisions taken

1. **Line manager = the same rule as leave approval** (supervisor, else the nearest department head): one reporting line across modules.
2. **Calibration requires a reason and is never shown to the employee:** fairness across departments without undermining the manager.
3. **Manager comments are hidden from the employee until completion:** they can still change at the department-head and HR steps.
4. **Templates lock once used:** results remain explainable years later.

## 9. Next stage: Stage 12, Training and development

Training courses and sessions, nominations from development plans, attendance, costs, certifications with expiry tracking, and training history on the employee record.
