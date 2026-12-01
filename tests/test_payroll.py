"""Stage 8: Ghana payroll."""
import io
from datetime import date, time
from decimal import Decimal as D

import pytest
from sqlalchemy import text

from app.extensions import db
from app.models import (AuditLog, Employee, EmployeePayItem, LeaveType, Notification, Organization, PayComponent,
                        PayrollLine, PayrollRun, User)
from app.payroll.engine import PayInput, Item, calculate, graduated_tax
from app.payroll.rules import NoRuleSet, by_code, rule_set_for
from app.services import payroll as svc
from tests.conftest import add_employee, add_member, member_client

OLD, NEW = by_code("GH-2026.1"), by_code("GH-2026.2")


def _main(resp):
    return resp.get_data(as_text=True).split('id="main"', 1)[1].split("toast-region", 1)[0]


# ---------------------------------------------------------------- engine (pure)
@pytest.mark.parametrize("income, old, new", [
    ("490", "0.00", "0.00"), ("588", "4.90", "0.00"), ("1000", "65.75", "54.60"), ("3000", "415.75", "404.60"),
    ("5000", "848.50", "854.50"), ("100000", "31082.83", "31121.10"),
])
def test_paye_bands_match_gra_examples(income, old, new):
    # Old/new figures published alongside Act 1178 (e.g. 1,000 → 65.75 vs 54.60; 5,000 → 848.50 vs 854.50).
    assert graduated_tax(OLD, D(income)) == D(old)
    assert graduated_tax(NEW, D(income)) == D(new)


def test_rule_set_selection():
    assert rule_set_for("GH", date(2026, 8, 31)).code == "GH-2026.1"
    assert rule_set_for("GH", date(2026, 9, 30)).code == "GH-2026.2"
    assert NEW.paye_top_threshold == D("50000") and OLD.paye_top_threshold == D("50416.67")
    with pytest.raises(NoRuleSet, match="from January 2026"):
        rule_set_for("GH", date(2025, 12, 31))
    with pytest.raises(NoRuleSet, match="not available yet"):
        rule_set_for("NG", date(2026, 10, 31))
    # Max monthly increase under the new bands is 38.27 for incomes above GH¢50,416.67.
    assert graduated_tax(NEW, D("200000")) - graduated_tax(OLD, D("200000")) == D("38.27")


def test_standard_payslip():
    r = calculate(NEW, PayInput(basic_monthly=D("5000"), earnings=[Item("TRANSPORT", "Transport", D("500"))],
                                deductions=[Item("WELFARE", "Welfare", D("20"))]))
    assert r.gross == D("5500.00")
    assert r.ssnit_employee == D("275.00") and r.ssnit_employer == D("650.00")
    assert r.tier1 == D("675.00") and r.tier2 == D("250.00")
    assert r.chargeable_income == D("5225.00")  # 5000 + 500 − 275
    assert r.paye == graduated_tax(NEW, D("5225"))
    assert r.net_pay == D("5500") - D("275") - r.paye - D("20")
    assert r.employer_cost == D("6150.00")


def test_ssnit_ceiling_floor_and_exemption():
    hi = calculate(NEW, PayInput(basic_monthly=D("80000")))
    assert hi.ssnit_insurable == D("69000.00") and hi.tier1 == D("9315.00") and hi.tier2 == D("3450.00")
    assert hi.ssnit_employee == D("3795.00")
    lo = calculate(NEW, PayInput(basic_monthly=D("500")))
    assert lo.ssnit_insurable == D("587.79") and lo.tier1 == D("79.35")  # SSNIT 2026 minimum contribution
    part = calculate(NEW, PayInput(basic_monthly=D("500"), payable_fraction=D("0.5")))
    assert part.ssnit_insurable == D("250.00")  # no floor for part months
    ex = calculate(NEW, PayInput(basic_monthly=D("5000"), ssnit_exempt=True))
    assert ex.ssnit_employee == ex.ssnit_employer == D("0") and ex.chargeable_income == D("5000.00")


def test_bonus_rules():
    r = calculate(NEW, PayInput(basic_monthly=D("4000"), bonus=D("10000")))
    assert r.bonus_concession == D("7200.00")  # 15% of 48,000 annual basic
    assert r.bonus_tax == D("360.00") and r.bonus_excess == D("2800.00")
    assert r.chargeable_income == D("4000") - D("220") + D("2800")
    used = calculate(NEW, PayInput(basic_monthly=D("4000"), bonus=D("1000"), bonus_concession_used=D("7000")))
    assert used.bonus_concession == D("200") and used.bonus_excess == D("800")
    nr = calculate(NEW, PayInput(basic_monthly=D("10000"), bonus=D("1000"), resident=False))
    assert nr.bonus_tax == D("200.00") and nr.paye == D("2362.50")  # 25% of (10,000 − 550)


def test_overtime_rules():
    junior = calculate(NEW, PayInput(basic_monthly=D("1200"), overtime=D("800")))
    assert junior.overtime_qualifies
    assert junior.overtime_tax == D("50.00")  # 600 × 5% + 200 × 10%
    assert junior.chargeable_income == D("1200") - D("66")  # overtime not added
    senior = calculate(NEW, PayInput(basic_monthly=D("3000"), overtime=D("800")))
    assert not senior.overtime_qualifies and senior.overtime_tax == 0
    assert senior.chargeable_income == D("3000") - D("165") + D("800")
    assert any("not junior staff" in n for n in senior.notes)


def test_casual_relief_and_pension():
    casual = calculate(NEW, PayInput(basic_monthly=D("1000"), casual=True, ssnit_exempt=True))
    assert casual.paye == D("50.00") and casual.paye_method == "casual"
    relief = calculate(NEW, PayInput(basic_monthly=D("5000"), annual_relief=D("2400")))
    assert relief.relief == D("200.00") and relief.chargeable_income == D("4525.00")
    pen = calculate(NEW, PayInput(basic_monthly=D("10000"), pension_employee=D("1000"), pension_employer=D("1000")))
    assert pen.pension_exempt == D("1650.00") and pen.pension_taxable_benefit == D("350.00")
    assert pen.chargeable_income == D("10000") - D("550") - D("1000") + D("350")
    assert pen.net_pay == D("10000") - D("550") - D("1000") - pen.paye
    assert pen.employer_cost == D("10000") + D("1300") + D("1000")


def test_negative_net_is_flagged():
    r = calculate(NEW, PayInput(basic_monthly=D("1000"), deductions=[Item("LOAN", "Loan", D("2000"))]))
    assert r.net_pay < 0 and any("negative" in n for n in r.notes)


# ---------------------------------------------------------------- integration helpers
def _org(app, org_id, plan="professional"):
    with app.app_context():
        db.session.get(Organization, org_id).plan = plan
        db.session.commit()


def _set(app, emp_id, **fields):
    with app.app_context():
        e = db.session.get(Employee, emp_id)
        for k, v in fields.items():
            setattr(e, k, v)
        db.session.commit()


def _comp(app, code):
    with app.app_context():
        return db.session.scalar(db.select(PayComponent).where(PayComponent.code == code)).id


def _run(app, run_id):
    with app.app_context():
        r = db.session.get(PayrollRun, run_id)
        db.session.expunge(r)
        return r


def _line(app, run_id, emp_id):
    with app.app_context():
        return db.session.scalar(db.select(PayrollLine).where(PayrollLine.run_id == run_id,
                                                              PayrollLine.employee_id == emp_id))


def create_run(client, year=2026, month=10):
    r = client.post("/app/payroll/", data={"month": str(month), "year": str(year), "pay_date": "", "notes": ""})
    assert r.status_code == 302, r.get_data(as_text=True)[:2000]
    return int(r.headers["Location"].rstrip("/").split("/")[-1])


@pytest.fixture
def pay(app, two_tenants):
    ca = two_tenants["client_a"]
    _org(app, two_tenants["org_a"])
    r = ca.post("/app/payroll/components/load-defaults", follow_redirects=True)
    assert b"14 pay component(s) added" in r.data
    ca.post("/app/attendance/schedules/new", data={"name": "Std", "start_time": "08:00", "end_time": "17:00",
                                                   "break_minutes": 60, "working_days": ["0", "1", "2", "3", "4"],
                                                   "late_grace_minutes": 10, "early_grace_minutes": 10,
                                                   "overtime_threshold_minutes": 30, "is_default": "y"})
    ama = add_employee(app, ca, first_name="Ama", last_name="Mensah", hire_date="2020-01-06")
    kojo = add_employee(app, ca, first_name="Kojo", last_name="Boateng", hire_date="2020-01-06", gender="male")
    _set(app, ama, basic_salary="5000.00", bank_name="GCB Bank", bank_branch="Accra", bank_account_number="1234567890",
         ssnit_number="C012345678901", tin="P0001234567")
    _set(app, kojo, basic_salary="1200.00", payment_method="mobile_money", mobile_money_network="mtn",
         mobile_money_number="0244000111", ghana_card_number="GHA-123456789-0")
    with app.app_context():
        num = {e.id: e.employee_number for e in db.session.scalars(db.select(Employee))}
    fin = add_member(app, two_tenants["org_a"], "fin@alpha.example.com", "finance_officer")
    c_fin = member_client(app, "fin@alpha.example.com")
    uid = add_member(app, two_tenants["org_a"], "ama.mensah@alpha.example.com", "employee")
    _set(app, ama, user_id=uid)
    c_ama = member_client(app, "ama.mensah@alpha.example.com")
    return {**two_tenants, "ama": ama, "kojo": kojo, "num": num, "fin": fin, "c_fin": c_fin, "c_ama": c_ama}


# ---------------------------------------------------------------- workflow
def test_full_payroll_cycle(app, pay):
    ca, c_fin, c_ama = pay["client_a"], pay["c_fin"], pay["c_ama"]
    r = ca.post(f"/app/payroll/people/{pay['ama']}", data={
        "which": "item", "item-component_id": _comp(app, "TRANSPORT"), "item-value": "500",
        "item-effective_from": "2026-01-01", "item-note": ""}, follow_redirects=True)
    assert b"Transport allowance added" in r.data
    run_id = create_run(ca)
    run = _run(app, run_id)
    assert run.pay_date == date(2026, 10, 28) and run.status == "draft" and run.needs_recalc
    # Kojo: overtime + loan as one-off inputs
    r = ca.post(f"/app/payroll/runs/{run_id}/inputs", data={"employee_id": pay["kojo"],
                "component_id": _comp(app, "OVERTIME"), "amount": "800", "note": "Stocktake"})
    assert r.status_code == 302
    ca.post(f"/app/payroll/runs/{run_id}/inputs", data={"employee_id": pay["kojo"],
            "component_id": _comp(app, "LOAN"), "amount": "100", "note": ""})
    # cannot submit before calculating
    r = ca.post(f"/app/payroll/runs/{run_id}/submit", follow_redirects=True)
    assert b"Recalculate the payroll before submitting" in r.data
    r = ca.post(f"/app/payroll/runs/{run_id}/calculate", follow_redirects=True)
    assert b"Calculated 2 payslip(s) with rule set GH-2026.2" in r.data
    ama = _line(app, run_id, pay["ama"])
    assert ama.d("gross") == D("5500.00") and ama.d("ssnit_employee") == D("275.00")
    assert ama.d("paye") == graduated_tax(NEW, D("5225")) and ama.status == "ok"
    assert ama.figures["days_payable"] == ama.figures["days_total"] == 22  # Mon–Fri in Oct 2026
    kojo = _line(app, run_id, pay["kojo"])
    assert kojo.d("overtime_tax") == D("50.00") and kojo.d("other_deductions") == D("100.00")
    assert kojo.bank_name == "MTN MoMo" and kojo.account_number == "0244000111"
    # submit → finance officer (different person) approves
    r = ca.post(f"/app/payroll/runs/{run_id}/submit", follow_redirects=True)
    assert b"Submitted for approval" in r.data
    with app.app_context():
        assert db.session.scalar(db.select(Notification).where(
            Notification.user_id == pay["fin"], Notification.title.like("%ready for approval%")))
    r = ca.post(f"/app/payroll/runs/{run_id}/approve", follow_redirects=True)
    assert b"four-eyes" in r.data and _run(app, run_id).status == "submitted"
    r = c_fin.post(f"/app/payroll/runs/{run_id}/approve", follow_redirects=True)
    assert b"Payroll approved and locked" in r.data
    assert _run(app, run_id).status == "approved"
    # locked
    r = ca.post(f"/app/payroll/runs/{run_id}/calculate", follow_redirects=True)
    assert b"locked" in r.data
    # employee sees payslip
    with app.app_context():
        assert db.session.scalar(db.select(Notification).where(
            Notification.user_id == db.session.get(Employee, pay["ama"]).user_id,
            Notification.title.like("Your payslip%")))
    r = c_ama.get("/app/payroll/me")
    assert b"October 2026" in r.data and b"5,500.00" in r.data
    r = c_ama.get(f"/app/payroll/payslips/{ama.id}")
    assert r.status_code == 200 and b"Net pay" in r.data and b"7890" in r.data and b"1234567890" not in r.data
    assert c_ama.get(f"/app/payroll/payslips/{kojo.id}").status_code == 404
    # reports
    bank = ca.get(f"/app/payroll/runs/{run_id}/reports/bank.csv").get_data(as_text=True)
    assert "1234567890" in bank and "Mobile money" in bank and "TOTAL" in bank
    paye = ca.get(f"/app/payroll/runs/{run_id}/reports/paye.csv").get_data(as_text=True)
    assert "P0001234567" in paye and "GHA-123456789-0" in paye
    ssnit = ca.get(f"/app/payroll/runs/{run_id}/reports/ssnit.csv").get_data(as_text=True)
    assert "C012345678901" in ssnit and "675.00" in ssnit
    journal = ca.get(f"/app/payroll/runs/{run_id}/reports/journal.csv").get_data(as_text=True)
    assert "Net salaries payable" in journal
    # a second run for the same month is refused until the first is reversed
    r = ca.post("/app/payroll/", data={"month": "10", "year": "2026", "pay_date": "", "notes": ""})
    assert b"already a payroll run for October 2026" in r.data
    r = c_fin.post(f"/app/payroll/runs/{run_id}/reverse", data={"note": ""}, follow_redirects=True)
    assert b"Give a reason" in r.data
    r = c_fin.post(f"/app/payroll/runs/{run_id}/reverse", data={"note": "Wrong allowance"}, follow_redirects=True)
    assert b"reversed" in r.data
    assert c_ama.get(f"/app/payroll/payslips/{ama.id}").status_code == 404
    assert "October 2026" not in _main(c_ama.get("/app/payroll/me"))
    create_run(ca)
    with app.app_context():
        actions = set(db.session.scalars(db.select(AuditLog.action).where(AuditLog.action.like("payroll.%"))))
    assert {"payroll.run_calculated", "payroll.run_submitted", "payroll.run_approved", "payroll.run_reversed",
            "payroll.report_exported", "payroll.payslip_viewed"} <= actions


def test_return_to_draft_and_sole_approver(app, pay):
    ca, c_fin = pay["client_a"], pay["c_fin"]
    run_id = create_run(ca)
    ca.post(f"/app/payroll/runs/{run_id}/calculate")
    ca.post(f"/app/payroll/runs/{run_id}/submit")
    r = c_fin.post(f"/app/payroll/runs/{run_id}/return", data={"note": "Add Kojo's bonus"}, follow_redirects=True)
    assert b"Returned to draft" in r.data and _run(app, run_id).status == "draft"
    assert b"Add Kojo" in ca.get(f"/app/payroll/runs/{run_id}").data
    # with the finance officer deactivated, the admin is the only approver and may approve their own run
    with app.app_context():
        db.session.get(User, pay["fin"]).active = False
        db.session.commit()
    ca.post(f"/app/payroll/runs/{run_id}/submit")
    r = ca.post(f"/app/payroll/runs/{run_id}/approve", follow_redirects=True)
    assert b"Payroll approved" in r.data


def test_inputs_flag_recalculation_and_csv_import(app, pay):
    ca = pay["client_a"]
    run_id = create_run(ca)
    ca.post(f"/app/payroll/runs/{run_id}/calculate")
    assert not _run(app, run_id).needs_recalc
    nums = pay["num"]
    bad = f"employee_number,component_code,amount,note\n{nums[pay['ama']]},BONUS,1000,Q3\nNOPE-1,BONUS,5,\n"
    r = ca.post(f"/app/payroll/runs/{run_id}/inputs/import",
                data={"file": (io.BytesIO(bad.encode()), "in.csv")}, follow_redirects=True)
    assert b"NOPE-1 is not in this payroll" in r.data
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count()).select_from(db.text("payroll_inputs"))) == 0
    good = f"employee_number,component_code,amount,note\n{nums[pay['ama']]},BONUS,1000,Q3\n" \
           f"{nums[pay['kojo']]},welfare,20,\n"
    r = ca.post(f"/app/payroll/runs/{run_id}/inputs/import",
                data={"file": (io.BytesIO(good.encode()), "in.csv")}, follow_redirects=True)
    assert b"Imported 2 input(s)" in r.data
    assert _run(app, run_id).needs_recalc
    r = ca.post(f"/app/payroll/runs/{run_id}/submit", follow_redirects=True)
    assert b"Recalculate" in r.data
    ca.post(f"/app/payroll/runs/{run_id}/calculate")
    line = _line(app, run_id, pay["ama"])
    assert line.d("bonus") == D("1000") and line.d("bonus_tax") == D("50.00")
    # percentage components can't be one-off inputs
    r = ca.post(f"/app/payroll/runs/{run_id}/inputs", data={"employee_id": pay["ama"],
                "component_id": _comp(app, "TIER3_EE"), "amount": "5", "note": ""})
    assert b"Not a valid choice" in r.data


def test_proration_unpaid_leave_and_leavers(app, pay):
    ca = pay["client_a"]
    joiner = add_employee(app, ca, first_name="Yaw", last_name="New", hire_date="2026-10-19", gender="male")
    _set(app, joiner, basic_salary="2200.00", bank_account_number="999")
    leaver = add_employee(app, ca, first_name="Esi", last_name="Gone", hire_date="2019-03-04")
    _set(app, leaver, basic_salary="4400.00", bank_account_number="888", employment_status="resigned",
         exit_date=date(2026, 10, 9))
    ca.post("/app/leave/types/load-defaults")
    with app.app_context():
        from app.services import leave as leave_svc
        org = db.session.get(Organization, pay["org_a"])
        admin = db.session.get(User, pay["admin_a"])
        unpaid = db.session.scalar(db.select(LeaveType).where(LeaveType.code == "UNPAID"))
        from app.tenancy import set_tenant
        set_tenant(org.id)
        if True:
            leave_svc.submit(admin, db.session.get(Employee, pay["ama"]), unpaid, date(2026, 10, 12),
                             date(2026, 10, 16), org, reason="Personal", record_as_approved=True)
    run_id = create_run(ca)
    ca.post(f"/app/payroll/runs/{run_id}/calculate")
    j = _line(app, run_id, joiner)
    assert (j.figures["days_payable"], j.figures["days_total"]) == (10, 22)
    assert j.d("basic") == D("1000.00")
    l = _line(app, run_id, leaver)
    assert l.figures["days_payable"] == 7 and l.d("basic") == D("1400.00")
    a = _line(app, run_id, pay["ama"])
    assert a.figures["days_unpaid_leave"] == 5 and a.d("basic") == D("3863.64")
    assert "5 day(s) of unpaid leave deducted." in a.warnings
    # calendar-day basis
    s = ca.post("/app/payroll/settings", data={"pay_day": "25", "proration_basis": "calendar_days",
                                               "overtime_multiplier": "1.5", "hours_per_month": "173.33",
                                               "payslip_note": ""})
    assert s.status_code == 302 and _run(app, run_id).needs_recalc
    ca.post(f"/app/payroll/runs/{run_id}/calculate")
    j = _line(app, run_id, joiner)
    assert (j.figures["days_payable"], j.figures["days_total"]) == (13, 31)


def test_overtime_import_from_attendance(app, pay):
    ca = pay["client_a"]
    with app.app_context():
        from app.services.attendance import set_times
        from app.tenancy import set_tenant
        org = db.session.get(Organization, pay["org_a"])
        admin = db.session.get(User, pay["admin_a"])
        set_tenant(org.id)
        if True:
            kojo = db.session.get(Employee, pay["kojo"])
            set_times(admin, kojo, date(2026, 10, 6), time(8, 0), time(19, 0), org)
            set_times(admin, kojo, date(2026, 10, 7), time(8, 0), time(18, 0), org)
            db.session.commit()
    run_id = create_run(ca)
    r = ca.post(f"/app/payroll/runs/{run_id}/import-overtime", follow_redirects=True)
    assert b"Imported overtime for 1 employee(s)" in r.data
    with app.app_context():
        item = db.session.scalar(db.select(db.text("1")).select_from(db.text("payroll_inputs")))
        assert item == 1
        from app.models import PayrollInput
        inp = db.session.scalar(db.select(PayrollInput))
        assert inp.hours == D("3.00") and inp.source == "attendance"
        assert inp.amount_d == (D("3") * D("1200") / D("173.33") * D("1.5")).quantize(D("0.01"))
    ca.post(f"/app/payroll/runs/{run_id}/import-overtime")  # replaces, never duplicates
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count()).select_from(db.text("payroll_inputs"))) == 1


def test_pay_items_are_effective_dated(app, pay):
    ca = pay["client_a"]
    url = f"/app/payroll/people/{pay['ama']}"
    comp = _comp(app, "HOUSING")
    ca.post(url, data={"which": "item", "item-component_id": comp, "item-value": "800",
                       "item-effective_from": "2026-01-01", "item-note": ""})
    ca.post(url, data={"which": "item", "item-component_id": comp, "item-value": "1000",
                       "item-effective_from": "2026-10-15", "item-note": "Raise"})
    with app.app_context():
        items = db.session.scalars(db.select(EmployeePayItem).order_by(EmployeePayItem.effective_from)).all()
        assert items[0].effective_to == date(2026, 10, 14) and items[1].effective_to is None
    r = ca.post(url, data={"which": "item", "item-component_id": comp, "item-value": "900",
                           "item-effective_from": "2026-10-01", "item-note": ""}, follow_redirects=True)
    assert b"already an item for this component" in r.data
    r = ca.post(url, data={"which": "item", "item-component_id": _comp(app, "BONUS"), "item-value": "5",
                           "item-effective_from": "2026-10-01", "item-note": ""}, follow_redirects=True)
    assert b"Not a valid choice" in r.data  # overtime/bonus are never recurring
    sep, octo = create_run(ca, month=9), create_run(ca, month=10)
    ca.post(f"/app/payroll/runs/{sep}/calculate")
    ca.post(f"/app/payroll/runs/{octo}/calculate")
    assert _line(app, sep, pay["ama"]).d("taxable_allowances") == D("800.00")
    assert _line(app, octo, pay["ama"]).d("taxable_allowances") == D("1000.00")
    # Tier 3 as % of basic and tax settings
    ca.post(url, data={"which": "item", "item-component_id": _comp(app, "TIER3_EE"), "item-value": "5",
                       "item-effective_from": "2026-01-01", "item-note": ""})
    r = ca.post(url, data={"which": "tax", "tax-tax_resident": "y", "tax-annual_tax_relief": "1200",
                           "tax-payment_method": "bank", "tax-mobile_money_network": "",
                           "tax-mobile_money_number": ""}, follow_redirects=True)
    assert b"Tax and payment settings saved" in r.data and b"Monthly estimate" in r.data
    ca.post(f"/app/payroll/runs/{octo}/calculate")
    line = _line(app, octo, pay["ama"])
    assert line.d("pension_employee") == D("250.00") and line.d("relief") == D("100.00")
    assert line.d("chargeable_income") == D("5000") + D("1000") - D("275") - D("250") - D("100")


def test_bonus_concession_carries_across_months(app, pay):
    ca, c_fin = pay["client_a"], pay["c_fin"]
    nums = pay["num"]
    for month, amount in ((9, "8000"), (10, "2000")):
        run_id = create_run(ca, month=month)
        csv_text = f"{nums[pay['ama']]},BONUS,{amount}\n"
        ca.post(f"/app/payroll/runs/{run_id}/inputs/import",
                data={"file": (io.BytesIO(csv_text.encode()), "b.csv")})
        ca.post(f"/app/payroll/runs/{run_id}/calculate")
        ca.post(f"/app/payroll/runs/{run_id}/submit")
        c_fin.post(f"/app/payroll/runs/{run_id}/approve")
        if month == 9:
            sep = _line(app, run_id, pay["ama"])
            assert sep.d("bonus_concession") == D("8000") and sep.d("bonus_excess") == 0  # cap 9,000
    octo = _line(app, run_id, pay["ama"])
    assert octo.d("bonus_concession") == D("1000.00") and octo.d("bonus_excess") == D("1000.00")


def test_negative_net_and_missing_salary(app, pay):
    ca = pay["client_a"]
    nosal = add_employee(app, ca, first_name="No", last_name="Salary", hire_date="2020-01-06")
    run_id = create_run(ca)
    ca.post(f"/app/payroll/runs/{run_id}/inputs", data={"employee_id": pay["kojo"],
            "component_id": _comp(app, "LOAN"), "amount": "5000", "note": ""})
    r = ca.post(f"/app/payroll/runs/{run_id}/calculate", follow_redirects=True)
    assert b"Calculated 1 payslip(s)" in r.data
    assert _line(app, run_id, nosal).status == "error"
    assert _line(app, run_id, pay["kojo"]).status == "error"
    r = ca.post(f"/app/payroll/runs/{run_id}/submit", follow_redirects=True)
    assert b"negative net pay" in r.data
    page = ca.get(f"/app/payroll/runs/{run_id}?show=error").get_data(as_text=True)
    assert "No basic salary recorded" in page and "Deductions exceed pay" in page


def test_rules_must_exist_for_period(app, pay):
    r = pay["client_a"].post("/app/payroll/", data={"month": "12", "year": "2025", "pay_date": "", "notes": ""})
    assert b"available for periods from January 2026" in r.data


# ---------------------------------------------------------------- access
def test_plan_gate(app, two_tenants):
    ca = two_tenants["client_a"]
    r = ca.get("/app/payroll/")
    assert r.status_code == 402 and b"Professional plan" in r.data
    assert b"Payroll runs" not in ca.get("/app/").data
    _org(app, two_tenants["org_a"], "business")
    assert ca.get("/app/payroll/").status_code == 200
    assert b"Payroll runs" in ca.get("/app/").data


def test_permissions(app, pay):
    ca, c_ama = pay["client_a"], pay["c_ama"]
    run_id = create_run(ca)
    ca.post(f"/app/payroll/runs/{run_id}/calculate")
    for url in ("/app/payroll/", f"/app/payroll/runs/{run_id}", "/app/payroll/components", "/app/payroll/people",
                f"/app/payroll/runs/{run_id}/reports/register.csv"):
        assert c_ama.get(url).status_code == 403, url
    line = _line(app, run_id, pay["ama"])
    assert c_ama.get(f"/app/payroll/payslips/{line.id}").status_code == 404  # not approved yet
    assert c_ama.post(f"/app/payroll/runs/{run_id}/calculate").status_code == 403
    add_member(app, pay["org_a"], "audit@alpha.example.com", "auditor")
    c_aud = member_client(app, "audit@alpha.example.com")
    assert c_aud.get(f"/app/payroll/runs/{run_id}").status_code == 200
    assert c_aud.get(f"/app/payroll/runs/{run_id}/reports/paye.csv").status_code == 200
    assert c_aud.get("/app/payroll/rules").status_code == 200
    assert c_aud.post(f"/app/payroll/runs/{run_id}/calculate").status_code == 403
    assert c_aud.get(f"/app/payroll/people/{pay['ama']}").status_code == 403
    add_member(app, pay["org_a"], "hro@alpha.example.com", "hr_officer")
    assert member_client(app, "hro@alpha.example.com").get("/app/payroll/").status_code == 403


def test_payroll_tenant_isolation(app, pay):
    ca, cb = pay["client_a"], pay["client_b"]
    _org(app, pay["org_b"])
    run_id = create_run(ca)
    ca.post(f"/app/payroll/runs/{run_id}/calculate")
    line = _line(app, run_id, pay["ama"])
    comp = _comp(app, "TRANSPORT")
    for url in (f"/app/payroll/runs/{run_id}", f"/app/payroll/payslips/{line.id}",
                f"/app/payroll/runs/{run_id}/reports/bank.csv", f"/app/payroll/people/{pay['ama']}",
                f"/app/payroll/components/{comp}/edit", f"/app/payroll/runs/{run_id}/inputs"):
        assert cb.get(url).status_code == 404, url
    assert cb.post(f"/app/payroll/runs/{run_id}/calculate").status_code == 404
    assert cb.post(f"/app/payroll/runs/{run_id}/delete").status_code == 404
    # B's run for the same month is independent and contains none of A's staff
    b_run = create_run(cb)
    cb.post(f"/app/payroll/runs/{b_run}/calculate")
    assert _run(app, b_run).employee_count == 0
    page = cb.get(f"/app/payroll/runs/{b_run}").get_data(as_text=True)
    assert "Mensah" not in page


def test_pay_figures_encrypted_at_rest(app, pay):
    ca = pay["client_a"]
    ca.post(f"/app/payroll/people/{pay['ama']}", data={
        "which": "item", "item-component_id": _comp(app, "HOUSING"), "item-value": "777.77",
        "item-effective_from": "2026-01-01", "item-note": ""})
    run_id = create_run(ca)
    ca.post(f"/app/payroll/runs/{run_id}/calculate")
    with app.app_context():
        raw_fig = db.session.execute(text("SELECT figures FROM payroll_lines")).scalars().all()
        raw_tot = db.session.execute(text("SELECT totals FROM payroll_runs")).scalar()
        raw_item = db.session.execute(text("SELECT value FROM employee_pay_items")).scalar()
        raw_acct = db.session.execute(text("SELECT account_number FROM payroll_lines")).scalars().all()
    assert all("net_pay" not in f and "5000" not in f for f in raw_fig)
    assert "gross" not in raw_tot and "777.77" not in raw_item
    assert all(a is None or "1234567890" not in a for a in raw_acct)


def test_pages_render(app, pay):
    ca = pay["client_a"]
    run_id = create_run(ca)
    ca.post(f"/app/payroll/runs/{run_id}/calculate")
    line = _line(app, run_id, pay["ama"])
    for url in ("/app/payroll/", f"/app/payroll/runs/{run_id}", f"/app/payroll/runs/{run_id}/inputs",
                f"/app/payroll/payslips/{line.id}", "/app/payroll/components", "/app/payroll/components/new",
                f"/app/payroll/components/{_comp(app, 'BONUS')}/edit", "/app/payroll/people",
                f"/app/payroll/people/{pay['ama']}", "/app/payroll/settings", "/app/payroll/rules",
                "/app/payroll/me", "/app/", f"/app/employees/{pay['ama']}", "/app/payroll/inputs-template.csv"):
        r = ca.get(url)
        assert r.status_code == 200, url
    rules = ca.get("/app/payroll/rules").get_data(as_text=True)
    assert "GH-2026.2" in rules and "Act 1178" in rules and "In force today" in rules
    # component validation
    r = ca.post("/app/payroll/components/new", data={"name": "Odd", "code": "ODD", "kind": "deduction",
                                                    "special": "bonus", "calc": "fixed", "sort_order": "1"})
    assert b"must be earnings" in r.data
    r = ca.post("/app/payroll/components/new", data={"name": "Dup", "code": "bonus", "kind": "earning",
                                                    "special": "", "calc": "fixed", "sort_order": "1"})
    assert b"already used" in r.data
