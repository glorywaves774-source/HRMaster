"""JSON shapes shared by the REST API and webhooks. Dates are ISO 8601; money is a decimal string."""
from datetime import date, datetime, timezone

from app.services.employees import mask

PUBLIC_EMPLOYEE_FIELDS = (
    "employee_number", "title", "first_name", "middle_name", "last_name", "gender", "email", "phone",
    "employment_type", "employment_status", "hire_date", "probation_end_date", "exit_date", "biometric_id",
)
PERSONAL_FIELDS = ("date_of_birth", "marital_status", "nationality", "alt_phone", "residential_address",
                   "digital_address", "emergency_contact_name", "emergency_contact_relationship",
                   "emergency_contact_phone")
SENSITIVE_FIELDS = ("ghana_card_number", "ssnit_number", "tin", "bank_name", "bank_branch", "bank_account_number",
                    "basic_salary", "salary_currency")


def iso(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(v, date):
        return v.isoformat()
    return v


def ref(obj, *fields):
    if obj is None:
        return None
    return {f: getattr(obj, f) for f in ("id",) + fields}


def employee_summary(emp):
    """Small, non-sensitive shape (webhooks and nested references)."""
    return {
        "id": emp.id, "employee_number": emp.employee_number, "first_name": emp.first_name,
        "middle_name": emp.middle_name, "last_name": emp.last_name, "email": emp.email,
        "department": ref(emp.department, "name"), "position": ref(emp.position, "title"),
        "employment_type": emp.employment_type, "employment_status": emp.employment_status,
        "hire_date": iso(emp.hire_date), "exit_date": iso(emp.exit_date),
    }


def employee(emp, *, personal=True, sensitive=False):
    out = {"id": emp.id, **{f: iso(getattr(emp, f)) for f in PUBLIC_EMPLOYEE_FIELDS}}
    out["department"] = ref(emp.department, "name", "code")
    out["position"] = ref(emp.position, "title")
    out["supervisor"] = ({"id": emp.supervisor.id, "employee_number": emp.supervisor.employee_number,
                          "name": emp.supervisor.full_name} if emp.supervisor else None)
    out["has_user_account"] = emp.user_id is not None
    if personal:
        out.update({f: iso(getattr(emp, f)) for f in PERSONAL_FIELDS})
    if sensitive:
        out["sensitive"] = {f: getattr(emp, f) for f in SENSITIVE_FIELDS}
    else:
        out["sensitive"] = None
    out["created_at"], out["updated_at"] = iso(emp.created_at), iso(emp.updated_at)
    return out


def department(d):
    return {"id": d.id, "name": d.name, "code": d.code, "parent_id": d.parent_id, "status": d.status,
            "head_employee_id": d.head_employee_id}


def position(p):
    return {"id": p.id, "title": p.title, "department_id": p.department_id, "status": p.status,
            "grade": ref(p.grade, "code", "name") if p.grade else None, "establishment": p.establishment}


def leave_type(t):
    return {"id": t.id, "code": t.code, "name": t.name, "unit": t.unit, "paid": t.paid,
            "annual_entitlement": str(t.annual_entitlement) if t.annual_entitlement is not None else None,
            "status": t.status}


def leave_request(r):
    emp = r.employee
    return {
        "id": r.id,
        "employee": {"id": emp.id, "employee_number": emp.employee_number, "name": emp.full_name} if emp else None,
        "leave_type": {"id": r.leave_type.id, "code": r.leave_type.code, "name": r.leave_type.name}
        if r.leave_type else None,
        "start_date": iso(r.start_date), "end_date": iso(r.end_date), "days": str(r.days), "status": r.status,
        "current_step": r.current_step, "total_steps": r.total_steps,
        "decided_at": iso(r.decided_at), "created_at": iso(getattr(r, "created_at", None)),
    }


def attendance_record(r):
    return {
        "id": r.id, "employee_id": r.employee_id, "work_date": iso(r.work_date),
        "clock_in_at": iso(r.clock_in_at), "clock_out_at": iso(r.clock_out_at), "status": r.status,
        "source": r.source, "is_workday": r.is_workday, "late_minutes": r.late_minutes,
        "early_minutes": r.early_minutes, "break_minutes": r.break_minutes, "worked_minutes": r.worked_minutes,
        "overtime_minutes": r.overtime_minutes,
    }


RUN_TOTAL_KEYS = ("gross", "net_pay", "paye", "total_tax", "ssnit_employee", "ssnit_employer", "tier1", "tier2",
                  "pension_employee", "pension_employer", "other_deductions", "employer_cost")


def payroll_run(run, totals=True):
    out = {"id": run.id, "period": f"{run.year}-{run.month:02d}", "label": run.label, "status": run.status,
           "period_start": iso(run.period_start), "period_end": iso(run.period_end), "pay_date": iso(run.pay_date),
           "employee_count": run.employee_count, "rule_set": run.rule_set_code,
           "approved_at": iso(run.approved_at), "reversed_at": iso(run.reversed_at)}
    if totals:
        out["totals"] = {k: str(run.total(k)) for k in RUN_TOTAL_KEYS}
    return out


LINE_KEYS = ("basic", "taxable_allowances", "non_taxable_allowances", "overtime", "bonus", "gross",
             "ssnit_employee", "pension_employee", "chargeable_income", "paye", "overtime_tax", "bonus_tax",
             "other_deductions", "total_deductions", "net_pay", "ssnit_employer", "pension_employer", "employer_cost")


def payroll_line(line, sensitive=False):
    out = {"id": line.id, "employee_id": line.employee_id, "employee_number": line.employee_number,
           "employee_name": line.employee_name, "department": line.department_name, "position": line.position_title,
           "status": line.status, "payment_method": line.payment_method,
           "figures": {k: str(line.d(k)) for k in LINE_KEYS}}
    if sensitive:
        out["payment"] = {"bank_name": line.bank_name, "bank_branch": line.bank_branch,
                          "account_number": line.account_number, "ssnit_number": line.ssnit_number, "tin": line.tin}
    else:
        out["payment"] = {"bank_name": line.bank_name, "account_number_masked": mask(line.account_number or "")
                          if line.account_number else None}
    return out
