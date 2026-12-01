"""Pure payroll calculation: no database, no Flask. Same inputs → same payslip.

All money is ``Decimal`` rounded half-up to 2 places at each reported figure.
"""
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal as D

from app.payroll.rules import RuleSet

ZERO = D("0")
CENT = D("0.01")


def money(x) -> D:
    return D(x).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class Item:
    code: str
    name: str
    amount: D
    taxable: bool = True  # earnings only


@dataclass
class PayInput:
    basic_monthly: D                  # contractual full-month basic salary
    payable_fraction: D = D("1")      # share of the month paid (joiners/leavers, unpaid days)
    earnings: list = field(default_factory=list)       # Item: allowances (taxable or not)
    deductions: list = field(default_factory=list)     # Item: post-tax deductions (loans, dues…)
    overtime: D = ZERO
    bonus: D = ZERO
    pension_employee: D = ZERO        # voluntary Tier 3 / provident fund, employee share
    pension_employer: D = ZERO        # Tier 3 / provident fund, employer share
    resident: bool = True
    ssnit_exempt: bool = False
    casual: bool = False
    annual_relief: D = ZERO           # personal reliefs granted by GRA for the year
    bonus_concession_used: D = ZERO   # bonus already taxed at the 5% rate earlier this year


@dataclass
class PayResult:
    rule_set: str
    basic_monthly: D
    payable_fraction: D
    basic: D
    earnings: list
    deductions: list
    taxable_allowances: D
    non_taxable_allowances: D
    overtime: D
    bonus: D
    gross: D
    ssnit_insurable: D
    ssnit_employee: D
    ssnit_employer: D
    tier1: D
    tier2: D
    pension_employee: D
    pension_employer: D
    pension_exempt: D
    pension_taxable_benefit: D
    relief: D
    overtime_qualifies: bool
    overtime_taxed_separately: D
    overtime_tax: D
    bonus_concession: D
    bonus_tax: D
    bonus_excess: D
    chargeable_income: D
    paye: D
    paye_method: str
    other_deductions: D
    total_deductions: D
    net_pay: D
    employer_cost: D
    notes: list

    @property
    def total_tax(self):
        return self.paye + self.overtime_tax + self.bonus_tax

    def as_dict(self):
        out = {}
        for k, v in self.__dict__.items():
            if isinstance(v, D):
                out[k] = str(v)
            elif k in ("earnings", "deductions"):
                out[k] = [{"code": i.code, "name": i.name, "amount": str(money(i.amount)), "taxable": i.taxable}
                          for i in v]
            else:
                out[k] = v
        return out


def graduated_tax(rules: RuleSet, chargeable: D) -> D:
    tax, remaining = ZERO, max(chargeable, ZERO)
    for width, rate in rules.paye_bands:
        part = min(remaining, width)
        tax += part * rate
        remaining -= part
        if remaining <= 0:
            return money(tax)
    return money(tax + remaining * rules.paye_top_rate)


def calculate(rules: RuleSet, p: PayInput) -> PayResult:
    notes = []
    basic_monthly = money(p.basic_monthly)
    basic = money(basic_monthly * p.payable_fraction)
    earnings = [Item(i.code, i.name, money(i.amount), i.taxable) for i in p.earnings if money(i.amount) != 0]
    deductions = [Item(i.code, i.name, money(i.amount), False) for i in p.deductions if money(i.amount) != 0]
    taxable_allow = sum((i.amount for i in earnings if i.taxable), ZERO)
    non_taxable_allow = sum((i.amount for i in earnings if not i.taxable), ZERO)
    overtime, bonus = money(p.overtime), money(p.bonus)
    gross = basic + taxable_allow + non_taxable_allow + overtime + bonus

    # --- SSNIT (on basic salary only) --------------------------------------
    insurable = ZERO
    ee = er = t1 = t2 = ZERO
    if not p.ssnit_exempt and basic > 0:
        insurable = basic
        if p.payable_fraction >= 1 and insurable < rules.ssnit_min_insurable:
            insurable = rules.ssnit_min_insurable
            notes.append(f"SSNIT charged on the minimum insurable earnings of {rules.ssnit_min_insurable}.")
        if insurable > rules.ssnit_max_insurable:
            insurable = rules.ssnit_max_insurable
            notes.append(f"SSNIT capped at the maximum insurable earnings of {rules.ssnit_max_insurable}.")
        ee = money(insurable * rules.ssnit_employee_rate)
        er = money(insurable * rules.ssnit_employer_rate)
        t2 = money(insurable * rules.tier2_rate)
        t1 = ee + er - t2

    # --- Tier 3 / provident fund ------------------------------------------
    pen_ee, pen_er = money(p.pension_employee), money(p.pension_employer)
    cap = money(basic * rules.pension_exempt_cap_pct)
    pen_exempt = min(pen_ee + pen_er, cap)
    # Employer contributions above the exempt cap are a taxable benefit; employee contributions
    # above it are simply not deductible. Net effect on chargeable income:
    pen_benefit = max(pen_er - max(cap - pen_ee, ZERO), ZERO)
    if pen_ee + pen_er > cap:
        notes.append(f"Tier 3 contributions above 16.5% of basic ({cap}) are not tax-exempt.")

    relief = money(p.annual_relief / 12) if p.annual_relief else ZERO

    # --- Overtime -----------------------------------------------------------
    annual_qualifying = (basic_monthly + taxable_allow) * 12
    ot_qualifies = p.resident and not p.casual and annual_qualifying <= rules.overtime_junior_annual_limit
    ot_tax = ZERO
    ot_separate = ZERO
    if overtime > 0:
        if not p.resident:
            ot_tax = money(overtime * rules.nonresident_bonus_overtime_rate)
            ot_separate = overtime
        elif ot_qualifies:
            split = money(basic * rules.overtime_split_pct)
            low = min(overtime, split)
            ot_tax = money(low * rules.overtime_low_rate + (overtime - low) * rules.overtime_high_rate)
            ot_separate = overtime
        elif not p.casual:
            notes.append("Overtime taxed with salary: employee is not junior staff "
                         f"(qualifying income above {rules.overtime_junior_annual_limit:,.0f} a year).")

    # --- Bonus --------------------------------------------------------------
    b_conc = b_tax = b_excess = ZERO
    if bonus > 0:
        if not p.resident:
            b_tax = money(bonus * rules.nonresident_bonus_overtime_rate)
        elif not p.casual:
            annual_cap = money(basic_monthly * 12 * rules.bonus_cap_pct)
            available = max(annual_cap - p.bonus_concession_used, ZERO)
            b_conc = min(bonus, available)
            b_excess = bonus - b_conc
            b_tax = money(b_conc * rules.bonus_rate)
            if b_excess > 0:
                notes.append(f"Bonus above 15% of annual basic ({annual_cap}) taxed with salary: {b_excess}.")

    # --- PAYE ---------------------------------------------------------------
    if p.casual:
        chargeable = basic + taxable_allow + overtime + bonus
        paye = money(chargeable * rules.casual_rate)
        method = "casual"
        ot_tax = b_tax = ZERO
    else:
        chargeable = (basic + taxable_allow + (overtime - ot_separate) + b_excess + pen_benefit
                      - ee - min(pen_ee, pen_exempt) - relief)
        chargeable = max(money(chargeable), ZERO)
        if p.resident:
            paye, method = graduated_tax(rules, chargeable), "graduated"
        else:
            paye, method = money(chargeable * rules.nonresident_rate), "non_resident"

    other = sum((i.amount for i in deductions), ZERO)
    total_ded = ee + paye + ot_tax + b_tax + pen_ee + other
    net = gross - total_ded
    if net < 0:
        notes.append("Deductions exceed pay: net pay is negative.")
    return PayResult(
        rule_set=rules.code, basic_monthly=basic_monthly, payable_fraction=D(p.payable_fraction), basic=basic,
        earnings=earnings, deductions=deductions, taxable_allowances=taxable_allow,
        non_taxable_allowances=non_taxable_allow, overtime=overtime, bonus=bonus, gross=gross,
        ssnit_insurable=money(insurable), ssnit_employee=ee, ssnit_employer=er, tier1=t1, tier2=t2,
        pension_employee=pen_ee, pension_employer=pen_er, pension_exempt=pen_exempt,
        pension_taxable_benefit=pen_benefit, relief=relief, overtime_qualifies=ot_qualifies,
        overtime_taxed_separately=ot_separate, overtime_tax=ot_tax, bonus_concession=b_conc, bonus_tax=b_tax,
        bonus_excess=b_excess, chargeable_income=chargeable, paye=paye, paye_method=method,
        other_deductions=other, total_deductions=total_ded, net_pay=net, employer_cost=gross + er + pen_er,
        notes=notes,
    )
