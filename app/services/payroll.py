"""Payroll service (Stage 8): components, pay setup, runs, workflow and statutory reports.

Run lifecycle::

    draft ──calculate──▶ draft (calculated) ──submit──▶ submitted ──approve──▶ approved (payslips published)
      ▲                                                     │                        │
      └──────────────────────── return (with note) ─────────┘                 reverse (with reason)
                                                                                     ▼
                                                                                 reversed

* Inputs change → the run is flagged ``needs_recalc`` and cannot be submitted until recalculated.
* Approved and submitted runs are locked: nothing about them can change except reversal.
* Four-eyes: the person who calculated a run cannot approve it, unless they are the only
  active user in the organization who can approve payroll.
"""
import calendar as cal_mod
import csv
import io
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy import or_, select

from app.extensions import db
from app.models import (AttendanceRecord, Employee, EmployeePayItem, PayComponent, PayrollInput, PayrollLine,
                        PayrollRun, PayrollSettings, User, utcnow)
from app.models.employee import EXIT_STATUSES
from app.payroll import engine
from app.payroll.engine import ZERO, Item, PayInput, money
from app.payroll.rules import NoRuleSet, rule_set_for
from app.services import audit
from app.services.notifications import notify

PAYROLL_PLANS = ("professional", "business", "enterprise")


class PayrollError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def plan_allows_payroll(org):
    return org.plan in PAYROLL_PLANS


def dec(value, field=None, *, allow_negative=False):
    try:
        v = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, AttributeError):
        raise PayrollError("Enter a valid amount.", field)
    if not v.is_finite() or (v < 0 and not allow_negative):
        raise PayrollError("Enter a valid amount.", field)
    return money(v)


def fmt(x):
    return f"{Decimal(x or 0):,.2f}"


# ---------------------------------------------------------------- settings & components
def settings_for(org) -> PayrollSettings:
    s = db.session.scalar(select(PayrollSettings))
    if s is None:
        s = PayrollSettings(organization_id=org.id)
        db.session.add(s)
        db.session.flush()
    return s


GHANA_COMPONENTS = [
    # code, name, kind, special, taxable, calc, default, description
    ("TRANSPORT", "Transport allowance", "earning", None, True, "fixed", None, "Taxable cash allowance."),
    ("HOUSING", "Housing / rent allowance", "earning", None, True, "fixed", None, "Taxable cash allowance."),
    ("RESP", "Responsibility allowance", "earning", None, True, "fixed", None, "Taxable cash allowance."),
    ("FUEL", "Fuel allowance", "earning", None, True, "fixed", None, "Taxable cash allowance."),
    ("REIMB", "Expense reimbursement", "earning", None, False, "fixed", None,
     "Refund of business expenses actually incurred (not taxable). Do not use for allowances."),
    ("ARREARS", "Salary arrears", "earning", None, True, "fixed", None, "Back pay for earlier months."),
    ("OVERTIME", "Overtime", "earning", "overtime", True, "fixed", None,
     "Taxed under GRA overtime rules (5%/10% for qualifying junior staff)."),
    ("BONUS", "Bonus", "earning", "bonus", True, "fixed", None,
     "5% final tax up to 15% of annual basic; the excess is taxed with salary."),
    ("TIER3_EE", "Tier 3 pension (employee)", "pension_employee", None, False, "percent_basic", Decimal("5"),
     "Voluntary contribution; tax-exempt up to 16.5% of basic together with the employer share."),
    ("TIER3_ER", "Tier 3 pension (employer)", "pension_employer", None, False, "percent_basic", Decimal("5"),
     "Employer contribution; above the 16.5% cap it becomes a taxable benefit."),
    ("LOAN", "Staff loan repayment", "deduction", None, False, "fixed", None, None),
    ("ADVANCE", "Salary advance recovery", "deduction", None, False, "fixed", None, None),
    ("WELFARE", "Welfare dues", "deduction", None, False, "fixed", None, None),
    ("UNION", "Union dues", "deduction", None, False, "fixed", None, None),
]


def load_default_components(actor):
    existing = {c.code for c in db.session.scalars(select(PayComponent))}
    added = 0
    for i, (code, name, kind, special, taxable, calc, default, desc) in enumerate(GHANA_COMPONENTS):
        if code in existing:
            continue
        db.session.add(PayComponent(code=code, name=name, kind=kind, special=special, taxable=taxable, calc=calc,
                                    default_value=default, description=desc, sort_order=(i + 1) * 10))
        added += 1
    if added:
        audit.record("payroll.components_loaded", details={"added": added})
    db.session.commit()
    return added


def components(active_only=True):
    stmt = select(PayComponent)
    if active_only:
        stmt = stmt.where(PayComponent.status == "active")
    return list(db.session.scalars(stmt.order_by(PayComponent.sort_order, PayComponent.name)))


def special_component(kind):
    c = db.session.scalar(select(PayComponent).where(PayComponent.special == kind,
                                                     PayComponent.status == "active"))
    if c is None:
        raise PayrollError(f"Add an active {kind} pay component first (Pay components → Load Ghana defaults).")
    return c


def validate_component(c):
    if c.special and c.kind != "earning":
        raise PayrollError("Overtime and bonus components must be earnings.", "special")
    if c.kind != "earning":
        c.taxable = False
    if c.calc == "percent_basic" and c.default_value is not None and not (0 <= c.default_value <= 100):
        raise PayrollError("A percentage must be between 0 and 100.", "default_value")
    if c.special and c.calc != "fixed":
        raise PayrollError("Overtime and bonus are entered as amounts.", "calc")


# ---------------------------------------------------------------- employee pay setup
def pay_items(employee, on: date | None = None, start: date | None = None, end: date | None = None):
    stmt = select(EmployeePayItem).where(EmployeePayItem.employee_id == employee.id)
    if on is not None:
        start = end = on
    if start is not None:
        stmt = stmt.where(EmployeePayItem.effective_from <= end, or_(
            EmployeePayItem.effective_to.is_(None), EmployeePayItem.effective_to >= start))
    return list(db.session.scalars(stmt.order_by(EmployeePayItem.effective_from.desc(), EmployeePayItem.id)))


def add_pay_item(actor, employee, component, value, effective_from, note=None):
    if component.status != "active":
        raise PayrollError("That component is archived.", "component_id")
    if component.special:
        raise PayrollError("Overtime and bonus are one-off inputs on a payroll run, not recurring items.",
                           "component_id")
    v = dec(value, "value")
    if component.calc == "percent_basic" and v > 100:
        raise PayrollError("A percentage must be between 0 and 100.", "value")
    # End the previous open item for the same component (effective-dated change).
    for old in db.session.scalars(select(EmployeePayItem).where(
            EmployeePayItem.employee_id == employee.id, EmployeePayItem.component_id == component.id,
            EmployeePayItem.effective_to.is_(None))):
        if old.effective_from >= effective_from:
            raise PayrollError("There is already an item for this component starting on or after that date; "
                               "end or remove it first.", "effective_from")
        old.effective_to = effective_from - timedelta(days=1)
    item = EmployeePayItem(employee_id=employee.id, component_id=component.id, value=str(v),
                           effective_from=effective_from, note=(note or "").strip() or None, created_by_id=actor.id)
    db.session.add(item)
    audit.record("payroll.pay_item_added", target=employee, target_label=employee.full_name,
                 details={"component": component.code, "from": effective_from.isoformat()})
    _flag_open_runs(employee.id, effective_from)
    db.session.commit()
    return item


def end_pay_item(actor, item, end_date):
    if end_date < item.effective_from:
        raise PayrollError("The end date is before the start date.")
    item.effective_to = end_date
    audit.record("payroll.pay_item_ended", target=item.employee, target_label=item.employee.full_name,
                 details={"component": item.component.code, "to": end_date.isoformat()})
    _flag_open_runs(item.employee_id, end_date)
    db.session.commit()


def delete_pay_item(actor, item):
    emp = item.employee
    audit.record("payroll.pay_item_deleted", target=emp, target_label=emp.full_name,
                 details={"component": item.component.code})
    _flag_open_runs(emp.id, item.effective_from)
    db.session.delete(item)
    db.session.commit()


def update_tax_settings(actor, employee, *, tax_resident, ssnit_exempt, annual_tax_relief, payment_method,
                        mobile_money_network=None, mobile_money_number=None):
    relief = dec(annual_tax_relief, "annual_tax_relief") if annual_tax_relief not in (None, "") else None
    if payment_method == "mobile_money" and not (mobile_money_number or "").strip():
        raise PayrollError("Enter the mobile money number.", "mobile_money_number")
    employee.tax_resident = bool(tax_resident)
    employee.ssnit_exempt = bool(ssnit_exempt)
    employee.annual_tax_relief = relief
    employee.payment_method = payment_method
    employee.mobile_money_network = mobile_money_network or None if payment_method == "mobile_money" else None
    employee.mobile_money_number = (mobile_money_number or "").strip() or None \
        if payment_method == "mobile_money" else None
    audit.record("payroll.tax_settings_updated", target=employee, target_label=employee.full_name,
                 details={"resident": employee.tax_resident, "ssnit_exempt": employee.ssnit_exempt,
                          "relief_set": relief is not None, "payment_method": payment_method})
    _flag_open_runs(employee.id, date.today())
    db.session.commit()


def _flag_open_runs(employee_id, from_date):
    for r in db.session.scalars(select(PayrollRun).where(PayrollRun.status == "draft",
                                                         PayrollRun.period_end >= from_date)):
        r.needs_recalc = True


# ---------------------------------------------------------------- runs
def period_bounds(year, month):
    last = cal_mod.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last)


def runs(year=None):
    stmt = select(PayrollRun)
    if year:
        stmt = stmt.where(PayrollRun.year == year)
    return list(db.session.scalars(stmt.order_by(PayrollRun.year.desc(), PayrollRun.month.desc(),
                                                 PayrollRun.id.desc())))


def create_run(actor, org, year, month, pay_date=None, notes=None):
    start, end = period_bounds(year, month)
    try:
        rule_set_for(org.country_code, end)
    except NoRuleSet as e:
        raise PayrollError(str(e), "month")
    key = f"{year:04d}-{month:02d}"
    if db.session.scalar(select(PayrollRun.id).where(PayrollRun.active_key == key)):
        raise PayrollError(f"There is already a payroll run for {start:%B %Y}. Reverse it first to start again.",
                           "month")
    s = settings_for(org)
    pay_date = pay_date or date(year, month, min(s.pay_day, end.day))
    run = PayrollRun(year=year, month=month, period_start=start, period_end=end, pay_date=pay_date,
                     active_key=key, status="draft", needs_recalc=True, notes=(notes or "").strip() or None,
                     created_by_id=actor.id)
    db.session.add(run)
    db.session.flush()
    audit.record("payroll.run_created", target=run, target_label=run.label)
    db.session.commit()
    return run


def _assert_editable(run):
    if run.status != "draft":
        raise PayrollError("This payroll run is locked. Return it to draft or reverse it to make changes.")


def delete_run(actor, run):
    _assert_editable(run)
    audit.record("payroll.run_deleted", target=run, target_label=run.label)
    db.session.delete(run)
    db.session.commit()


def employees_for_run(run):
    """Everyone employed for at least one day of the period (leavers included up to their exit)."""
    stmt = select(Employee).where(
        Employee.hire_date <= run.period_end,
        or_(Employee.exit_date.is_(None), Employee.exit_date >= run.period_start),
    )
    out = []
    for e in db.session.scalars(stmt.order_by(Employee.first_name, Employee.last_name)):
        if e.employment_status in EXIT_STATUSES and e.exit_date is None:
            continue  # exited without a recorded date: cannot pay safely
        out.append(e)
    return out


# --- inputs
def add_input(actor, run, employee, component, amount, note=None, hours=None, source="manual"):
    _assert_editable(run)
    if employee.organization_id != run.organization_id:
        raise PayrollError("Unknown employee.")
    if component.status != "active":
        raise PayrollError("That component is archived.", "component_id")
    if component.calc != "fixed" and not component.special:
        raise PayrollError("Percentage components are set up per employee, not as one-off inputs.", "component_id")
    amt = dec(amount, "amount")
    if amt == 0:
        raise PayrollError("Enter an amount.", "amount")
    item = PayrollInput(run_id=run.id, employee_id=employee.id, component_id=component.id, amount=str(amt),
                        hours=hours, source=source, note=(note or "").strip()[:255] or None, created_by_id=actor.id)
    db.session.add(item)
    run.needs_recalc = True
    audit.record("payroll.input_added", target=run, target_label=run.label,
                 details={"employee": employee.employee_number, "component": component.code, "source": source})
    return item


def delete_input(actor, run, item):
    _assert_editable(run)
    audit.record("payroll.input_deleted", target=run, target_label=run.label,
                 details={"employee": item.employee.employee_number, "component": item.component.code})
    db.session.delete(item)
    run.needs_recalc = True
    db.session.commit()


def import_inputs_csv(actor, run, text):
    """CSV columns: employee_number, component_code, amount[, note]. All-or-nothing."""
    _assert_editable(run)
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    if rows and rows[0] and rows[0][0].strip().lower() in ("employee_number", "employee", "staff_id"):
        rows = rows[1:]
    emps = {e.employee_number.upper(): e for e in employees_for_run(run)}
    comps = {c.code.upper(): c for c in components()}
    errors, items = [], []
    for n, row in enumerate(rows, start=2):
        if not any(c.strip() for c in row):
            continue
        if len(row) < 3:
            errors.append(f"Row {n}: expected employee_number, component_code, amount.")
            continue
        e, c = emps.get(row[0].strip().upper()), comps.get(row[1].strip().upper())
        if e is None:
            errors.append(f"Row {n}: employee {row[0].strip()} is not in this payroll.")
            continue
        if c is None:
            errors.append(f"Row {n}: unknown component {row[1].strip()}.")
            continue
        try:
            amt = dec(row[2])
        except PayrollError:
            errors.append(f"Row {n}: invalid amount.")
            continue
        items.append((e, c, amt, row[3] if len(row) > 3 else None))
    if errors:
        raise PayrollError(" ".join(errors[:8]) + (" …" if len(errors) > 8 else ""))
    if not items:
        raise PayrollError("The file has no rows.")
    for e, c, amt, note in items:
        add_input(actor, run, e, c, amt, note, source="import")
    db.session.commit()
    return len(items)


def import_overtime(actor, run, org):
    """Turn approved attendance overtime in the period into overtime inputs (replacing earlier imports)."""
    _assert_editable(run)
    comp = special_component("overtime")
    s = settings_for(org)
    for old in [i for i in run.inputs if i.source == "attendance"]:
        db.session.delete(old)
    emps = {e.id: e for e in employees_for_run(run)}
    minutes = defaultdict(int)
    if emps:
        for r in db.session.scalars(select(AttendanceRecord).where(
                AttendanceRecord.work_date >= run.period_start, AttendanceRecord.work_date <= run.period_end,
                AttendanceRecord.employee_id.in_(list(emps)), AttendanceRecord.overtime_minutes > 0)):
            minutes[r.employee_id] += r.overtime_minutes
    count, skipped = 0, []
    for emp_id, mins in minutes.items():
        e = emps[emp_id]
        if not e.basic_salary:
            skipped.append(e.full_name)
            continue
        hours = (Decimal(mins) / 60).quantize(Decimal("0.01"))
        rate = Decimal(e.basic_salary) / s.hours_per_month * s.overtime_multiplier
        amount = money(hours * rate)
        if amount > 0:
            add_input(actor, run, e, comp, amount, note=f"{hours} h × {s.overtime_multiplier} from attendance",
                      hours=hours, source="attendance")
            count += 1
    run.needs_recalc = True
    db.session.commit()
    return count, skipped


# --- days
@dataclass
class DayCount:
    total: int
    employed: int
    unpaid_leave: int
    absent: int

    @property
    def payable(self):
        return max(self.employed - self.unpaid_leave - self.absent, 0)

    @property
    def fraction(self):
        return Decimal(self.payable) / Decimal(self.total) if self.total else Decimal(0)


def day_counts(run, org, emps, today=None):
    from app.services.attendance import Calendar, day_state, local_now
    s = settings_for(org)
    ids = [e.id for e in emps]
    cal = Calendar(run.period_start, run.period_end, ids)
    recs = defaultdict(dict)
    if s.deduct_absence and ids:
        for r in db.session.scalars(select(AttendanceRecord).where(
                AttendanceRecord.work_date >= run.period_start, AttendanceRecord.work_date <= run.period_end,
                AttendanceRecord.employee_id.in_(ids))):
            recs[r.employee_id][r.work_date] = r
    now_local = local_now(org)
    out = {}
    for e in emps:
        total = employed = unpaid = absent = 0
        d = run.period_start
        while d <= run.period_end:
            sched = cal.schedule_for(e.id, d)
            days = sched.days if sched else [0, 1, 2, 3, 4]
            in_job = e.hire_date <= d and (e.exit_date is None or d <= e.exit_date)
            counts = True if s.proration_basis == "calendar_days" else d.weekday() in days
            if counts:
                total += 1
                if in_job:
                    employed += 1
                    lv = cal.leave(e.id, d)
                    hol = cal.holiday(d)
                    if lv is not None and not lv.leave_type.paid and (
                            s.proration_basis == "calendar_days" or hol is None):
                        unpaid += 1
                    elif s.deduct_absence and sched and d.weekday() in sched.days:
                        st = day_state(org, e, d, recs[e.id].get(d), sched, hol, now_local, lv)
                        if st == "absent":
                            absent += 1
            d += timedelta(days=1)
        out[e.id] = DayCount(total, employed, unpaid, absent)
    return out


def bonus_concession_used(employee_id, year, exclude_run_id=None):
    stmt = select(PayrollLine).join(PayrollRun).where(
        PayrollLine.employee_id == employee_id, PayrollRun.year == year, PayrollRun.status == "approved")
    if exclude_run_id:
        stmt = stmt.where(PayrollRun.id != exclude_run_id)
    return sum((l.d("bonus_concession") for l in db.session.scalars(stmt)), ZERO)


def build_input(employee, run, days: DayCount, run_inputs):
    """Everything the engine needs for one employee in one run."""
    basic = Decimal(employee.basic_salary) if employee.basic_salary else ZERO
    frac = days.fraction
    basic_earned = money(basic * frac)
    p = PayInput(basic_monthly=basic, payable_fraction=frac, resident=employee.tax_resident,
                 ssnit_exempt=employee.ssnit_exempt, casual=employee.employment_type == "casual",
                 annual_relief=Decimal(employee.annual_tax_relief or 0),
                 bonus_concession_used=bonus_concession_used(employee.id, run.year, run.id))

    def amount_of(c, value):
        return money(basic_earned * value / 100) if c.calc == "percent_basic" else money(value * frac)

    # Recurring items apply if active on the reference date: the last day of the period, or the
    # exit date for leavers. A mid-month change therefore applies to that whole month.
    ref = min(run.period_end, employee.exit_date) if employee.exit_date else run.period_end
    for it in pay_items(employee, on=ref):
        c = it.component
        if c.status != "active":
            continue
        _add(p, c, amount_of(c, it.value_d))
    for inp in run_inputs:
        _add(p, inp.component, inp.amount_d)
    return p


def _add(p: PayInput, c: PayComponent, amount):
    if c.kind == "earning":
        if c.special == "overtime":
            p.overtime += amount
        elif c.special == "bonus":
            p.bonus += amount
        else:
            p.earnings.append(Item(c.code, c.name, amount, c.taxable))
    elif c.kind == "deduction":
        p.deductions.append(Item(c.code, c.name, amount, False))
    elif c.kind == "pension_employee":
        p.pension_employee += amount
    elif c.kind == "pension_employer":
        p.pension_employer += amount


TOTAL_KEYS = ("basic", "taxable_allowances", "non_taxable_allowances", "overtime", "bonus", "gross",
              "ssnit_employee", "ssnit_employer", "tier1", "tier2", "pension_employee", "pension_employer",
              "paye", "overtime_tax", "bonus_tax", "other_deductions", "total_deductions", "net_pay",
              "employer_cost")


def calculate(actor, run, org, today=None):
    _assert_editable(run)
    rules = rule_set_for(org.country_code, run.period_end)
    emps = employees_for_run(run)
    days = day_counts(run, org, emps, today)
    inputs_by_emp = defaultdict(list)
    for i in run.inputs:
        inputs_by_emp[i.employee_id].append(i)
    emp_ids = {e.id for e in emps}
    for i in run.inputs:
        if i.employee_id not in emp_ids:
            raise PayrollError(f"{i.employee.full_name} has inputs but is not employed in this period.")
    for line in list(run.lines):
        db.session.delete(line)
    db.session.flush()
    totals = defaultdict(lambda: ZERO)
    by_component = defaultdict(lambda: ZERO)
    count = 0
    for e in emps:
        warnings, status = [], "ok"
        dc = days[e.id]
        if not e.basic_salary:
            warnings.append("No basic salary recorded — not paid.")
            status = "error"
        p = build_input(e, run, dc, inputs_by_emp.get(e.id, []))
        res = engine.calculate(rules, p)
        figs = res.as_dict()
        figs.update({"days_total": dc.total, "days_employed": dc.employed, "days_unpaid_leave": dc.unpaid_leave,
                     "days_absent": dc.absent, "days_payable": dc.payable})
        if res.net_pay < 0:
            status = "error"
            warnings.append("Deductions exceed pay.")
        if e.payment_method == "bank" and not e.bank_account_number:
            warnings.append("No bank account number.")
        if e.payment_method == "mobile_money" and not e.mobile_money_number:
            warnings.append("No mobile money number.")
        if not e.ssnit_exempt and not (e.ssnit_number or e.ghana_card_number):
            warnings.append("No SSNIT or Ghana Card number.")
        if not (e.tin or e.ghana_card_number):
            warnings.append("No TIN / Ghana Card number.")
        if e.employment_status == "suspended":
            warnings.append("Employee is suspended — check that pay is due.")
        if dc.unpaid_leave:
            warnings.append(f"{dc.unpaid_leave} day(s) of unpaid leave deducted.")
        if dc.absent:
            warnings.append(f"{dc.absent} day(s) of absence deducted.")
        if status == "ok" and any(w for w in warnings if not w.endswith("deducted.")):
            status = "warning"
        line = PayrollLine(
            run_id=run.id, employee_id=e.id, employee_number=e.employee_number, employee_name=e.full_name,
            department_name=e.department.name if e.department else None,
            position_title=e.position.title if e.position else None, employment_type=e.employment_type,
            hire_date=e.hire_date, payment_method=e.payment_method,
            bank_name=e.bank_name if e.payment_method == "bank" else
            (dict(MOMO).get(e.mobile_money_network) if e.payment_method == "mobile_money" else None),
            bank_branch=e.bank_branch if e.payment_method == "bank" else None,
            account_number=e.bank_account_number if e.payment_method == "bank" else
            (e.mobile_money_number if e.payment_method == "mobile_money" else None),
            ssnit_number=e.ssnit_number, tin=e.tin, ghana_card_number=e.ghana_card_number,
            figures=figs, status=status, warnings=warnings)
        db.session.add(line)
        if status != "error":
            count += 1
            for k in TOTAL_KEYS:
                totals[k] += getattr(res, k)
            for it in res.earnings + res.deductions:
                by_component[it.code] += it.amount
    t = {k: str(money(totals[k])) for k in TOTAL_KEYS}
    t["total_tax"] = str(money(totals["paye"] + totals["overtime_tax"] + totals["bonus_tax"]))
    t["by_component"] = {k: str(v) for k, v in by_component.items()}
    run.totals = t
    run.employee_count = count
    run.rule_set_code = rules.code
    run.calculated_at, run.calculated_by_id = utcnow(), actor.id
    run.needs_recalc = False
    audit.record("payroll.run_calculated", target=run, target_label=run.label,
                 details={"employees": count, "rule_set": rules.code})
    db.session.commit()
    return run


MOMO = [("mtn", "MTN MoMo"), ("telecel", "Telecel Cash"), ("at", "AT Money")]


def errors_in(run):
    return [l for l in run.lines if l.status == "error"]


def approvers(org):
    return [u for u in db.session.scalars(select(User).where(User.active.is_(True),
                                                             User.organization_id == org.id))
            if u.has_permission("payroll.approve")]


def submit(actor, run, org):
    _assert_editable(run)
    if not run.is_calculated or run.needs_recalc:
        raise PayrollError("Recalculate the payroll before submitting it — inputs have changed.")
    bad = errors_in(run)
    if bad and len(bad) == len(run.lines):
        raise PayrollError("Nobody can be paid in this run. Fix the errors first.")
    if any(l.d("net_pay") < 0 for l in bad):
        raise PayrollError("Some payslips have negative net pay. Fix their deductions first.")
    run.status, run.submitted_by_id, run.submitted_at = "submitted", actor.id, utcnow()
    run.return_note = None
    audit.record("payroll.run_submitted", target=run, target_label=run.label)
    for u in approvers(org):
        if u.id != actor.id:
            notify(u, f"Payroll for {run.label} is ready for approval",
                   f"{run.employee_count} employees · net {org.currency} {fmt(run.total('net_pay'))}",
                   link=f"/app/payroll/runs/{run.id}", icon="wallet", category="approvals", private_body=True)
    db.session.commit()


def can_approve(user, run, org):
    if not user.has_permission("payroll.approve") or run.status != "submitted":
        return False, None
    if user.id == run.calculated_by_id:
        others = [u for u in approvers(org) if u.id != user.id]
        if others:
            return False, "Another approver must approve this run because you calculated it (four-eyes rule)."
    return True, None


def _email_payslip(user, line, run, settings):
    """Stage 19: e-mail the payslip as a (password-protected) PDF, built when the e-mail is sent."""
    from app.services.notifications import preferences, queue_email
    from app.services.pdf import password_hint
    if not preferences(user)["payroll"]["email"]:
        return None
    hint = password_hint(settings.payslip_password)
    body = (f"Your payslip for {run.label} is attached as a PDF."
            + (f" To open it, use {hint}." if hint else "")
            + " You can also see it any time in HRMaster+.")
    return queue_email(user, f"Your payslip for {run.label}", body, f"/app/payroll/payslips/{line.id}", "payroll",
                       attachments=[{"generate": "payslip", "line_id": line.id,
                                     "filename": f"payslip-{run.year}-{run.month:02d}-{line.employee_number}.pdf",
                                     "mimetype": "application/pdf"}],
                       dedupe_key=f"payslip-{line.id}")


def payslip_file(line, org):
    """(bytes, filename) for a payslip PDF, protected according to the organization's rule."""
    from app.services.pdf import payslip_password, payslip_pdf
    settings = settings_for(org)
    pw = payslip_password(settings.payslip_password, line.employee)
    data = payslip_pdf(line, line.run, org, settings, ytd(line), password=pw)
    return data, f"payslip-{line.run.year}-{line.run.month:02d}-{line.employee_number}.pdf"


def approve(actor, run, org):
    ok, why = can_approve(actor, run, org)
    if not ok:
        raise PayrollError(why or "You cannot approve this payroll run.")
    run.status, run.approved_by_id, run.approved_at = "approved", actor.id, utcnow()
    audit.record("payroll.run_approved", target=run, target_label=run.label,
                 details={"employees": run.employee_count, "rule_set": run.rule_set_code})
    settings = settings_for(org)
    for line in run.lines:
        if line.status != "error" and line.employee.user and line.employee.user.active:
            user = line.employee.user
            notify(user, f"Your payslip for {run.label} is ready", None,
                   link=f"/app/payroll/payslips/{line.id}", icon="wallet", email=not settings.email_payslips)
            if settings.email_payslips:
                _email_payslip(user, line, run, settings)
    if run.submitted_by and run.submitted_by_id != actor.id:
        notify(run.submitted_by, f"Payroll for {run.label} approved", None, link=f"/app/payroll/runs/{run.id}",
               icon="wallet")
    db.session.commit()


def return_to_draft(actor, run, note):
    if run.status != "submitted":
        raise PayrollError("Only submitted runs can be returned.")
    if not (note or "").strip():
        raise PayrollError("Say what needs to change.", "note")
    run.status, run.return_note = "draft", note.strip()[:500]
    audit.record("payroll.run_returned", target=run, target_label=run.label, details={"note": run.return_note})
    if run.submitted_by and run.submitted_by_id != actor.id:
        notify(run.submitted_by, f"Payroll for {run.label} returned", run.return_note,
               link=f"/app/payroll/runs/{run.id}", icon="wallet")
    db.session.commit()


def reverse(actor, run, reason):
    if run.status != "approved":
        raise PayrollError("Only approved runs can be reversed.")
    if not (reason or "").strip():
        raise PayrollError("Give a reason for the reversal.", "reason")
    run.status, run.active_key = "reversed", None
    run.reversed_by_id, run.reversed_at, run.reverse_reason = actor.id, utcnow(), reason.strip()[:500]
    audit.record("payroll.run_reversed", target=run, target_label=run.label, details={"reason": run.reverse_reason})
    db.session.commit()


# ---------------------------------------------------------------- payslips
def payslips_for(employee):
    return list(db.session.scalars(select(PayrollLine).join(PayrollRun).where(
        PayrollLine.employee_id == employee.id, PayrollRun.status == "approved", PayrollLine.status != "error")
        .order_by(PayrollRun.year.desc(), PayrollRun.month.desc())))


def can_view_line(user, line):
    if user.has_permission("payroll.view"):
        return True
    emp = line.employee
    return (emp.user_id == user.id and line.run.status == "approved" and line.status != "error"
            and user.has_permission("payroll.self"))


def ytd(line):
    """Year-to-date totals for a payslip (approved runs up to and including this one)."""
    rows = db.session.scalars(select(PayrollLine).join(PayrollRun).where(
        PayrollLine.employee_id == line.employee_id, PayrollRun.year == line.run.year,
        PayrollRun.month <= line.run.month, PayrollLine.status != "error",
        or_(PayrollRun.status == "approved", PayrollRun.id == line.run_id)))
    keys = ("gross", "ssnit_employee", "paye", "overtime_tax", "bonus_tax", "net_pay")
    out = {k: ZERO for k in keys}
    for l in rows:
        for k in keys:
            out[k] += l.d(k)
    out["tax"] = out["paye"] + out["overtime_tax"] + out["bonus_tax"]
    return out


# ---------------------------------------------------------------- reports
REPORTS = {
    "register": "Payroll register",
    "bank": "Payment schedule (bank and mobile money)",
    "paye": "PAYE schedule (GRA)",
    "ssnit": "SSNIT Tier 1 schedule",
    "tier2": "Tier 2 schedule",
    "journal": "Accounting journal summary",
}


def _csv_safe(v):
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") and not _is_number(s) else s


def _is_number(s):
    try:
        Decimal(s)
        return True
    except InvalidOperation:
        return False


def report_rows(run, kind):
    lines = [l for l in run.lines if l.status != "error"]
    if kind == "register":
        head = ["Employee No.", "Name", "Department", "Position", "Days payable", "Basic", "Taxable allowances",
                "Non-taxable allowances", "Overtime", "Bonus", "Gross", "SSNIT 5.5%", "Tier 3 (employee)",
                "Relief", "Chargeable income", "PAYE", "Overtime tax", "Bonus tax", "Other deductions",
                "Total deductions", "Net pay", "SSNIT 13% (employer)", "Tier 3 (employer)", "Employer cost"]
        rows = [[l.employee_number, l.employee_name, l.department_name, l.position_title,
                 f"{l.figures.get('days_payable')}/{l.figures.get('days_total')}"] +
                [str(l.d(k)) for k in ("basic", "taxable_allowances", "non_taxable_allowances", "overtime", "bonus",
                                       "gross", "ssnit_employee", "pension_employee", "relief", "chargeable_income",
                                       "paye", "overtime_tax", "bonus_tax", "other_deductions", "total_deductions",
                                       "net_pay", "ssnit_employer", "pension_employer", "employer_cost")]
                for l in lines]
    elif kind == "bank":
        head = ["Employee No.", "Name", "Method", "Bank / network", "Branch", "Account / wallet", "Net pay"]
        names = {"bank": "Bank", "mobile_money": "Mobile money", "cash": "Cash"}
        rows = [[l.employee_number, l.employee_name, names.get(l.payment_method, l.payment_method), l.bank_name,
                 l.bank_branch, l.account_number, str(l.d("net_pay"))] for l in lines]
    elif kind == "paye":
        head = ["TIN / Ghana Card", "Employee No.", "Name", "Position", "Resident", "Basic salary",
                "Cash allowances", "Bonus", "Overtime", "Gross", "SSNIT (employee)", "Tier 3 relief",
                "Personal relief", "Chargeable income", "PAYE", "Overtime tax", "Bonus tax", "Total tax"]
        rows = [[l.tin or l.ghana_card_number, l.employee_number, l.employee_name, l.position_title,
                 "Y" if l.figures.get("paye_method") != "non_resident" else "N"] +
                [str(l.d(k)) for k in ("basic", "taxable_allowances", "bonus", "overtime", "gross", "ssnit_employee",
                                       "pension_exempt", "relief", "chargeable_income", "paye", "overtime_tax",
                                       "bonus_tax")] + [str(l.total_tax)] for l in lines]
    elif kind == "ssnit":
        head = ["SSNIT / Ghana Card No.", "Employee No.", "Name", "Basic salary", "Insurable earnings",
                "Employee 5.5%", "Employer 13%", "Total 18.5%", "Tier 1 (13.5%)", "Tier 2 (5%)"]
        rows = [[l.ssnit_number or l.ghana_card_number, l.employee_number, l.employee_name] +
                [str(l.d(k)) for k in ("basic", "ssnit_insurable", "ssnit_employee", "ssnit_employer")] +
                [str(l.d("ssnit_employee") + l.d("ssnit_employer")), str(l.d("tier1")), str(l.d("tier2"))]
                for l in lines if l.d("ssnit_insurable") > 0]
    elif kind == "tier2":
        head = ["SSNIT / Ghana Card No.", "Employee No.", "Name", "Basic salary", "Tier 2 (5%)",
                "Tier 3 (employee)", "Tier 3 (employer)"]
        rows = [[l.ssnit_number or l.ghana_card_number, l.employee_number, l.employee_name] +
                [str(l.d(k)) for k in ("basic", "tier2", "pension_employee", "pension_employer")]
                for l in lines if l.d("tier2") > 0 or l.d("pension_employee") > 0 or l.d("pension_employer") > 0]
    elif kind == "journal":
        head = ["Account", "Debit", "Credit"]
        t = run.total
        tax = t("total_tax")
        rows = [
            ["Salaries and wages expense (gross pay)", str(t("gross")), ""],
            ["Employer SSNIT expense (13%)", str(t("ssnit_employer")), ""],
            ["Employer Tier 3 expense", str(t("pension_employer")), ""],
            ["PAYE payable — GRA", "", str(tax)],
            ["SSNIT Tier 1 payable (13.5%)", "", str(t("tier1"))],
            ["Tier 2 payable — trustee (5%)", "", str(t("tier2"))],
            ["Tier 3 payable — trustee", "", str(t("pension_employee") + t("pension_employer"))],
            ["Other deductions payable", "", str(t("other_deductions"))],
            ["Net salaries payable", "", str(t("net_pay"))],
        ]
    else:
        raise KeyError(kind)
    return head, rows


def report_csv(run, kind):
    head, rows = report_rows(run, kind)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(head)
    for r in rows:
        w.writerow([_csv_safe(v) for v in r])
    if kind in ("register", "bank", "paye", "ssnit", "tier2"):
        num_cols = [i for i, h in enumerate(head) if i >= 3 and rows and all(_is_number(str(r[i] or "0"))
                                                                              for r in rows)]
        if rows and num_cols:
            total = [""] * len(head)
            total[0] = "TOTAL"
            for i in num_cols:
                total[i] = str(sum((Decimal(str(r[i] or "0")) for r in rows), ZERO))
            w.writerow(total)
    audit.record("payroll.report_exported", target=run, target_label=run.label, details={"report": kind},
                 commit=True)
    return buf.getvalue()


# ---------------------------------------------------------------- preview
def preview(employee, org, on: date):
    """Full-month estimate for the pay setup page (no attendance or one-off inputs)."""
    rules = rule_set_for(org.country_code, on)

    class _Run:
        year, period_start, period_end, id = on.year, on.replace(day=1), period_bounds(on.year, on.month)[1], None
    p = build_input(employee, _Run, DayCount(1, 1, 0, 0), [])
    return engine.calculate(rules, p)


def annual_summary(employee, year):
    """Approved payslips for a year with totals (P9-style annual tax summary)."""
    lines = list(db.session.scalars(select(PayrollLine).join(PayrollRun).where(
        PayrollLine.employee_id == employee.id, PayrollRun.year == year, PayrollRun.status == "approved",
        PayrollLine.status != "error").order_by(PayrollRun.month)))
    keys = ("basic", "taxable_allowances", "non_taxable_allowances", "overtime", "bonus", "gross", "ssnit_employee",
            "pension_employee", "relief", "chargeable_income", "paye", "overtime_tax", "bonus_tax", "net_pay",
            "ssnit_employer")
    totals = {k: sum((l.d(k) for l in lines), ZERO) for k in keys}
    totals["tax"] = totals["paye"] + totals["overtime_tax"] + totals["bonus_tax"]
    return lines, totals


def payslip_years(employee):
    return sorted({l.run.year for l in payslips_for(employee)}, reverse=True)
