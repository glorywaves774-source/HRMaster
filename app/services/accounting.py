"""Accounting exports (Stage 20).

* **Payroll journal** — one balanced journal per approved payroll run, posted on the pay date:

  ====================================  ======  ==========================================
  Line                                  Side    Amount
  ====================================  ======  ==========================================
  Salaries and wages expense            Debit   gross pay (split by department if chosen)
  Employer SSNIT expense (13%)          Debit   employer SSNIT (split by department)
  Employer Tier 3 expense               Debit   employer provident fund (split by department)
  PAYE payable — GRA                    Credit  PAYE + overtime tax + bonus tax
  SSNIT Tier 1 payable (13.5%)          Credit  tier 1 (employee 5.5% + employer 13% less tier 2)
  Tier 2 payable (5%)                   Credit  tier 2
  Tier 3 payable                        Credit  employee + employer provident fund
  Other deductions payable              Credit  loans, welfare, union dues, …
  Net salaries payable                  Credit  net pay
  ====================================  ======  ==========================================

  Figures come from the payslips themselves (not the stored run totals), so a department split always adds up.
  The journal is refused if debits and credits differ — it would be rejected by the accounting system anyway.

* **Formats** — generic CSV (account code *and* name), Xero manual journal import (positive = debit, negative =
  credit, ``dd/mm/yyyy``, tracking category for departments) and QuickBooks Online journal entry import (account
  *names*, Debits/Credits columns, Class for departments).

* **Invoices** — the workspace can export its HRMaster+ invoices (to record them as supplier bills), and platform
  finance can export all invoices with VAT, NHIL and GETFund for the VAT return.
"""
import csv
import io
from collections import OrderedDict
from decimal import Decimal

from sqlalchemy import select

from app.extensions import db
from app.models import AccountingSettings, Invoice, Payment
from app.models.integrations import JOURNAL_FORMATS
from app.services import audit

ZERO = Decimal("0")
FORMAT_LABELS = {"generic": "Generic CSV (code and name)", "xero": "Xero — manual journal import",
                 "quickbooks": "QuickBooks Online — journal entry import"}

# key, default code, default name, side, figures, split by department
LINES = (
    ("salaries_expense", "6000", "Salaries and wages", "debit", ("gross",), True),
    ("employer_ssnit_expense", "6010", "Employer SSNIT contribution", "debit", ("ssnit_employer",), True),
    ("employer_pension_expense", "6020", "Employer provident fund (Tier 3)", "debit", ("pension_employer",), True),
    ("paye_payable", "2200", "PAYE payable — GRA", "credit", ("paye", "overtime_tax", "bonus_tax"), False),
    ("tier1_payable", "2210", "SSNIT Tier 1 payable", "credit", ("tier1",), False),
    ("tier2_payable", "2220", "Tier 2 pension payable", "credit", ("tier2",), False),
    ("tier3_payable", "2230", "Tier 3 provident fund payable", "credit", ("pension_employee", "pension_employer"),
     False),
    ("other_deductions_payable", "2240", "Other payroll deductions payable", "credit", ("other_deductions",), False),
    ("net_pay_payable", "2100", "Net salaries payable", "credit", ("net_pay",), False),
)
LINE_KEYS = tuple(k for k, *_ in LINES)


class AccountingError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def settings_for(org):
    s = db.session.scalar(select(AccountingSettings))
    if s is None:
        s = AccountingSettings(organization_id=org.id, journal_format="generic", accounts={},
                               split_by_department=False, tracking_name="Department", xero_tax_rate="Tax Exempt",
                               narration="Payroll {period}")
        db.session.add(s)
        db.session.flush()
    return s


def account(settings, key):
    default = next(line for line in LINES if line[0] == key)
    saved = (settings.accounts or {}).get(key) or {}
    return (saved.get("code") or default[1]), (saved.get("name") or default[2])


def save_settings(actor, s, *, journal_format, accounts, split_by_department, tracking_name, xero_tax_rate, narration):
    if journal_format not in JOURNAL_FORMATS:
        raise AccountingError("Choose an export format.", "journal_format")
    clean = {}
    for key in LINE_KEYS:
        a = accounts.get(key) or {}
        code, name = (a.get("code") or "").strip()[:20], (a.get("name") or "").strip()[:120]
        if len(code or account(s, key)[0]) > 10 and journal_format == "xero":
            raise AccountingError("Xero account codes are at most 10 characters.", f"{key}_code")
        clean[key] = {"code": code, "name": name}
    narration = (narration or "").strip()[:120] or "Payroll {period}"
    try:
        narration.format(period="October 2026")
    except (KeyError, IndexError, ValueError):
        raise AccountingError("Use {period} for the month, and no other braces.", "narration") from None
    s.journal_format, s.accounts, s.split_by_department = journal_format, clean, bool(split_by_department)
    s.tracking_name = (tracking_name or "Department").strip()[:40] or "Department"
    s.xero_tax_rate = (xero_tax_rate or "Tax Exempt").strip()[:40] or "Tax Exempt"
    s.narration = narration
    audit.record("accounting.settings_saved", target_type="AccountingSettings", target_id=s.id,
                 target_label="Accounting export settings",
                 details={"format": journal_format, "split_by_department": s.split_by_department})
    db.session.commit()


# ---------------------------------------------------------------- payroll journal
def journal(run, settings):
    """Return {"date", "reference", "narration", "lines": [...], "debits", "credits"} for an approved run."""
    if run.status != "approved":
        raise AccountingError("Only approved payroll runs can be exported to accounting.")
    payslips = [p for p in run.lines if p.status != "error"]
    if not payslips:
        raise AccountingError("This run has no payslips to post.")
    lines = []
    for key, _c, _n, side, figs, splittable in LINES:
        code, name = account(settings, key)
        groups = OrderedDict()
        for p in payslips:
            dept = (p.department_name or "Unassigned") if (splittable and settings.split_by_department) else None
            groups[dept] = groups.get(dept, ZERO) + sum((p.d(f) for f in figs), ZERO)
        for dept, amount in sorted(groups.items(), key=lambda kv: (kv[0] is None, kv[0] or "")):
            if amount == ZERO:
                continue
            if amount < ZERO:   # e.g. a negative adjustment: post on the other side
                side_now, amount = ("credit" if side == "debit" else "debit"), -amount
            else:
                side_now = side
            lines.append({"key": key, "account_code": code, "account_name": name, "department": dept,
                          "description": f"{name} — {run.label}" + (f" — {dept}" if dept else ""),
                          "debit": amount if side_now == "debit" else ZERO,
                          "credit": amount if side_now == "credit" else ZERO})
    debits = sum((ln["debit"] for ln in lines), ZERO)
    credits = sum((ln["credit"] for ln in lines), ZERO)
    if debits != credits:
        raise AccountingError(f"The journal does not balance (debits {debits}, credits {credits}). "
                              "Recalculate the run or contact support.")
    return {"date": run.pay_date, "reference": f"PAY-{run.year}-{run.month:02d}",
            "narration": settings.narration.format(period=run.label), "lines": lines,
            "debits": debits, "credits": credits, "format": settings.journal_format}


def _csv_safe(v):
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") and not _is_amount(s) else s


def _is_amount(s):
    try:
        Decimal(s)
        return True
    except ArithmeticError:
        return False


def journal_csv(run, settings, fmt=None):
    fmt = fmt or settings.journal_format
    if fmt not in JOURNAL_FORMATS:
        raise AccountingError("Unknown export format.")
    j = journal(run, settings)
    buf = io.StringIO()
    w = csv.writer(buf)
    d = j["date"].strftime("%d/%m/%Y")
    if fmt == "xero":
        w.writerow(["*Narration", "*Date", "Description", "*AccountCode", "*TaxRate", "*Amount", "TrackingName1",
                    "TrackingOption1"])
        for ln in j["lines"]:
            amount = ln["debit"] if ln["debit"] else -ln["credit"]
            w.writerow([_csv_safe(j["narration"]), d, _csv_safe(ln["description"]), _csv_safe(ln["account_code"]),
                        _csv_safe(settings.xero_tax_rate), str(amount),
                        _csv_safe(settings.tracking_name) if ln["department"] else "",
                        _csv_safe(ln["department"] or "")])
    elif fmt == "quickbooks":
        w.writerow(["Journal No", "Journal Date", "Account Name", "Debits", "Credits", "Description", "Class"])
        for ln in j["lines"]:
            w.writerow([j["reference"], d, _csv_safe(ln["account_name"]), str(ln["debit"]) if ln["debit"] else "",
                        str(ln["credit"]) if ln["credit"] else "", _csv_safe(ln["description"]),
                        _csv_safe(ln["department"] or "")])
    else:
        w.writerow(["Journal date", "Reference", "Narration", "Account code", "Account name", "Department",
                    "Description", "Debit", "Credit"])
        for ln in j["lines"]:
            w.writerow([j["date"].isoformat(), j["reference"], _csv_safe(j["narration"]), _csv_safe(ln["account_code"]),
                        _csv_safe(ln["account_name"]), _csv_safe(ln["department"] or ""), _csv_safe(ln["description"]),
                        str(ln["debit"]) if ln["debit"] else "", str(ln["credit"]) if ln["credit"] else ""])
        w.writerow(["", "", "", "", "TOTAL", "", "", str(j["debits"]), str(j["credits"])])
    audit.record("accounting.journal_exported", target=run, target_label=run.label,
                 details={"format": fmt, "lines": len(j["lines"]), "total": str(j["debits"])}, commit=True)
    return buf.getvalue(), f"payroll-journal-{run.year}-{run.month:02d}-{fmt}.csv"


def journal_json(run, settings):
    j = journal(run, settings)
    return {"date": j["date"].isoformat(), "reference": j["reference"], "narration": j["narration"],
            "total_debits": str(j["debits"]), "total_credits": str(j["credits"]),
            "lines": [{"account_code": ln["account_code"], "account_name": ln["account_name"],
                       "line": ln["key"], "department": ln["department"], "description": ln["description"],
                       "debit": str(ln["debit"]), "credit": str(ln["credit"])} for ln in j["lines"]]}


# ---------------------------------------------------------------- invoices
INVOICE_HEAD = ["Invoice number", "Issue date", "Due date", "Period start", "Period end", "Description",
                "Subtotal", "VAT 15%", "NHIL 2.5%", "GETFund 2.5%", "Total", "Currency", "Status", "Paid on",
                "Payment reference"]


def _paid_ref(inv):
    p = db.session.scalar(select(Payment).where(Payment.invoice_id == inv.id, Payment.status == "success")
                          .order_by(Payment.paid_at.desc()).execution_options(skip_tenant_filter=True))
    return p.reference if p else ""


def invoices_csv(invoices, *, platform=False):
    buf = io.StringIO()
    w = csv.writer(buf)
    head = list(INVOICE_HEAD)
    if platform:
        head[5:5] = ["Customer", "Customer TIN"]
    else:
        head[5:5] = ["Supplier", "Supplier TIN"]
    w.writerow(head)
    totals = [ZERO] * 5
    for inv in invoices:
        party = inv.bill_to if platform else inv.seller
        desc = "; ".join(ln.get("description", "") for ln in (inv.lines or []))
        amounts = [inv.subtotal, inv.vat, inv.nhil, inv.getfund, inv.total]
        if inv.status != "void":
            totals = [a + (b or ZERO) for a, b in zip(totals, amounts)]
        w.writerow([inv.number, inv.issue_date.isoformat(), inv.due_date.isoformat(), inv.period_start.isoformat(),
                    inv.period_end.isoformat(), _csv_safe((party or {}).get("name", "")),
                    _csv_safe((party or {}).get("tin", "")), _csv_safe(desc)]
                   + [str(a) for a in amounts]
                   + [inv.currency, inv.status, inv.paid_at.date().isoformat() if inv.paid_at else "",
                      _paid_ref(inv) if inv.status == "paid" else ""])
    w.writerow(["TOTAL (excluding void)", "", "", "", "", "", "", ""] + [str(t) for t in totals] + ["", "", "", ""])
    return buf.getvalue()


def invoice_query(start=None, end=None, platform=False):
    stmt = select(Invoice).order_by(Invoice.issue_date, Invoice.number)
    if start:
        stmt = stmt.where(Invoice.issue_date >= start)
    if end:
        stmt = stmt.where(Invoice.issue_date <= end)
    if platform:
        stmt = stmt.execution_options(skip_tenant_filter=True)
    return list(db.session.scalars(stmt))
