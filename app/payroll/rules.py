"""Effective-dated statutory payroll rule sets.

Each rule set is immutable and identified by a version code (e.g. ``GH-2026.2``). A payroll
run records the code it was calculated with, so a payslip can always be explained later
even after the rules change.

Ghana sources (verified 22 Nov 2026):

* PAYE bands, resident individuals:
  - 1 Jan 2024 – 31 Aug 2026: Income Tax (Amendment) (No. 2) Act, 2023 (Act 1111). First
    GH₵490 free, then 110 @ 5%, 130 @ 10%, 3,166.67 @ 17.5%, 16,000 @ 25%, 30,520 @ 30%,
    above 50,416.67 @ 35% (monthly).
  - From 1 Sep 2026: Income Tax (Amendment) Act, 2026 (Act 1178), effective date announced
    by GRA. First GH₵588 free, then 80 @ 5%, 100 @ 10%, 2,900 @ 17.5%, 16,000 @ 25%,
    30,332 @ 30%, above 50,000 @ 35% (monthly), as published on gra.gov.gh (PAYE page).
* Non-resident individuals: flat 25% of chargeable income; bonus or overtime 20%.
* Bonus: 5% final tax on bonuses up to 15% of annual basic salary; any excess is added to
  employment income and taxed at graduated rates.
* Overtime: only for junior staff whose qualifying employment income for the year is not
  more than GH₵18,000: 5% on overtime up to 50% of monthly basic salary, 10% on the excess;
  overtime is not added to chargeable income.
* Casual workers: 5% final tax on the payment.
* Deductible before PAYE: employee SSNIT (5.5% of basic) and provident fund / Tier 3
  contributions up to 16.5% of basic salary (employer, employee or both).
* SSNIT (National Pensions Act, 2008, Act 766): employer 13% + employee 5.5% = 18.5% of basic
  salary; 13.5% to SSNIT (Tier 1) and 5% to the occupational scheme (Tier 2). 2026 insurable
  earnings: minimum GH₵587.79, maximum GH₵69,000 per month (SSNIT/NPRA, effective
  1 Jan 2026).

Earlier periods are deliberately not supported: no rule set = a clear error rather than a
guess. Add a new ``RuleSet`` whenever GRA or SSNIT publish a change, never edit an old one.
"""
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal as D


class NoRuleSet(LookupError):
    pass


@dataclass(frozen=True)
class RuleSet:
    code: str
    country: str
    effective_from: date
    title: str
    paye_bands: tuple  # ((width, rate), ...) monthly; income above the sum taxed at paye_top_rate
    paye_top_rate: D
    nonresident_rate: D
    casual_rate: D
    bonus_rate: D
    bonus_cap_pct: D  # of annual basic salary
    nonresident_bonus_overtime_rate: D
    overtime_junior_annual_limit: D
    overtime_split_pct: D  # of monthly basic
    overtime_low_rate: D
    overtime_high_rate: D
    ssnit_employee_rate: D
    ssnit_employer_rate: D
    tier1_rate: D
    tier2_rate: D
    ssnit_min_insurable: D
    ssnit_max_insurable: D
    pension_exempt_cap_pct: D  # Tier 3 / provident fund, of basic salary
    sources: tuple = field(default_factory=tuple)
    notes: str = ""

    @property
    def paye_top_threshold(self):
        return sum((w for w, _ in self.paye_bands), D(0))

    def band_table(self):
        """[(from, to, rate)] for display."""
        out, lo = [], D(0)
        for w, r in self.paye_bands:
            out.append((lo, lo + w, r))
            lo += w
        out.append((lo, None, self.paye_top_rate))
        return out


_GH_COMMON = dict(
    country="GH",
    paye_top_rate=D("0.35"),
    nonresident_rate=D("0.25"),
    casual_rate=D("0.05"),
    bonus_rate=D("0.05"),
    bonus_cap_pct=D("0.15"),
    nonresident_bonus_overtime_rate=D("0.20"),
    overtime_junior_annual_limit=D("18000"),
    overtime_split_pct=D("0.50"),
    overtime_low_rate=D("0.05"),
    overtime_high_rate=D("0.10"),
    ssnit_employee_rate=D("0.055"),
    ssnit_employer_rate=D("0.13"),
    tier1_rate=D("0.135"),
    tier2_rate=D("0.05"),
    ssnit_min_insurable=D("587.79"),
    ssnit_max_insurable=D("69000"),
    pension_exempt_cap_pct=D("0.165"),
)

_SSNIT_2026 = ("SSNIT/NPRA: 2026 minimum and maximum insurable earnings (effective 1 Jan 2026)",
               "https://www.ssnit.org.gh/")

RULE_SETS = [
    RuleSet(
        code="GH-2026.1", effective_from=date(2026, 1, 1),
        title="Ghana 2026 (PAYE bands of Act 1111; SSNIT 2026 limits)",
        paye_bands=((D("490"), D("0")), (D("110"), D("0.05")), (D("130"), D("0.10")),
                    (D("3166.67"), D("0.175")), (D("16000"), D("0.25")), (D("30520"), D("0.30"))),
        sources=(("Income Tax (Amendment) (No. 2) Act, 2023 (Act 1111) — monthly bands from 1 Jan 2024",
                  "https://gra.gov.gh/domestic-tax/tax-types/paye/"), _SSNIT_2026),
        notes="Applies to periods ending 1 Jan – 31 Aug 2026.",
        **_GH_COMMON,
    ),
    RuleSet(
        code="GH-2026.2", effective_from=date(2026, 9, 1),
        title="Ghana from Sep 2026 (PAYE bands of Act 1178; SSNIT 2026 limits)",
        paye_bands=((D("588"), D("0")), (D("80"), D("0.05")), (D("100"), D("0.10")),
                    (D("2900"), D("0.175")), (D("16000"), D("0.25")), (D("30332"), D("0.30"))),
        sources=(("Income Tax (Amendment) Act, 2026 (Act 1178) — GRA: effective 1 Sep 2026",
                  "https://gra.gov.gh/domestic-tax/tax-types/paye/"), _SSNIT_2026),
        notes="Monthly tax-free threshold raised from GH₵490 to GH₵588.",
        **_GH_COMMON,
    ),
]

SUPPORTED_COUNTRIES = {"GH": "Ghana"}


def rule_sets_for(country):
    return sorted((r for r in RULE_SETS if r.country == country), key=lambda r: r.effective_from)


def rule_set_for(country, on: date) -> RuleSet:
    chosen = None
    for r in rule_sets_for(country):
        if r.effective_from <= on:
            chosen = r
    if chosen is None:
        name = SUPPORTED_COUNTRIES.get(country)
        if not name:
            raise NoRuleSet(f"Statutory payroll rules for country '{country}' are not available yet.")
        first = rule_sets_for(country)[0].effective_from
        raise NoRuleSet(f"{name} payroll rules are available for periods from {first:%B %Y} onwards.")
    return chosen


def by_code(code) -> RuleSet:
    for r in RULE_SETS:
        if r.code == code:
            return r
    raise NoRuleSet(f"Unknown rule set {code}.")
