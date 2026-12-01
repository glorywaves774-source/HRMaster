# Stage 8 Completion Report: Ghana Payroll

**Release:** `v0.8.0` · **Date:** 22 Nov 2026 · **Status:** complete, acceptance criteria met

## 1. Objectives

Monthly payroll with Ghana PAYE and SSNIT (Tier 1, 2 and 3) calculated by an effective-dated, versioned rules engine. The rest of the stage:
- salary structures, allowances and deductions
- overtime, bonus and unpaid-leave inputs
- runs with review, approval, locking and reversal
- payslips for employees
- bank, mobile money, GRA, SSNIT and accounting reports

## 2. Statutory rules (verified 22 Nov 2026)

| Rule | Value used | Source |
|---|---|---|
| PAYE bands, periods ending **1 Jan – 31 Aug 2026** (rule set `GH-2026.1`) | Monthly: first 490 free · 110 @ 5% · 130 @ 10% · 3,166.67 @ 17.5% · 16,000 @ 25% · 30,520 @ 30% · above 50,416.67 @ 35% | Income Tax (Amendment) (No. 2) Act, 2023 (Act 1111) |
| PAYE bands, periods ending **from 1 Sep 2026** (`GH-2026.2`) | Monthly: first 588 free · 80 @ 5% · 100 @ 10% · 2,900 @ 17.5% · 16,000 @ 25% · 30,332 @ 30% · above 50,000 @ 35% | Income Tax (Amendment) Act, 2026 (Act 1178); GRA PAYE page and GRA notice giving 1 Sep 2026 as the effective date |
| Non-resident individuals | 25% flat; bonus/overtime 20% | GRA PAYE page |
| Bonus | 5% final tax up to 15% of annual basic; the excess is taxed with salary | GRA PAYE page |
| Overtime | Junior staff (qualifying income ≤ GH₵18,000/yr): 5% up to 50% of monthly basic, 10% above; not added to chargeable income | GRA PAYE page |
| Casual workers | 5% | GRA PAYE page |
| Deductible before PAYE | SSNIT 5.5%; Tier 3 / provident fund up to 16.5% of basic | GRA PAYE page |
| SSNIT | Employer 13% + employee 5.5% = 18.5% of basic; 13.5% Tier 1, 5% Tier 2 | National Pensions Act, 2008 (Act 766) |
| SSNIT insurable earnings 2026 | Minimum 587.79, maximum 69,000 per month (Tier 1 maximum 9,315; minimum 79.35) | SSNIT/NPRA announcement, effective 1 Jan 2026 |
| Personal reliefs | Entered per employee from their GRA relief approval (marriage/responsibility, children's education, old age, aged dependants, disability, training) | GRA Personal Tax Relief page |

The engine reproduces the published examples of the change exactly:
- GH₵1,000 → 54.60 (previously 65.75)
- GH₵3,000 → 404.60 (previously 415.75)
- GH₵5,000 → 854.50 (previously 848.50)
- Maximum monthly increase: 38.27

These are covered by parameterized tests.

Periods before January 2026 and countries other than Ghana are refused with a clear message rather than calculated with guessed rates.

## 3. Technical explanation

- **Rules** (`app/payroll/rules.py`):
  - Rule sets are immutable `RuleSet` objects with a version code and an `effective_from` date. They are chosen by the period's last day.
  - New GRA or SSNIT changes are added as a new rule set; old ones are never edited.
  - Each run stores its rule-set code, and each payslip shows it.
  - The "Tax & SSNIT rates" page lists the bands, rates and sources.
- **Engine** (`app/payroll/engine.py`):
  - A pure function with no database: `PayInput` → `PayResult`.
  - Decimal arithmetic, rounded half-up to 2 places.
  - Order of calculation:
    1. Pro-rated basic.
    2. Allowances (taxable or not).
    3. SSNIT on basic, with the floor (full months only) and the ceiling.
    4. Tier 3 exemption cap. Employer contributions above the cap become a taxable benefit; employee contributions above it are not deductible.
    5. Monthly relief.
    6. Overtime and bonus rules.
    7. PAYE (graduated, non-resident or casual).
    8. Other deductions, net pay and employer cost.
- **Payroll service** (`app/services/payroll.py`):
  - **Pay components:** 14 Ghana defaults; organizations can add their own.
  - **Recurring pay items:** effective-dated per employee, as a fixed amount or a % of basic. Adding a new value ends the previous one. An item applies if it is active on the last day of the period (or the exit date for leavers).
  - **One-off inputs** per run:
    - Entered manually.
    - Imported from CSV: all-or-nothing, with every row validated first.
    - Imported from attendance overtime: hours × (basic ÷ standard hours) × multiplier. Re-importing replaces rather than duplicates.
  - **Proration:** working days on the employee's own schedule, or calendar days (a setting). It covers joiners, leavers and **approved unpaid leave**. Deducting unexplained absences is optional and off by default.
  - **Year-to-date bonus tracking:** the 15% concession is shared across all approved runs in the year.
- **Workflow:**
  1. Draft → calculate.
  2. Submit. This is blocked while inputs have changed since the last calculation, or while any payslip has negative net pay.
  3. Approve → payslips published and the run locked.
  4. Reverse, with a reason: payslips are withdrawn and the month is freed for a new run.

  Rules around the workflow:
  - The approver can return a submitted run to draft with a note.
  - **Four-eyes rule:** the person who calculated a run cannot approve it, unless they are the organization's only active payroll approver.
  - Notifications go to approvers, the preparer and every paid employee with an account.
  - Every step is in the audit log.
- **Privacy:**
  - Pay-item values, one-off amounts, payslip figures and run totals are stored **encrypted** (new `EncryptedJSON` type), as are the snapshotted account, SSNIT, TIN and Ghana Card numbers. A test proves raw database values contain no amounts.
  - Payslips mask account and ID numbers.
  - Viewing a payslip and exporting a report are audited.
- **Access:**

  | Role | Access |
  |---|---|
  | Finance Officer | Prepare, approve, reports |
  | Auditor | View runs and reports, read-only |
  | Employees | Their own approved payslips |
  | HR Officer | No payroll access |

  - Every table is tenant-scoped, and a test proves another organization gets a 404 on every payroll URL.
- **Plans:** payroll is available on Professional, Business and Enterprise, as in the product specification. Starter organizations see an upgrade page (HTTP 402) and no payroll navigation.

## 4. Features implemented

| Requirement | Delivered |
|---|---|
| Salary structures | Basic salary (Stage 4, encrypted) + effective-dated recurring allowances and deductions per employee, with a live monthly estimate |
| Allowances / deductions | 14 Ghana default components; custom components (taxable or not, fixed or % of basic) |
| Overtime | One-off input or import from attendance; GRA junior-staff rules |
| Bonuses | 5% up to 15% of annual basic, tracked year to date |
| Unpaid leave / part months | Automatic proration from leave and hire/exit dates |
| Tier 3 | Employee and employer contributions, 16.5% exemption cap |
| Statutory rule sets | Versioned, effective-dated, source-cited, shown in-app |
| Payroll runs | Create, inputs, calculate, review with warnings, submit, approve, return, lock, reverse, delete draft |
| Payslips | Printable / save-as-PDF, earnings, deductions, tax computation, employer contributions, YTD, mobile layout, dark mode |
| ESS | "My payslips" page, dashboard card, notification on approval |
| Reports (CSV) | Payroll register, payment schedule (bank + mobile money), PAYE schedule, SSNIT Tier 1, Tier 2/3, accounting journal |
| Payment methods | Bank, mobile money (MTN, Telecel, AT), cash |
| Settings | Pay day, proration basis, overtime multiplier and hours, absence deduction, payslip note |

Screenshots: `docs/screenshots/90-payroll-upgrade.png` to `103-payslip-dark.png`.

## 5. Database changes

Migration `268d9c7213b9`:
- **New tables:** `payroll_settings`, `pay_components`, `employee_pay_items`, `payroll_runs` (one live run per month, enforced by a unique `active_key` that is cleared on reversal), `payroll_inputs`, `payroll_lines` (unique per run and employee).
- **New columns on `employees`:** `tax_resident`, `ssnit_exempt`, `annual_tax_relief`, `payment_method`, `mobile_money_network`, `mobile_money_number` (encrypted).

Verified up/down and `flask db check` on SQLite and PostgreSQL.

## 6. Test results

| Suite | Tests | SQLite | PostgreSQL 16 |
|---|---|---|---|
| Stages 1–7 | 171 | ✅ | ✅ |
| Stage 8 (`tests/test_payroll.py`) | 27 | ✅ | ✅ |
| **Total** | **198** | **198 passed** | **198 passed** — 91% coverage |

The Stage 8 tests cover:
- **Engine:** GRA band examples (old and new), rule selection, a standard payslip, the SSNIT ceiling, floor and exemption, bonus, overtime, casual workers, relief, the Tier 3 cap, negative net pay.
- **Workflow:** the full cycle including four-eyes, notifications, the ESS payslip, reports, locking, reversal and re-run; return to draft and the sole-approver case.
- **Inputs and pay:** CSV import (all-or-nothing) with the recalculation flag; proration for joiners, leavers and unpaid leave on both bases; overtime import from attendance; effective-dated pay items; Tier 3 and relief; bonus concession across months; missing salary and negative net pay.
- **Access and security:** plan gate, permissions (employee, auditor, HR officer), tenant isolation, encryption at rest, every page renders.

**Browser check (production mode on PostgreSQL):**
- Set up a 6-person company: the Starter-plan upgrade page, pay components, pay setups with Tier 3 and relief, a mobile money employee, unpaid leave and a mid-month joiner.
- Ran inputs (bonus, overtime, loan), calculation and submission; a separately invited Finance Officer approved.
- Checked the employee's payslip on a 390 px phone and in dark mode.
- Hand-checked figures: PAYE of 1,918.88 on chargeable income of 9,257.50, and the 5% bonus tax.
- **No console errors** apart from the intentional 402 on the upgrade page.

**Fixed during testing:**
- The payslip table was too wide next to the side panel (the run page now uses a full-width table).
- The progress stepper showed "Calculated" as the current step after calculation.
- The payslip header and net pay were cramped on phones.
- Two expected values in my own tests were wrong (PAYE on 588 under the old bands is 4.90), and two tests set up data incorrectly. The code was correct in each case.

## 7. Acceptance checklist

| Criterion | Evidence |
|---|---|
| PAYE and SSNIT match GRA/SSNIT | Parameterized tests against published figures; SSNIT ceiling and floor tests |
| Effective-dated, versioned rules | `test_rule_set_selection`; rule set stored on run and payslip |
| Approval and lock | Four-eyes test; locked-run test; reversal test |
| Payslips for employees only after approval | Permission tests (draft → 404, approved → 200, reversed → 404) |
| Statutory and bank reports | CSV content tests (TIN / Ghana Card, SSNIT number, account, totals) |
| Tenant-isolated and private | Isolation test; encryption-at-rest test |

## 8. Known limitations

| Limitation | Planned |
|---|---|
| Reports are CSVs with the fields GRA and SSNIT ask for. They are **not** the official upload templates, which change and are filed through each authority's portal. Map the columns once before the first filing | Exact templates after pilot feedback |
| Payslips are printed or saved as PDF from the browser; no server-generated PDF or e-mailed payslips yet | Stage 17 (notifications) |
| Benefits in kind (vehicle, accommodation, loans at below-market interest) are not valued automatically. Enter their taxable value as a taxable allowance | On request |
| Personal reliefs are a single annual amount per employee taken from the GRA approval, not computed from dependants | By design |
| Overtime from attendance is priced as entered; there is no separate overtime approval step | Stage 12 (workflows) |
| Staff loans are entered as deductions; there is no loan register with schedules yet | Stage 8 extension (★ staff loans) |
| No bank file formats (e.g. GhIPSS/ACH) or direct mobile money disbursement | Integration stage |
| One regular run per month; no off-cycle runs (e.g. 13th month) | On request |
| Payroll is calculated during the request: fine for hundreds of staff, while 5,000+ will need background jobs | Stage 16 |
| Ghana only; other countries need their own rule set | Per market |

## 9. Decisions taken

1. **Rules live in code, not the database:** they are reviewed, tested and versioned in git, and a database dump cannot alter tax. Platform-managed rule editing can come later.
2. **The rule set is chosen by the period's last day,** so September 2026 payroll uses the new bands.
3. **Recurring items apply for the whole month** if active on its last day. Mid-month changes are not split.
4. **The SSNIT minimum is applied only to full months,** so part-month joiners are not over-charged.
5. **Absence deduction is off by default:** attendance data is often incomplete at first. Unpaid leave is always deducted.
6. **Four-eyes approval** is enforced whenever a second approver exists.

## 10. Next stage: Stage 9, Employee self-service

Profile change requests with HR approval, document requests (employment letters), payslip and P9-style annual tax summaries, and a mobile-first employee home.
