# Stage 5 Completion Report: Department & Organization Structure

**Release:** `v0.5.0` · **Date:** 22 Nov 2026 · **Status:** complete, acceptance criteria met

## 1. Objectives

Show the organization's reporting structure and keep employee assignments accurate: departments, positions, job grades, reporting relationships, department heads, supervisors, staff allocation, department staff lists and organization charts.

Stage 4 already delivered department and position creation, editing, closure and archiving. This stage builds the hierarchy, the charts, grades, establishment and allocation on top of it.

## 2. Technical explanation

- **`app/services/structure.py`** holds the hierarchy logic.
  - Department trees are built from one tenant-scoped query and walked cycle-safely, for descendants, ancestors and totals.
  - The reporting-line tree uses each employee's `supervisor_id` and is filtered by the viewer's scope.
- **Sub-department scope:** a department head now sees staff in the departments they lead **and every sub-department beneath them**. For example, the head of Academics sees Science and Labs. Department charts and department pages follow the same rule.
- **Organogram rendering:** server-rendered HTML with CSS connector lines. No JavaScript chart library, so it stays compatible with the strict CSP, prints cleanly and works without scripts. Two layouts:
  - **Chart:** a top-down tree that scrolls sideways when wide.
  - **List:** an indented, collapsible outline, best on phones and for large organizations.

  The people chart shows 3 levels, then a "+N more in X's team" link that focuses on that person's subtree. Very large organizations therefore stay readable.
- **Job grades** are a managed list per organization: code, name, seniority level and salary band. **Salary bands are restricted data**, visible and editable only with `employees.sensitive`. Employees paid outside their grade's band are flagged on their profile for restricted-data users.
- **Establishment:** each position has an approved number of posts. Vacancies are approved posts minus current holders; a negative number shows as "over establishment".
- **Bulk staff allocation** moves many employees at once (department and/or supervisor, or remove supervisor). Each person gets a normal `transfer` entry in their employment history, and the batch gets one audit entry. The rules:
  - It refuses circular reporting lines, former employees, closed departments and employees outside the user's scope.
  - When someone moves to a different department, a position that belongs to the old department is cleared.

## 3. Features implemented

| Requirement | Delivered |
|---|---|
| Department creation / editing / closure | Stage 4, plus a cycle-safe parent hierarchy |
| Position creation / management | Stage 4, plus grade link and approved posts |
| Job grades | New page: create, edit, archive/restore, level ordering, salary bands (restricted), position and staff counts |
| Reporting relationships | Supervisor on each employee (Stage 4), reporting-line chart, "No reporting line" list, bulk supervisor assignment |
| Organizational hierarchy | Parent/child departments, breadcrumb trail, totals including sub-units |
| Department heads | Shown on charts and department pages; scope covers sub-departments |
| Supervisors | Reporting chart limited to their own line |
| Staff allocation | Bulk reassign from the Employees list (select rows, then department / supervisor / date), with history |
| Department employee lists | New department page: head, staff (incl. sub-department total), positions with vacancies, sub-departments |
| Organization charts | Departments and reporting-line views, chart or list layout, focus on any team, filter by department, print |
| Vacancy tracking | Positions page: approved / filled / vacant / over totals, "Vacant" tab; department vacancy count |

## 4. Database changes

Migration `805c98abe550`:
- New table `job_grades`: unique `(organization_id, code)`, check `min_salary ≤ max_salary`.
- `positions.grade_id` (FK, `SET NULL`) and `positions.establishment` (check `≥ 0`).
- **Data migration:** every distinct free-text grade typed in Stage 4 becomes a JobGrade row for its organization and is linked to its positions. Codes are de-duplicated (e.g. `GRADE 3`, `GRADE 3-2`), and positions that shared a grade share the new row. The downgrade restores the text values.

Verified on SQLite and PostgreSQL: upgrade, downgrade, re-upgrade and `flask db check` with seeded Stage 4 positions.

## 5. Test results

| Suite | Tests | SQLite | PostgreSQL 16 |
|---|---|---|---|
| Stages 1–4 suites | 109 | ✅ | ✅ |
| Stage 5 (`tests/test_structure.py`): sub-department scope, department page visibility and totals, department chart nesting and branch limits, reporting chart with depth limit and focus, supervisor scope, grades CRUD and band permissions, out-of-band salary flag, establishment and vacancies, bulk allocation (history, position clearing, remove supervisor), validation (cycles, empty, former staff, open redirect), permissions, tenant isolation | 14 | ✅ | ✅ |
| **Total** | **123** | **123 passed** | **123 passed** — 93% coverage |

Browser check in production mode (Gunicorn + PostgreSQL): a realistic school was created through the UI (4 grades, 6 nested departments, 7 positions with establishment, 11 staff with supervisors and department heads). Department chart, reporting-line chart, list layout, department page, grades, positions/vacancies, bulk reassign with confirmation, out-of-band salary flag and the 390 px mobile list were checked. **No console errors or CSP violations.**

**Fix found during browser testing:** the confirmation dialog's buttons used the same `data-confirm-ok` attribute that forms use to set the button label. The app worked, but the overlap was fragile, so the dialog now uses separate `data-dialog-*` markers.

## 6. Acceptance checklist

| Criterion | Evidence |
|---|---|
| Displays the organization's reporting structure | `test_department_chart_renders_hierarchy`, `test_reporting_chart_and_depth_limit`, screenshots `50`, `51`, `59` |
| Maintains accurate employee assignments | `test_bulk_allocation_moves_staff_and_records_history`, `test_bulk_allocation_validation`, cycle checks |
| Scope respected | `test_department_head_sees_all_sub_departments`, `test_department_chart_limited_to_heads_branch`, `test_supervisor_sees_only_own_reporting_line` |
| Tenant isolation | `test_structure_isolation` |
| Restricted salary bands | `test_grades_crud_and_salary_band_permissions` |

## 7. Known limitations

| Limitation | Planned |
|---|---|
| Charts export as PDF via the browser's print dialog only; no PNG/SVG export | On request |
| No drag-and-drop restructuring on the chart (changes go through forms or bulk reassign) | Later UX iteration |
| Bulk reassign works on the current page of results (up to 25 rows; filter first to target a group) | Stage 16 bulk tools |
| Acting/interim department heads and matrix (dotted-line) reporting are not modelled | On request |
| Position history per grade (grade changes over time) is not versioned | Stage 8 (effective-dated pay structures) |
| Excel/CSV bulk import of employees still pending | Next opportunity |

## 8. Decisions taken

1. **Department heads see sub-departments.** This matches how schools, hospitals and ministries delegate. If you want heads limited to their own unit, it's a one-line change in `headed_department_ids`.
2. **Salary bands are restricted data,** visible only to roles that can already see salaries.
3. **Grade levels:** higher number = more senior, so lists show the most senior grades first.

## 9. Next stage: Stage 6, Attendance & time management

Needs: employees (Stage 4), departments and supervisors for team views and approvals (Stage 5), and the organization time zone (Stage 3). Plan: clock-in/out, breaks, shifts and work schedules, Ghana public holidays, lateness and overtime rules, correction requests with supervisor approval, attendance reports, and a biometric device framework (CSV/import adapters first, vendor APIs such as ZKTeco behind an adapter interface).
