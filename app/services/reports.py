"""Reports & analytics (Stage 16).

Ten standard reports computed from live HR data, each returning a JSON-safe *result*:

    {"key", "title", "period": {"from", "to"}, "filters": [labels], "generated_at",
     "kpis": [{"label", "value", "fmt", "hint"}],
     "charts": [{"id", "kind", "title", "labels", "series": [{"name", "values"}], "fmt", "note"}],
     "tables": [{"title", "columns": [{"key", "label", "fmt"}], "rows": [...], "total": {...}|None}],
     "notes": [str]}

The same result feeds the screen (Chart.js), the print/PDF view, the CSV and Excel exports and frozen
scheduled-report snapshots.

Rules
* **Plan** — analytics is part of Business and Enterprise.
* **Scope** — ``reports.all`` sees the whole organization; anyone else with ``reports.view`` sees only the
  departments they head (including sub-departments). Department filters use each employee's *current*
  department.
* **Small groups** — averages and medians of pay, age and performance ratings are suppressed for groups of
  fewer than ``MIN_GROUP`` people so a figure can never reveal one person's salary, age or rating.
* **Payroll** figures need ``reports.payroll`` and come only from *approved* payroll runs.
* **Employee relations** is deliberately absent: cases are confidential and have their own restricted
  report (Stage 13).
"""
import csv
import io
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.extensions import db
from app.models import (Application, ApplicationEvent, Appraisal, AttendanceRecord, Department, Employee,
                        LeaveAdjustment, LeaveRequest, LeaveType, Offer, PayrollLine, PayrollRun,
                        ReportRecipient, ReportRun, ReportSchedule, TrainingSession, User, Vacancy)
from app.models.employee import CURRENT_STATUSES, EMPLOYMENT_TYPES, EXIT_STATUSES, GENDERS
from app.models.performance import RATING_LABELS
from app.models.recruitment import SOURCES
from app.models.reports import FREQUENCIES, RANGES
from app.models.training import CATEGORIES
from app.services import audit

ANALYTICS_PLANS = ("business", "enterprise")
MIN_GROUP = 3
MAX_SPAN_DAYS = 366 * 3
ATTENDANCE_MAX_DAYS = 92
TOP_N = 12
RETIREMENT_AGE = 60  # Ghana: compulsory retirement age under the National Pensions Act, 2008 (Act 766)
WORKING_DAYS_PER_MONTH = Decimal("21.67")  # 260 working days / 12, used to value leave liability
RUN_RETENTION_DAYS = 400
CSV_DANGEROUS = ("=", "+", "-", "@", "\t", "\r")

PRESETS = [("this_month", "This month"), ("last_month", "Last month"), ("this_quarter", "This quarter"),
           ("last_quarter", "Last quarter"), ("ytd", "Year to date"), ("last_12_months", "Last 12 months"),
           ("last_year", "Last calendar year")]
PRESET_KEYS = {k for k, _ in PRESETS} | {k for k, _ in RANGES}
TYPE_LABELS = dict(EMPLOYMENT_TYPES)
GENDER_LABELS = dict(GENDERS)
SOURCE_LABELS = dict(SOURCES)
CATEGORY_LABELS = dict(CATEGORIES)
GENDER_SLOTS = {"female": 1, "male": 2, "other": 3, "undisclosed": 0}  # colour follows the entity, never the rank
EXIT_KIND = {"resigned": "Voluntary", "retired": "Retirement", "terminated": "Involuntary", "deceased": "Death"}
FUNNEL = [("applied", "Applied"), ("screening", "Screened"), ("interview", "Interviewed"), ("offer", "Offered"),
          ("hired", "Hired")]
FUNNEL_INDEX = {k: i for i, (k, _) in enumerate(FUNNEL)}


def plan_allows(org):
    return org is not None and org.plan in ANALYTICS_PLANS


# ======================================================================== dates & filters
def _month_start(d):
    return d.replace(day=1)


def _month_end(d):
    nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return nxt - timedelta(days=1)


def _add_months(d, n):
    m = d.month - 1 + n
    return date(d.year + m // 12, m % 12 + 1, 1)


def _quarter_start(d):
    return date(d.year, 3 * ((d.month - 1) // 3) + 1, 1)


def range_dates(key, today):
    """(from, to) for a preset, relative to ``today``."""
    if key == "this_month":
        return _month_start(today), today
    if key == "last_month":
        end = _month_start(today) - timedelta(days=1)
        return _month_start(end), end
    if key == "this_quarter":
        return _quarter_start(today), today
    if key == "last_quarter":
        end = _quarter_start(today) - timedelta(days=1)
        return _quarter_start(end), end
    if key == "ytd":
        return date(today.year, 1, 1), today
    if key == "last_year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    if key == "last_week":
        monday = today - timedelta(days=today.weekday())
        return monday - timedelta(days=7), monday - timedelta(days=1)
    # last_12_months (default): the 12 whole months ending last month, plus nothing of this month
    end = _month_start(today) - timedelta(days=1)
    return _add_months(_month_start(end), -11), end


def months_between(d_from, d_to):
    out, cur = [], _month_start(d_from)
    while cur <= d_to:
        out.append(cur)
        cur = _add_months(cur, 1)
    return out


def _parse_date(v):
    try:
        return date.fromisoformat(v) if v else None
    except (TypeError, ValueError):
        return None


@dataclass
class Filters:
    date_from: date
    date_to: date
    preset: str | None = None
    department_id: int | None = None
    employment_type: str | None = None
    errors: list = field(default_factory=list)

    @property
    def days(self):
        return (self.date_to - self.date_from).days + 1

    def query_args(self):
        args = {"from": self.date_from.isoformat(), "to": self.date_to.isoformat()}
        if self.preset:
            args = {"range": self.preset}
        if self.department_id:
            args["department"] = self.department_id
        if self.employment_type:
            args["type"] = self.employment_type
        return args

    def as_json(self):
        return {"from": self.date_from.isoformat(), "to": self.date_to.isoformat(), "preset": self.preset,
                "department_id": self.department_id, "employment_type": self.employment_type}


def parse_filters(args, today=None, default="last_12_months"):
    """Read filters from query args; invalid input falls back to the default with an error message."""
    today = today or date.today()
    errors = []
    preset = args.get("range") or None
    d_from, d_to = _parse_date(args.get("from")), _parse_date(args.get("to"))
    if preset and preset in PRESET_KEYS:
        d_from, d_to = range_dates(preset, today)
    elif d_from and d_to:
        preset = None
        if d_from > d_to:
            errors.append("The start date must be on or before the end date.")
            d_from, d_to = d_to, d_from
        if (d_to - d_from).days > MAX_SPAN_DAYS:
            errors.append("Reports cover at most three years; the start date was moved forward.")
            d_from = d_to - timedelta(days=MAX_SPAN_DAYS)
    else:
        if args.get("from") or args.get("to") or (preset and preset not in PRESET_KEYS):
            errors.append("That date range was not recognised; showing the last 12 months.")
        preset = default
        d_from, d_to = range_dates(default, today)
    dept = args.get("department")
    try:
        dept = int(dept) if dept else None
    except (TypeError, ValueError):
        dept = None
    etype = args.get("type") or None
    if etype and etype not in TYPE_LABELS:
        etype = None
    return Filters(d_from, d_to, preset, dept, etype, errors)


# ======================================================================== scope
@dataclass
class Scope:
    everything: bool
    department_ids: set

    @property
    def empty(self):
        return not self.everything and not self.department_ids


def scope_for(user):
    if user.has_permission("reports.all"):
        return Scope(True, set())
    from app.services.structure import headed_department_ids
    return Scope(False, set(headed_department_ids(user)))


def departments_for(user):
    """Departments the user may filter by."""
    sc = scope_for(user)
    stmt = select(Department).order_by(Department.name)
    depts = list(db.session.scalars(stmt))
    return depts if sc.everything else [d for d in depts if d.id in sc.department_ids]


def _dept_ids(user, f):
    """Department ids to include, or None for "all" (no department restriction)."""
    from app.services.structure import descendant_ids
    sc = scope_for(user)
    if f.department_id:
        wanted = descendant_ids([f.department_id])
        return wanted if sc.everything else wanted & sc.department_ids
    return None if sc.everything else set(sc.department_ids)


def employees(user, f):
    """Every employee (current and former) inside the user's scope and the filters."""
    stmt = select(Employee)
    ids = _dept_ids(user, f)
    if ids is not None:
        if not ids:
            return []
        stmt = stmt.where(Employee.department_id.in_(ids))
    if f.employment_type:
        stmt = stmt.where(Employee.employment_type == f.employment_type)
    return list(db.session.scalars(stmt.order_by(Employee.first_name, Employee.last_name)))


def employed_on(e, d):
    if e.hire_date is None or e.hire_date > d:
        return False
    if e.exit_date is not None:
        return e.exit_date >= d
    return e.employment_status in CURRENT_STATUSES


def exited_in(e, d_from, d_to):
    return e.exit_date is not None and d_from <= e.exit_date <= d_to and e.employment_status in EXIT_STATUSES


def _dept_name(e):
    return e.department.name if e.department else "No department"


def _years(d_from, d_to):
    return (d_to - d_from).days / 365.25


def _r(x, nd=1):
    return None if x is None else round(float(x), nd)


def _pct(num, den, nd=1):
    return None if not den else round(100.0 * float(num) / float(den), nd)


def _money(x):
    return round(float(x or 0), 2)


def _avg(values, nd=1, min_group=1):
    vals = [float(v) for v in values if v is not None]
    if len(vals) < max(1, min_group):
        return None
    return round(sum(vals) / len(vals), nd)


def _median(values, nd=2, min_group=1):
    vals = [float(v) for v in values if v is not None]
    if len(vals) < max(1, min_group):
        return None
    return round(statistics.median(vals), nd)


def _top(counter_items, n=TOP_N, other="Other"):
    """Sort (label, value) pairs by value and fold the tail into ``other``."""
    items = sorted(counter_items, key=lambda kv: (-kv[1], kv[0]))
    if len(items) <= n:
        return items
    head, tail = items[:n - 1], items[n - 1:]
    return head + [(other, sum(v for _, v in tail))]


# ======================================================================== result builder
class Result:
    def __init__(self, key, title, f, user):
        self.d = {"key": key, "title": title,
                  "period": {"from": f.date_from.isoformat(), "to": f.date_to.isoformat()},
                  "filters": filter_labels(user, f), "generated_at": datetime.now(timezone.utc).isoformat(),
                  "kpis": [], "charts": [], "tables": [], "notes": []}

    def kpi(self, label, value, fmt="int", hint=None):
        self.d["kpis"].append({"label": label, "value": value, "fmt": fmt, "hint": hint})

    def chart(self, cid, kind, title, labels, series, fmt="int", note=None, horizontal=False, stacked=False,
              ordinal=False):
        self.d["charts"].append({"id": cid, "kind": kind, "title": title, "labels": list(labels),
                                 "series": series, "fmt": fmt, "note": note, "horizontal": horizontal,
                                 "stacked": stacked, "ordinal": ordinal})

    def table(self, title, columns, rows, total=None, note=None):
        self.d["tables"].append({"title": title, "columns": [{"key": k, "label": lb, "fmt": ft}
                                                             for k, lb, ft in columns],
                                 "rows": rows, "total": total, "note": note})

    def note(self, text):
        self.d["notes"].append(text)

    def out(self):
        return self.d


def filter_labels(user, f):
    out = [f"{f.date_from.strftime('%d %b %Y')} – {f.date_to.strftime('%d %b %Y')}"]
    sc = scope_for(user)
    if f.department_id:
        d = db.session.get(Department, f.department_id)
        out.append(f"Department: {d.name if d else 'unknown'} (incl. sub-departments)")
    elif not sc.everything:
        out.append("Your departments")
    else:
        out.append("All departments")
    if f.employment_type:
        out.append(f"Type: {TYPE_LABELS[f.employment_type]}")
    return out


# ======================================================================== reports
def r_headcount(user, f, org):
    res = Result("headcount", "Headcount", f, user)
    emps = employees(user, f)
    start_day = f.date_from - timedelta(days=1)
    at_start = [e for e in emps if employed_on(e, start_day)]
    at_end = [e for e in emps if employed_on(e, f.date_to)]
    joiners = [e for e in emps if e.hire_date and f.date_from <= e.hire_date <= f.date_to]
    leavers = [e for e in emps if exited_in(e, f.date_from, f.date_to)]
    avg_hc = (len(at_start) + len(at_end)) / 2
    res.kpi("Headcount at period end", len(at_end), hint=f"{len(at_end) - len(at_start):+d} since period start")
    res.kpi("Joiners", len(joiners))
    res.kpi("Leavers", len(leavers))
    res.kpi("Turnover rate", _pct(len(leavers), avg_hc), "pct", "Leavers ÷ average headcount")

    trend_months = [_add_months(_month_start(f.date_to), -i) for i in range(11, -1, -1)]
    labels, values = [], []
    for m in trend_months:
        point = min(_month_end(m), f.date_to)
        labels.append(m.strftime("%b %Y"))
        values.append(sum(1 for e in emps if employed_on(e, point)))
    res.chart("trend", "line", "Month-end headcount, last 12 months", labels,
              [{"name": "Headcount", "values": values}])

    by_dept = Counter(_dept_name(e) for e in at_end)
    items = _top(by_dept.items())
    res.chart("by_department", "bar", "Headcount by department", [k for k, _ in items],
              [{"name": "Employees", "values": [v for _, v in items]}], horizontal=True)
    by_type = Counter(e.label("employment_type") for e in at_end)
    items = sorted(by_type.items(), key=lambda kv: -kv[1])
    res.chart("by_type", "bar", "Headcount by employment type", [k for k, _ in items],
              [{"name": "Employees", "values": [v for _, v in items]}], horizontal=True)

    rows = []
    for name in sorted({_dept_name(e) for e in at_start + at_end + joiners + leavers}):
        s = sum(1 for e in at_start if _dept_name(e) == name)
        en = sum(1 for e in at_end if _dept_name(e) == name)
        rows.append({"department": name, "start": s,
                     "joiners": sum(1 for e in joiners if _dept_name(e) == name),
                     "leavers": sum(1 for e in leavers if _dept_name(e) == name), "end": en, "change": en - s})
    res.table("Movement by department", [("department", "Department", "text"), ("start", "At start", "int"),
                                         ("joiners", "Joiners", "int"), ("leavers", "Leavers", "int"),
                                         ("end", "At end", "int"), ("change", "Change", "delta")], rows,
              total={"department": "Total", "start": len(at_start), "joiners": len(joiners),
                     "leavers": len(leavers), "end": len(at_end), "change": len(at_end) - len(at_start)})
    res.note("Departments are each employee's current department; earlier transfers are not re-attributed.")
    return res.out()


def r_turnover(user, f, org):
    res = Result("turnover", "Turnover & exits", f, user)
    emps = employees(user, f)
    start_day = f.date_from - timedelta(days=1)
    at_start = sum(1 for e in emps if employed_on(e, start_day))
    at_end = sum(1 for e in emps if employed_on(e, f.date_to))
    leavers = [e for e in emps if exited_in(e, f.date_from, f.date_to)]
    avg_hc = (at_start + at_end) / 2
    rate = _pct(len(leavers), avg_hc)
    annual = None if rate is None else round(rate * 365 / f.days, 1)
    vol = sum(1 for e in leavers if e.employment_status == "resigned")
    early = sum(1 for e in leavers if e.hire_date and (e.exit_date - e.hire_date).days < 365)
    res.kpi("Leavers", len(leavers))
    res.kpi("Turnover rate", rate, "pct", f"Annualised {annual}%" if annual is not None else None)
    res.kpi("Voluntary (resignations)", _pct(vol, len(leavers)), "pct", f"{vol} of {len(leavers)}")
    res.kpi("Left within first year", early, hint="Early attrition")

    months = months_between(f.date_from, f.date_to)
    kinds = ["Voluntary", "Involuntary", "Retirement", "Death"]
    present = [k for k in kinds if any(EXIT_KIND[e.employment_status] == k for e in leavers)] or ["Voluntary"]
    series = []
    for k in present:
        series.append({"name": k, "slot": kinds.index(k) + 1,
                       "values": [sum(1 for e in leavers if EXIT_KIND[e.employment_status] == k
                                      and _month_start(e.exit_date) == m) for m in months]})
    res.chart("by_month", "bar", "Exits by month", [m.strftime("%b %Y") for m in months], series,
              stacked=len(series) > 1)

    rows = []
    for name in sorted({_dept_name(e) for e in emps}):
        ds = sum(1 for e in emps if _dept_name(e) == name and employed_on(e, start_day))
        de = sum(1 for e in emps if _dept_name(e) == name and employed_on(e, f.date_to))
        dl = sum(1 for e in leavers if _dept_name(e) == name)
        if ds == de == dl == 0:
            continue
        rows.append({"department": name, "avg": round((ds + de) / 2, 1), "leavers": dl,
                     "rate": _pct(dl, (ds + de) / 2)})
    chart_rows = [r for r in sorted(rows, key=lambda r: -(r["rate"] or 0)) if r["leavers"]][:TOP_N]
    res.chart("rate_by_department", "bar", "Turnover rate by department", [r["department"] for r in chart_rows],
              [{"name": "Turnover rate", "values": [r["rate"] for r in chart_rows]}], fmt="pct", horizontal=True)
    res.table("Turnover by department", [("department", "Department", "text"), ("avg", "Average headcount", "num"),
                                         ("leavers", "Leavers", "int"), ("rate", "Turnover rate", "pct")], rows)
    leaver_rows = [{"name": e.full_name, "department": _dept_name(e), "type": e.label("employment_status"),
                    "exit_date": e.exit_date.isoformat(),
                    "tenure": _r(_years(e.hire_date, e.exit_date)) if e.hire_date else None,
                    "reason": e.exit_reason or ""} for e in sorted(leavers, key=lambda e: e.exit_date)]
    res.table("Leavers", [("name", "Employee", "text"), ("department", "Department", "text"),
                          ("type", "Exit type", "text"), ("exit_date", "Exit date", "date"),
                          ("tenure", "Years of service", "num"), ("reason", "Reason given", "text")], leaver_rows)
    res.note("Turnover rate = leavers in the period ÷ average of the headcount at the start and end of the period.")
    return res.out()


def r_hires(user, f, org):
    res = Result("hires", "New hires", f, user)
    emps = employees(user, f)
    hires = [e for e in emps if e.hire_date and f.date_from <= e.hire_date <= f.date_to]
    still = sum(1 for e in hires if e.is_current)
    probation = sum(1 for e in hires if e.employment_status == "probation")
    res.kpi("New hires", len(hires))
    res.kpi("Still employed", _pct(still, len(hires)), "pct", f"{still} of {len(hires)}")
    res.kpi("On probation now", probation)
    res.kpi("Permanent hires", _pct(sum(1 for e in hires if e.employment_type == "permanent"), len(hires)), "pct")
    months = months_between(f.date_from, f.date_to)
    res.chart("by_month", "bar", "Hires by month", [m.strftime("%b %Y") for m in months],
              [{"name": "Hires", "values": [sum(1 for e in hires if _month_start(e.hire_date) == m)
                                            for m in months]}])
    items = _top(Counter(_dept_name(e) for e in hires).items())
    res.chart("by_department", "bar", "Hires by department", [k for k, _ in items],
              [{"name": "Hires", "values": [v for _, v in items]}], horizontal=True)
    items = sorted(Counter(e.label("employment_type") for e in hires).items(), key=lambda kv: -kv[1])
    res.chart("by_type", "bar", "Hires by employment type", [k for k, _ in items],
              [{"name": "Hires", "values": [v for _, v in items]}], horizontal=True)
    res.table("New hires", [("name", "Employee", "text"), ("department", "Department", "text"),
                            ("position", "Position", "text"), ("type", "Employment type", "text"),
                            ("hire_date", "Start date", "date"), ("status", "Status now", "text")],
              [{"name": e.full_name, "department": _dept_name(e),
                "position": e.position.title if e.position else "", "type": e.label("employment_type"),
                "hire_date": e.hire_date.isoformat(), "status": e.label("employment_status")}
               for e in sorted(hires, key=lambda e: e.hire_date)])
    return res.out()


AGE_BANDS = [("Under 25", 0, 25), ("25–34", 25, 35), ("35–44", 35, 45), ("45–54", 45, 55), ("55–59", 55, 60),
             ("60 and over", 60, 200)]
TENURE_BANDS = [("Under 1 year", 0, 1), ("1–2 years", 1, 3), ("3–5 years", 3, 6), ("6–10 years", 6, 11),
                ("Over 10 years", 11, 200)]


def _age(e, on):
    dob = e.date_of_birth
    if not dob:
        return None
    return on.year - dob.year - ((on.month, on.day) < (dob.month, dob.day))


def r_demographics(user, f, org):
    res = Result("demographics", "Workforce profile", f, user)
    on = f.date_to
    staff = [e for e in employees(user, f) if employed_on(e, on)]
    ages = [a for a in (_age(e, on) for e in staff) if a is not None]
    tenures = [_years(e.hire_date, on) for e in staff if e.hire_date]
    female = sum(1 for e in staff if e.gender == "female")
    recorded = sum(1 for e in staff if e.gender in ("female", "male", "other"))
    near_retirement = sum(1 for a in ages if RETIREMENT_AGE - 2 <= a < RETIREMENT_AGE)
    res.kpi("Employees", len(staff), hint=f"as at {on.strftime('%d %b %Y')}")
    res.kpi("Women", _pct(female, recorded), "pct", "of employees with gender recorded")
    res.kpi("Average age", _avg(ages, min_group=MIN_GROUP), "num", f"{len(staff) - len(ages)} without date of birth"
            if len(ages) < len(staff) else None)
    res.kpi("Retiring within 2 years", near_retirement, hint=f"aged {RETIREMENT_AGE - 2}–{RETIREMENT_AGE - 1}")

    genders = [g for g, _ in GENDERS if any((e.gender or "undisclosed") == g for e in staff)]
    depts = [k for k, _ in _top(Counter(_dept_name(e) for e in staff).items(), n=TOP_N, other="Other")]
    top_named = set(depts) - {"Other"}

    def bucket(e):
        n = _dept_name(e)
        return n if n in top_named else "Other"
    res.chart("gender_by_department", "bar", "Gender by department", depts,
              [{"name": GENDER_LABELS[g] if g != "undisclosed" else "Not stated", "slot": GENDER_SLOTS[g],
                "values": [sum(1 for e in staff if bucket(e) == d and (e.gender or "undisclosed") == g)
                           for d in depts]} for g in genders], horizontal=True, stacked=True)
    res.chart("age", "bar", "Age profile", [b for b, _, _ in AGE_BANDS] + (["Not recorded"] if len(ages) < len(staff)
                                                                           else []),
              [{"name": "Employees", "values": [sum(1 for a in ages if lo <= a < hi) for _, lo, hi in AGE_BANDS]
                + ([len(staff) - len(ages)] if len(ages) < len(staff) else [])}])
    res.chart("tenure", "bar", "Length of service", [b for b, _, _ in TENURE_BANDS],
              [{"name": "Employees", "values": [sum(1 for t in tenures if lo <= t < hi) for _, lo, hi in TENURE_BANDS]}])
    rows = []
    for name in sorted({_dept_name(e) for e in staff}):
        grp = [e for e in staff if _dept_name(e) == name]
        rec = [e for e in grp if e.gender in ("female", "male", "other")]
        rows.append({"department": name, "employees": len(grp),
                     "women": _pct(sum(1 for e in rec if e.gender == "female"), len(rec)) if len(rec) >= MIN_GROUP
                     else None,
                     "avg_age": _avg([_age(e, on) for e in grp], min_group=MIN_GROUP),
                     "avg_tenure": _avg([_years(e.hire_date, on) for e in grp if e.hire_date], min_group=MIN_GROUP)})
    res.table("By department", [("department", "Department", "text"), ("employees", "Employees", "int"),
                                ("women", "Women", "pct"), ("avg_age", "Average age", "num"),
                                ("avg_tenure", "Average years of service", "num")], rows,
              note=f"Percentages and averages are hidden (—) for groups of fewer than {MIN_GROUP} people.")
    return res.out()


def _overlap_days(req, d_from, d_to):
    """Share of a request's days falling inside the period (pro rata by calendar days)."""
    lo, hi = max(req.start_date, d_from), min(req.end_date, d_to)
    if hi < lo:
        return Decimal(0)
    total = (req.end_date - req.start_date).days + 1
    inside = (hi - lo).days + 1
    if inside >= total:
        return Decimal(req.days)
    return (Decimal(req.days) * inside / total).quantize(Decimal("0.5"))


def _daily_rate(e):
    try:
        return Decimal(str(e.basic_salary)) / WORKING_DAYS_PER_MONTH if e.basic_salary else None
    except Exception:  # noqa: BLE001 - malformed legacy value
        return None


def leave_liability(staff, year, today=None):
    """Outstanding days per employee for balance-tracking leave types in ``year`` (batched queries)."""
    from app.services.leave import entitlement
    types = [t for t in db.session.scalars(select(LeaveType).where(LeaveType.status == "active")) if t.tracks_balance]
    ids = [e.id for e in staff]
    if not ids or not types:
        return {}
    adj = defaultdict(Decimal)
    for a in db.session.scalars(select(LeaveAdjustment).where(LeaveAdjustment.year == year,
                                                              LeaveAdjustment.employee_id.in_(ids))):
        adj[(a.employee_id, a.leave_type_id)] += Decimal(a.days)
    taken = defaultdict(Decimal)
    y0, y1 = date(year, 1, 1), date(year, 12, 31)
    for r in db.session.scalars(select(LeaveRequest).where(
            LeaveRequest.status.in_(("approved",)), LeaveRequest.employee_id.in_(ids),
            LeaveRequest.start_date <= y1, LeaveRequest.end_date >= y0)):
        taken[(r.employee_id, r.leave_type_id)] += _overlap_days(r, y0, y1)
    out = {}
    for e in staff:
        days = Decimal(0)
        for t in types:
            if t.gender != "any" and e.gender != t.gender:
                continue
            left = entitlement(e, t, year, today) + adj[(e.id, t.id)] - taken[(e.id, t.id)]
            if left > 0 and t.paid:
                days += left
        out[e.id] = days
    return out


def r_leave(user, f, org):
    res = Result("leave", "Leave", f, user)
    emps = employees(user, f)
    ids = [e.id for e in emps]
    by_id = {e.id: e for e in emps}
    reqs = list(db.session.scalars(select(LeaveRequest).where(
        LeaveRequest.status == "approved", LeaveRequest.employee_id.in_(ids),
        LeaveRequest.start_date <= f.date_to, LeaveRequest.end_date >= f.date_from))) if ids else []
    pending = len(list(db.session.scalars(select(LeaveRequest.id).where(
        LeaveRequest.status == "pending", LeaveRequest.employee_id.in_(ids))))) if ids else 0
    days = [(r, _overlap_days(r, f.date_from, f.date_to)) for r in reqs]
    total = sum((d for _, d in days), Decimal(0))
    staff_now = [e for e in emps if employed_on(e, f.date_to)]
    avg_staff = max(1, (sum(1 for e in emps if employed_on(e, f.date_from)) + len(staff_now)) / 2)
    sick = sum((d for r, d in days if r.leave_type.code.upper().startswith("SICK")
                or "sick" in r.leave_type.name.lower()), Decimal(0))
    year = f.date_to.year
    liability = leave_liability(staff_now, year, today=min(f.date_to, date.today()))
    liab_days = sum(liability.values(), Decimal(0))
    show_value = user.has_permission("reports.payroll")
    res.kpi("Leave days taken", _r(total), "num")
    res.kpi("Days per employee", _r(float(total) / avg_staff), "num", "Average across the period's headcount")
    res.kpi("Sick leave days", _r(sick), "num")
    res.kpi("Pending requests", pending, hint="Awaiting a decision now")
    res.kpi(f"Outstanding paid leave ({year})", _r(liab_days), "num", "Days still owed — the leave liability")
    if show_value:
        value = sum(((_daily_rate(by_id[i]) or 0) * d for i, d in liability.items()), Decimal(0))
        res.kpi("Leave liability value", _money(value), "money", "At basic salary ÷ 21.67 working days")

    type_totals = Counter()
    for r, d in days:
        type_totals[r.leave_type.name] += float(d)
    # Colour follows the leave type (its place in the configured order), never its rank in this period; only the
    # first six configured types get their own colour and at most four are named — the rest fold into "Other".
    type_order = [t.name for t in db.session.scalars(select(LeaveType).order_by(LeaveType.sort_order, LeaveType.name))]
    ranked = [k for k, _ in sorted(type_totals.items(), key=lambda kv: -kv[1])]
    colourable = [k for k in ranked if k in type_order[:6]]
    types = colourable[:4] + (["Other"] if len(ranked) > len(colourable[:4]) else [])
    named = set(types) - {"Other"}
    months = months_between(f.date_from, f.date_to)
    series = []
    for t in types:
        vals = []
        for m in months:
            me = _month_end(m)
            v = sum(float(_overlap_days(r, max(m, f.date_from), min(me, f.date_to))) for r, _ in days
                    if (r.leave_type.name == t or (t == "Other" and r.leave_type.name not in named)))
            vals.append(round(v, 1))
        slot = 0 if t == "Other" else type_order.index(t) + 1
        series.append({"name": t, "slot": slot, "values": vals})
    res.chart("by_month", "bar", "Leave days taken by month", [m.strftime("%b %Y") for m in months],
              series or [{"name": "Days", "values": [0 for _ in months]}], fmt="num", stacked=len(series) > 1)
    items = sorted(type_totals.items(), key=lambda kv: -kv[1])
    res.chart("by_type", "bar", "Days taken by leave type", [k for k, _ in items],
              [{"name": "Days", "values": [round(v, 1) for _, v in items]}], fmt="num", horizontal=True)
    rows = []
    for name in sorted({_dept_name(e) for e in staff_now} | {_dept_name(by_id[r.employee_id]) for r, _ in days}):
        grp = [e for e in staff_now if _dept_name(e) == name]
        taken = sum((d for r, d in days if _dept_name(by_id[r.employee_id]) == name), Decimal(0))
        owed = sum((liability.get(e.id, Decimal(0)) for e in grp), Decimal(0))
        row = {"department": name, "employees": len(grp), "taken": _r(taken),
               "per_head": _r(float(taken) / len(grp)) if grp else None, "owed": _r(owed)}
        if show_value:
            row["value"] = _money(sum(((_daily_rate(e) or 0) * liability.get(e.id, 0) for e in grp), Decimal(0)))
        rows.append(row)
    cols = [("department", "Department", "text"), ("employees", "Employees", "int"), ("taken", "Days taken", "num"),
            ("per_head", "Days per employee", "num"), ("owed", "Outstanding days", "num")]
    if show_value:
        cols.append(("value", "Liability (GH₵)", "money"))
    res.table("By department", cols, rows)
    res.note("Requests that cross the period boundary are counted pro rata by calendar days.")
    res.note(f"Outstanding leave covers paid leave types that track a balance for {year}: entitlement to date plus "
             "adjustments, minus approved leave.")
    return res.out()


def r_attendance(user, f, org):
    from app.services import attendance as att
    res = Result("attendance", "Attendance & punctuality", f, user)
    d_from = f.date_from
    if f.days > ATTENDANCE_MAX_DAYS:
        d_from = f.date_to - timedelta(days=ATTENDANCE_MAX_DAYS - 1)
        res.note(f"Attendance covers at most {ATTENDANCE_MAX_DAYS} days, so this report shows "
                 f"{d_from.strftime('%d %b %Y')} – {f.date_to.strftime('%d %b %Y')}.")
        res.d["period"]["from"] = d_from.isoformat()
    emps = [e for e in employees(user, f) if e.hire_date and e.hire_date <= f.date_to
            and (e.exit_date is None or e.exit_date >= d_from)]
    summary = att.period_summary(user, org, d_from, f.date_to, employees=emps) if emps else []
    sched = sum(s["scheduled"] for s in summary)
    present = sum(s["present"] for s in summary)
    late = sum(s["late"] for s in summary)
    late_min = sum(s["late_minutes"] for s in summary)
    absent = sum(s["absent"] for s in summary)
    overtime = sum(s["overtime_minutes"] for s in summary)
    res.kpi("Attendance rate", _pct(present, sched), "pct", "Days present ÷ scheduled working days")
    res.kpi("Late arrivals", late, hint=f"Average {round(late_min / late)} min late" if late else None)
    res.kpi("Unexplained absences", absent, hint="Scheduled days with no clock-in, leave or holiday")
    res.kpi("Overtime hours", _r(overtime / 60), "num")
    rows = []
    for name in sorted({_dept_name(s["employee"]) for s in summary}):
        grp = [s for s in summary if _dept_name(s["employee"]) == name]
        sc = sum(s["scheduled"] for s in grp)
        pr = sum(s["present"] for s in grp)
        rows.append({"department": name, "employees": len(grp), "scheduled": sc, "present": pr,
                     "rate": _pct(pr, sc), "late": sum(s["late"] for s in grp),
                     "absent": sum(s["absent"] for s in grp),
                     "overtime": _r(sum(s["overtime_minutes"] for s in grp) / 60)})
    chart_rows = [r for r in rows if r["rate"] is not None][:TOP_N]
    res.chart("rate_by_department", "bar", "Attendance rate by department", [r["department"] for r in chart_rows],
              [{"name": "Attendance rate", "values": [r["rate"] for r in chart_rows]}], fmt="pct", horizontal=True)
    ids = [e.id for e in emps]
    by_wd = Counter()
    if ids:
        for wd in db.session.scalars(select(AttendanceRecord.work_date).where(
                AttendanceRecord.employee_id.in_(ids), AttendanceRecord.work_date >= d_from,
                AttendanceRecord.work_date <= f.date_to, AttendanceRecord.late_minutes > 0)):
            by_wd[wd.weekday()] += 1
    days_shown = [i for i in range(7) if i < 5 or by_wd[i]]
    res.chart("late_by_weekday", "bar", "Late arrivals by weekday",
              [["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][i] for i in days_shown],
              [{"name": "Late arrivals", "values": [by_wd[i] for i in days_shown]}])
    res.table("By department", [("department", "Department", "text"), ("employees", "Employees", "int"),
                                ("scheduled", "Scheduled days", "int"), ("present", "Days present", "int"),
                                ("rate", "Attendance rate", "pct"), ("late", "Late arrivals", "int"),
                                ("absent", "Absences", "int"), ("overtime", "Overtime hours", "num")], rows)
    worst = sorted([s for s in summary if s["late"]], key=lambda s: (-s["late"], -s["late_minutes"]))[:10]
    res.table("Most frequent late arrivals", [("name", "Employee", "text"), ("department", "Department", "text"),
                                             ("late", "Late arrivals", "int"), ("minutes", "Minutes late", "int")],
              [{"name": s["employee"].full_name, "department": _dept_name(s["employee"]), "late": s["late"],
                "minutes": s["late_minutes"]} for s in worst])
    return res.out()


def r_payroll(user, f, org):
    res = Result("payroll", "Payroll cost", f, user)
    emps = employees(user, f)
    ids = {e.id for e in emps}
    m0 = _month_start(f.date_from)
    runs = [r for r in db.session.scalars(select(PayrollRun).where(PayrollRun.status == "approved")
                                          .order_by(PayrollRun.year, PayrollRun.month))
            if m0 <= date(r.year, r.month, 1) <= f.date_to]
    lines = []
    if runs and ids:
        lines = list(db.session.scalars(select(PayrollLine).where(PayrollLine.run_id.in_([r.id for r in runs]),
                                                                  PayrollLine.employee_id.in_(ids))))
    by_run = defaultdict(list)
    for ln in lines:
        by_run[ln.run_id].append(ln)

    def tot(lns, key):
        return sum((ln.d(key) for ln in lns), Decimal(0))
    cost, gross, net = tot(lines, "employer_cost"), tot(lines, "gross"), tot(lines, "net_pay")
    paye = tot(lines, "paye") + tot(lines, "overtime_tax") + tot(lines, "bonus_tax")
    ssnit = tot(lines, "ssnit_employee") + tot(lines, "ssnit_employer")
    res.kpi("Employer cost", _money(cost), "money", f"{len(runs)} approved payroll run(s)")
    res.kpi("Gross pay", _money(gross), "money")
    res.kpi("Net pay", _money(net), "money")
    res.kpi("PAYE", _money(paye), "money", "Including overtime and bonus tax")
    res.kpi("SSNIT (employee + employer)", _money(ssnit), "money")
    res.kpi("Average gross per payslip", _money(gross / len(lines)) if len(lines) >= MIN_GROUP else None, "money")

    labels = [date(r.year, r.month, 1).strftime("%b %Y") for r in runs]
    res.chart("cost_by_month", "bar", "Employer cost by month", labels,
              [{"name": "Employer cost", "values": [_money(tot(by_run[r.id], "employer_cost")) for r in runs]}],
              fmt="money")
    month_rows = [{"month": date(r.year, r.month, 1).strftime("%b %Y"), "employees": len(by_run[r.id]),
                   "gross": _money(tot(by_run[r.id], "gross")),
                   "paye": _money(tot(by_run[r.id], "paye") + tot(by_run[r.id], "overtime_tax")
                                  + tot(by_run[r.id], "bonus_tax")),
                   "ssnit_employee": _money(tot(by_run[r.id], "ssnit_employee")),
                   "ssnit_employer": _money(tot(by_run[r.id], "ssnit_employer")),
                   "net": _money(tot(by_run[r.id], "net_pay")),
                   "cost": _money(tot(by_run[r.id], "employer_cost"))} for r in runs]
    money_cols = [("gross", "Gross", "money"), ("paye", "PAYE", "money"),
                  ("ssnit_employee", "SSNIT employee", "money"), ("ssnit_employer", "SSNIT employer", "money"),
                  ("net", "Net pay", "money"), ("cost", "Employer cost", "money")]
    res.table("By month", [("month", "Month", "text"), ("employees", "Payslips", "int")] + money_cols, month_rows,
              total={"month": "Total", "employees": len(lines), "gross": _money(gross), "paye": _money(paye),
                     "ssnit_employee": _money(tot(lines, "ssnit_employee")),
                     "ssnit_employer": _money(tot(lines, "ssnit_employer")), "net": _money(net),
                     "cost": _money(cost)})
    by_dept = defaultdict(list)
    for ln in lines:
        by_dept[ln.department_name or "No department"].append(ln)
    dept_rows = []
    for name, lns in sorted(by_dept.items(), key=lambda kv: -tot(kv[1], "employer_cost")):
        people = len({ln.employee_id for ln in lns})
        dept_rows.append({"department": name, "people": people, "gross": _money(tot(lns, "gross")),
                          "cost": _money(tot(lns, "employer_cost")),
                          "avg_gross": _money(tot(lns, "gross") / len(lns)) if people >= MIN_GROUP else None})
    top = dept_rows[:TOP_N]
    res.chart("cost_by_department", "bar", "Employer cost by department", [r["department"] for r in top],
              [{"name": "Employer cost", "values": [r["cost"] for r in top]}], fmt="money", horizontal=True)
    res.table("By department (as paid)", [("department", "Department", "text"), ("people", "Employees paid", "int"),
                                          ("gross", "Gross", "money"), ("cost", "Employer cost", "money"),
                                          ("avg_gross", "Average gross per payslip", "money")], dept_rows,
              note=f"Averages are hidden (—) for departments with fewer than {MIN_GROUP} people.")
    # Unadjusted gender pay gap on current basic salaries (medians, small groups suppressed).
    staff = [e for e in emps if employed_on(e, f.date_to)]
    med = {}
    for g in ("female", "male"):
        vals = []
        for e in staff:
            if e.gender == g and e.basic_salary:
                try:
                    vals.append(Decimal(str(e.basic_salary)))
                except Exception:  # noqa: BLE001
                    pass
        med[g] = _median(vals, min_group=MIN_GROUP)
    gap = None
    if med["female"] is not None and med["male"]:
        gap = round(100 * (med["male"] - med["female"]) / med["male"], 1)
    res.table("Gender pay comparison (current basic salary)",
              [("measure", "Measure", "text"), ("value", "Value", "money_or_pct")],
              [{"measure": "Median basic salary — women", "value": med["female"], "fmt": "money"},
               {"measure": "Median basic salary — men", "value": med["male"], "fmt": "money"},
               {"measure": "Unadjusted gap (men's median − women's, as % of men's)", "value": gap, "fmt": "pct"}],
              note=f"Hidden (—) when either group has fewer than {MIN_GROUP} people. Unadjusted: it does not "
                   "control for role, grade or hours.")
    if not runs:
        res.note("No approved payroll runs fall in this period.")
    res.note("Only approved payroll runs are included; draft, submitted and reversed runs are excluded.")
    return res.out()


def r_training(user, f, org):
    res = Result("training", "Training", f, user)
    ids = {e.id for e in employees(user, f)}
    sessions = list(db.session.scalars(select(TrainingSession).where(
        TrainingSession.status == "completed", TrainingSession.end_date >= f.date_from,
        TrainingSession.end_date <= f.date_to)))
    att = []
    for s in sessions:
        attended = [n for n in s.nominations if n.attendance == "attended"]
        share = Decimal(s.fixed_cost or 0) / len(attended) if attended else Decimal(0)
        for n in attended:
            if n.employee_id in ids:
                att.append((s, n, Decimal(n.cost or 0) + share))
    hours = sum((Decimal(s.programme.duration_hours or 0) for s, _, _ in att), Decimal(0))
    cost = sum((c for _, _, c in att), Decimal(0))
    passed = sum(1 for _, n, _ in att if n.result == "passed")
    failed = sum(1 for _, n, _ in att if n.result == "failed")
    ratings = [n.evaluation_rating for _, n, _ in att if n.evaluation_rating]
    res.kpi("Sessions completed", len({s.id for s, _, _ in att}))
    res.kpi("Participants", len(att), hint=f"{len({n.employee_id for _, n, _ in att})} different people")
    res.kpi("Training hours", _r(hours), "num")
    res.kpi("Cost", _money(cost), "money", "Participant fees plus a share of session costs")
    res.kpi("Pass rate", _pct(passed, passed + failed), "pct", "Of assessed participants")
    res.kpi("Average evaluation", _avg(ratings), "rating", "Out of 5")
    by_dept = defaultdict(lambda: {"people": 0, "hours": Decimal(0), "cost": Decimal(0)})
    for s, n, c in att:
        r = by_dept[_dept_name(n.employee)]
        r["people"] += 1
        r["hours"] += Decimal(s.programme.duration_hours or 0)
        r["cost"] += c
    items = sorted(by_dept.items(), key=lambda kv: -kv[1]["hours"])[:TOP_N]
    res.chart("hours_by_department", "bar", "Training hours by department", [k for k, _ in items],
              [{"name": "Hours", "values": [_r(v["hours"]) for _, v in items]}], fmt="num", horizontal=True)
    cat = Counter(CATEGORY_LABELS.get(s.programme.category, s.programme.category) for s, _, _ in att)
    items = sorted(cat.items(), key=lambda kv: -kv[1])
    res.chart("by_category", "bar", "Participants by category", [k for k, _ in items],
              [{"name": "Participants", "values": [v for _, v in items]}], horizontal=True)
    progs = defaultdict(list)
    for s, n, c in att:
        progs[s.programme.title].append((s, n, c))
    rows = []
    for title, items_ in sorted(progs.items(), key=lambda kv: -sum(c for _, _, c in kv[1])):
        p = sum(1 for _, n, _ in items_ if n.result == "passed")
        fl = sum(1 for _, n, _ in items_ if n.result == "failed")
        rows.append({"programme": title, "sessions": len({s.id for s, _, _ in items_}), "participants": len(items_),
                     "hours": _r(sum((Decimal(s.programme.duration_hours or 0) for s, _, _ in items_), Decimal(0))),
                     "cost": _money(sum((c for _, _, c in items_), Decimal(0))), "pass_rate": _pct(p, p + fl),
                     "rating": _avg([n.evaluation_rating for _, n, _ in items_ if n.evaluation_rating])})
    res.table("By programme", [("programme", "Programme", "text"), ("sessions", "Sessions", "int"),
                               ("participants", "Participants", "int"), ("hours", "Hours", "num"),
                               ("cost", "Cost (GH₵)", "money"), ("pass_rate", "Pass rate", "pct"),
                               ("rating", "Evaluation", "rating")], rows)
    dept_rows = [{"department": k, "people": v["people"], "hours": _r(v["hours"]), "cost": _money(v["cost"])}
                 for k, v in sorted(by_dept.items())]
    res.table("By department", [("department", "Department", "text"), ("people", "Participants", "int"),
                                ("hours", "Hours", "num"), ("cost", "Cost (GH₵)", "money")], dept_rows)
    return res.out()


def r_recruitment(user, f, org):
    res = Result("recruitment", "Recruitment", f, user)
    dept_ids = _dept_ids(user, f)
    lo = datetime.combine(f.date_from, datetime.min.time(), tzinfo=timezone.utc)
    hi = datetime.combine(f.date_to + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    stmt = select(Application).join(Vacancy, Application.vacancy_id == Vacancy.id).where(
        Application.created_at >= lo, Application.created_at < hi)
    vstmt = select(Vacancy).where(Vacancy.status == "open")
    if dept_ids is not None:
        stmt = stmt.where(Vacancy.department_id.in_(dept_ids or {-1}))
        vstmt = vstmt.where(Vacancy.department_id.in_(dept_ids or {-1}))
    if f.employment_type:
        stmt = stmt.where(Vacancy.employment_type == f.employment_type)
        vstmt = vstmt.where(Vacancy.employment_type == f.employment_type)
    apps = list(db.session.scalars(stmt))
    open_vacancies = len(list(db.session.scalars(vstmt)))
    events = defaultdict(list)
    if apps:
        for ev in db.session.scalars(select(ApplicationEvent).where(
                ApplicationEvent.application_id.in_([a.id for a in apps]), ApplicationEvent.to_stage.is_not(None))):
            events[ev.application_id].append(ev)

    def reached(a):
        idx = FUNNEL_INDEX.get(a.stage, 0)
        for ev in events[a.id]:
            idx = max(idx, FUNNEL_INDEX.get(ev.to_stage, 0))
        return idx

    def hired_at(a):
        ts = [ev.created_at for ev in events[a.id] if ev.to_stage == "hired"]
        return min(ts) if ts else (a.stage_changed_at if a.stage == "hired" else None)

    reach = {a.id: reached(a) for a in apps}
    counts = [sum(1 for a in apps if reach[a.id] >= i) for i in range(len(FUNNEL))]
    hires = [a for a in apps if a.stage == "hired" or reach[a.id] == FUNNEL_INDEX["hired"]]
    tth = []
    for a in hires:
        h = hired_at(a)
        if h is not None:
            created = a.created_at if a.created_at.tzinfo else a.created_at.replace(tzinfo=timezone.utc)
            h = h if h.tzinfo else h.replace(tzinfo=timezone.utc)
            tth.append((h - created).days)
    offers = list(db.session.scalars(select(Offer).where(Offer.application_id.in_([a.id for a in apps])))) \
        if apps else []
    accepted = sum(1 for o in offers if o.status == "accepted")
    declined = sum(1 for o in offers if o.status == "declined")
    res.kpi("Applications", len(apps))
    res.kpi("Hires", len(hires), hint=f"{_pct(len(hires), len(apps))}% of applications" if apps else None)
    res.kpi("Median time to hire", _median(tth, nd=0), "days", "Application to hire")
    res.kpi("Offer acceptance", _pct(accepted, accepted + declined), "pct",
            f"{accepted} accepted, {declined} declined" if offers else None)
    res.kpi("Open vacancies", open_vacancies, hint="Right now")
    res.chart("funnel", "bar", "Hiring funnel", [lb for _, lb in FUNNEL],
              [{"name": "Applications", "values": counts}], horizontal=True,
              note="Applications that reached each stage or beyond.")
    by_src = Counter(a.source for a in apps)
    src_keys = [k for k, _ in sorted(by_src.items(), key=lambda kv: -kv[1])]
    res.chart("by_source", "bar", "Applications and hires by source", [SOURCE_LABELS.get(k, k) for k in src_keys],
              [{"name": "Applications", "slot": 1, "values": [by_src[k] for k in src_keys]},
               {"name": "Hires", "slot": 2, "values": [sum(1 for a in hires if a.source == k) for k in src_keys]}],
              horizontal=True)
    by_vac = defaultdict(list)
    for a in apps:
        by_vac[a.vacancy].append(a)
    rows = []
    for v, lst in sorted(by_vac.items(), key=lambda kv: -len(kv[1])):
        v_tth = [d for a, d in zip(hires, tth) if a.vacancy_id == v.id]
        rows.append({"vacancy": f"{v.title} ({v.reference})",
                     "department": v.department.name if v.department else "",
                     "applications": len(lst),
                     "interviewed": sum(1 for a in lst if reach[a.id] >= FUNNEL_INDEX["interview"]),
                     "offered": sum(1 for a in lst if reach[a.id] >= FUNNEL_INDEX["offer"]),
                     "hired": sum(1 for a in lst if a in hires), "tth": _median(v_tth, nd=0)})
    res.table("By vacancy", [("vacancy", "Vacancy", "text"), ("department", "Department", "text"),
                             ("applications", "Applications", "int"), ("interviewed", "Interviewed", "int"),
                             ("offered", "Offered", "int"), ("hired", "Hired", "int"),
                             ("tth", "Median days to hire", "int")], rows)
    res.note("Counts applications received in the period, whatever has happened to them since.")
    return res.out()


def r_performance(user, f, org):
    res = Result("performance", "Performance", f, user)
    ids = {e.id for e in employees(user, f)}
    lo = datetime.combine(f.date_from, datetime.min.time(), tzinfo=timezone.utc)
    hi = datetime.combine(f.date_to + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    done = [a for a in db.session.scalars(select(Appraisal).where(
        Appraisal.completed_at >= lo, Appraisal.completed_at < hi, Appraisal.final_rating.is_not(None)))
        if a.employee_id in ids]
    open_ = [a for a in db.session.scalars(select(Appraisal).where(Appraisal.completed_at.is_(None)))
             if a.employee_id in ids and a.cycle.status == "active"]
    ratings = Counter(a.final_rating for a in done)
    n = len(done)
    res.kpi("Reviews completed", n)
    res.kpi("Average overall score", _avg([a.overall_score for a in done], nd=2, min_group=MIN_GROUP), "rating",
            "Out of 5")
    res.kpi("Rated 4–5", _pct(ratings[4] + ratings[5], n) if n >= MIN_GROUP else None, "pct")
    res.kpi("Rated 1–2", _pct(ratings[1] + ratings[2], n) if n >= MIN_GROUP else None, "pct",
            "May need an improvement plan")
    res.kpi("Reviews still open", len(open_), hint="In active cycles")
    if n >= MIN_GROUP:
        res.chart("distribution", "bar", "Rating distribution", [f"{k} · {RATING_LABELS[k]}" for k in range(1, 6)],
                  [{"name": "Employees", "values": [ratings[k] for k in range(1, 6)]}], ordinal=True)
    else:
        res.note(f"The rating distribution is hidden because fewer than {MIN_GROUP} reviews were completed.")
    by_dept = defaultdict(list)
    for a in done:
        by_dept[a.department_name or "No department"].append(a)
    rows, suppressed = [], 0
    for name, lst in sorted(by_dept.items()):
        ok = len(lst) >= MIN_GROUP
        suppressed += 0 if ok else 1
        c = Counter(a.final_rating for a in lst)
        rows.append({"department": name, "reviews": len(lst),
                     "avg": _avg([a.overall_score for a in lst], nd=2) if ok else None,
                     "high": _pct(c[4] + c[5], len(lst)) if ok else None,
                     "low": _pct(c[1] + c[2], len(lst)) if ok else None})
    shown = [r for r in rows if r["avg"] is not None][:TOP_N]
    res.chart("score_by_department", "bar", "Average score by department", [r["department"] for r in shown],
              [{"name": "Average score", "values": [r["avg"] for r in shown]}], fmt="rating", horizontal=True,
              note=f"{suppressed} department(s) with fewer than {MIN_GROUP} reviews not shown." if suppressed else None)
    res.table("By department", [("department", "Department", "text"), ("reviews", "Reviews", "int"),
                                ("avg", "Average score", "rating"), ("high", "Rated 4–5", "pct"),
                                ("low", "Rated 1–2", "pct")], rows,
              note=f"Scores and shares are hidden (—) for departments with fewer than {MIN_GROUP} reviews.")
    res.note("Department is the one recorded on the appraisal when the review was set up.")
    return res.out()


# ======================================================================== registry & access
@dataclass(frozen=True)
class ReportDef:
    key: str
    title: str
    icon: str
    group: str
    description: str
    compute: object
    needs: tuple = ()
    plan_check: object = None


def _payroll_plan(org):
    from app.services.payroll import plan_allows_payroll
    return plan_allows_payroll(org)


REPORTS = {r.key: r for r in [
    ReportDef("headcount", "Headcount", "users", "Workforce",
              "Headcount at period end, 12-month trend, joiners and leavers by department.", r_headcount),
    ReportDef("turnover", "Turnover & exits", "log-out", "Workforce",
              "Leavers by month and exit type, turnover rate by department, early attrition.", r_turnover),
    ReportDef("hires", "New hires", "user-plus", "Workforce",
              "Who joined, where, on what terms — and whether they stayed.", r_hires),
    ReportDef("demographics", "Workforce profile", "pie-chart", "Workforce",
              "Gender, age, length of service and approaching retirement.", r_demographics),
    ReportDef("leave", "Leave", "calendar-days", "Time",
              "Days taken by type and month, sick leave, and the outstanding leave liability.", r_leave),
    ReportDef("attendance", "Attendance & punctuality", "clock", "Time",
              "Attendance rate, late arrivals, absences and overtime by department.", r_attendance),
    ReportDef("payroll", "Payroll cost", "banknote", "Pay",
              "Employer cost, gross, PAYE and SSNIT by month and department; gender pay comparison.", r_payroll,
              needs=("reports.payroll",), plan_check=_payroll_plan),
    ReportDef("training", "Training", "graduation-cap", "Development",
              "Hours, participants, cost, pass rates and evaluations.", r_training),
    ReportDef("recruitment", "Recruitment", "briefcase", "Development",
              "Hiring funnel, sources, time to hire and offer acceptance.", r_recruitment),
    ReportDef("performance", "Performance", "target", "Development",
              "Rating distribution and average scores by department.", r_performance),
]}
GROUPS = ["Workforce", "Time", "Pay", "Development"]


def can_view(user, key, org=None):
    org = org or user.organization
    rd = REPORTS.get(key)
    if rd is None or not plan_allows(org) or not user.has_permission("reports.view"):
        return False
    if rd.needs and not user.has_permission(*rd.needs):
        return False
    return rd.plan_check is None or rd.plan_check(org)


def catalogue(user):
    return [(g, [r for r in REPORTS.values() if r.group == g and can_view(user, r.key)]) for g in GROUPS]


def compute(user, key, f, org=None):
    org = org or user.organization
    return REPORTS[key].compute(user, f, org)


def overview(user, today=None):
    """Headline tiles for the analytics home page (last 12 whole months)."""
    today = today or date.today()
    f = parse_filters({"range": "last_12_months"}, today)
    emps = employees(user, f)
    now = sum(1 for e in emps if employed_on(e, today))
    start = sum(1 for e in emps if employed_on(e, f.date_from - timedelta(days=1)))
    end = sum(1 for e in emps if employed_on(e, f.date_to))
    joiners = sum(1 for e in emps if e.hire_date and f.date_from <= e.hire_date <= f.date_to)
    leavers = sum(1 for e in emps if exited_in(e, f.date_from, f.date_to))
    return {"headcount": now, "joiners": joiners, "leavers": leavers,
            "turnover": _pct(leavers, (start + end) / 2), "period": f}


# ======================================================================== exports
def _safe(v):
    if v is None:
        return ""
    if isinstance(v, str):
        return "'" + v if v.startswith(CSV_DANGEROUS) else v
    return v


def _fmt_cell(v, fmt):
    if v is None:
        return "—"
    if fmt == "pct":
        return f"{v}%"
    return v


def flatten(result):
    """(title, header, rows) blocks: KPIs, each chart's data, each table."""
    blocks = [("Key figures", ["Measure", "Value", "Note"],
               [[k["label"], k["value"], k.get("hint") or ""] for k in result["kpis"]])]
    for c in result["charts"]:
        header = [""] + [s["name"] for s in c["series"]]
        rows = [[lb] + [s["values"][i] for s in c["series"]] for i, lb in enumerate(c["labels"])]
        blocks.append((c["title"], header, rows))
    for t in result["tables"]:
        header = [c["label"] for c in t["columns"]]
        rows = [[r.get(c["key"]) for c in t["columns"]] for r in t["rows"]]
        if t.get("total"):
            rows.append([t["total"].get(c["key"]) for c in t["columns"]])
        blocks.append((t["title"], header, rows))
    return blocks


def to_csv(result):
    buf = io.StringIO()
    buf.write("﻿")
    w = csv.writer(buf)
    w.writerow([_safe(result["title"])])
    for lb in result["filters"]:
        w.writerow([_safe(lb)])
    w.writerow([f"Generated {result['generated_at'][:16].replace('T', ' ')} UTC"])
    for title, header, rows in flatten(result):
        w.writerow([])
        w.writerow([_safe(title)])
        w.writerow([_safe(h) for h in header])
        for r in rows:
            w.writerow([_safe(v) for v in r])
    for n in result["notes"]:
        w.writerow([])
        w.writerow([_safe(n)])
    return buf.getvalue()


def _sheet_name(title, used):
    base = "".join(ch for ch in title if ch not in '[]:*?/\\')[:28] or "Sheet"
    name, i = base, 2
    while name.lower() in used:
        name = f"{base[:25]} {i}"
        i += 1
    used.add(name.lower())
    return name


def to_xlsx(result):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    used = {"summary"}
    bold, head_fill = Font(bold=True), PatternFill("solid", fgColor="E8EEF7")
    ws.append([_safe(result["title"])])
    ws["A1"].font = Font(bold=True, size=14)
    for lb in result["filters"]:
        ws.append([_safe(lb)])
    ws.append([f"Generated {result['generated_at'][:16].replace('T', ' ')} UTC"])
    ws.append([])
    ws.append(["Measure", "Value", "Note"])
    for c in ws[ws.max_row]:
        c.font, c.fill = bold, head_fill
    for k in result["kpis"]:
        ws.append([_safe(k["label"]), k["value"] if k["value"] is not None else "—", _safe(k.get("hint") or "")])
        _numfmt(ws.cell(ws.max_row, 2), k["fmt"])
    for n in result["notes"]:
        ws.append([])
        ws.append([_safe(n)])
        ws.cell(ws.max_row, 1).alignment = Alignment(wrap_text=False)
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width, ws.column_dimensions["C"].width = 44, 18, 44
    fmts = [c["fmt"] for c in result["charts"]] + [None for _ in result["tables"]]
    for (title, header, rows), cfmt, src in zip(flatten(result)[1:], fmts,
                                                 result["charts"] + result["tables"]):
        sh = wb.create_sheet(_sheet_name(title, used))
        sh.append([_safe(title)])
        sh["A1"].font = Font(bold=True, size=12)
        sh.append([_safe(h) for h in header])
        for c in sh[2]:
            c.font, c.fill = bold, head_fill
        col_fmts = [c["fmt"] for c in src["columns"]] if "columns" in src else ["text"] + [cfmt] * (len(header) - 1)
        for r in rows:
            sh.append([_safe(v) if v is not None else "—" for v in r])
            for j, ft in enumerate(col_fmts, start=1):
                _numfmt(sh.cell(sh.max_row, j), ft)
        for j, h in enumerate(header, start=1):
            width = max([len(str(h))] + [len(str(r[j - 1])) for r in rows if j - 1 < len(r)] + [8])
            sh.column_dimensions[get_column_letter(j)].width = min(48, width + 2)
        sh.freeze_panes = "A3"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _numfmt(cell, fmt):
    if not isinstance(cell.value, (int, float)):
        return
    cell.number_format = {"money": "#,##0.00", "pct": '0.0"%"', "num": "#,##0.0", "rating": "0.00",
                          "days": "0", "int": "#,##0", "delta": "+#,##0;-#,##0;0"}.get(fmt, "General")


def record_export(user, key, fmt, f):
    audit.record("report.exported", target_type="Report", target_label=REPORTS[key].title,
                 details={"report": key, "format": fmt, **f.as_json()})


def record_view(user, key, f):
    """Viewing payroll analytics is audited like opening a payroll register."""
    if key == "payroll":
        audit.record("report.viewed", target_type="Report", target_label=REPORTS[key].title,
                     details={"report": key, **f.as_json()})


# ======================================================================== schedules
def next_run(frequency, after):
    """First run date strictly after ``after``."""
    if frequency == "weekly":
        return after + timedelta(days=7 - after.weekday())
    if frequency == "quarterly":
        q = _quarter_start(after)
        return _add_months(q, 3)
    return _add_months(_month_start(after), 1)


def default_range(frequency):
    return {"weekly": "last_week", "monthly": "last_month", "quarterly": "last_quarter"}[frequency]


def recipient_candidates(org_id):
    """Active users of the organization who can open reports."""
    users = db.session.scalars(select(User).where(User.active.is_(True), User.organization_id == org_id)
                               .order_by(User.full_name))
    return [u for u in users if u.has_permission("reports.view")]


class ScheduleError(ValueError):
    pass


def save_schedule(actor, sched, *, name, report_key, frequency, range_key, department_id, employment_type,
                  recipient_ids, active=True, today=None, email_copy=True, attach_excel=False):
    today = today or date.today()
    if report_key not in REPORTS or not can_view(actor, report_key):
        raise ScheduleError("Choose a report you can open.")
    if frequency not in dict(FREQUENCIES) or range_key not in dict(RANGES):
        raise ScheduleError("Choose how often it runs and which period it covers.")
    if department_id:
        allowed = {d.id for d in departments_for(actor)}
        if department_id not in allowed:
            raise ScheduleError("Choose one of your departments.")
    candidates = {u.id: u for u in recipient_candidates(actor.organization_id)}
    chosen = [candidates[i] for i in dict.fromkeys(recipient_ids) if i in candidates]
    if not chosen:
        raise ScheduleError("Add at least one recipient who can open reports.")
    if not actor.has_permission("reports.all") and any(u.id != actor.id for u in chosen):
        # Department heads may schedule only for themselves.
        raise ScheduleError("You can schedule reports only for yourself.")
    new = sched is None
    if new:
        sched = ReportSchedule(organization_id=actor.organization_id, created_by_id=actor.id)
        db.session.add(sched)
    changed_freq = new or sched.frequency != frequency
    sched.name = (name or "").strip()[:160] or REPORTS[report_key].title
    sched.report_key, sched.frequency, sched.range_key = report_key, frequency, range_key
    sched.department_id, sched.employment_type = department_id or None, employment_type or None
    sched.active = bool(active)
    sched.email_copy, sched.attach_excel = bool(email_copy), bool(email_copy and attach_excel)
    if changed_freq:
        sched.next_run_on = next_run(frequency, today)
    existing = {r.user_id: r for r in sched.recipients}
    for uid in list(existing):
        if uid not in {u.id for u in chosen}:
            sched.recipients.remove(existing[uid])
    for u in chosen:
        if u.id not in existing:
            sched.recipients.append(ReportRecipient(organization_id=actor.organization_id, user_id=u.id))
    db.session.flush()
    audit.record("report.schedule_saved" if not new else "report.schedule_created", target=sched,
                 target_label=sched.name, details={"report": report_key, "frequency": frequency,
                                                   "recipients": [u.id for u in chosen]})
    return sched


def can_manage_schedule(user, sched):
    return user.has_permission("reports.all") or sched.created_by_id == user.id


def visible_schedules(user):
    stmt = select(ReportSchedule).order_by(ReportSchedule.name)
    rows = list(db.session.scalars(stmt))
    return [s for s in rows if can_manage_schedule(user, s) or any(r.user_id == user.id for r in s.recipients)]


def run_schedule(sched, today, org, actor=None):
    """Compute one copy per recipient, each with that recipient's own access. Returns runs created."""
    from app.services.notifications import notify
    f = Filters(*range_dates(sched.range_key, today), preset=sched.range_key, department_id=sched.department_id,
                employment_type=sched.employment_type)
    rd = REPORTS.get(sched.report_key)
    runs = []
    for rcp in sched.recipients:
        u = rcp.user
        title = f"{sched.name} — {f.date_from.strftime('%d %b')} to {f.date_to.strftime('%d %b %Y')}"
        run = ReportRun(organization_id=org.id, schedule_id=sched.id, user_id=u.id, report_key=sched.report_key,
                        title=title[:200], period_from=f.date_from, period_to=f.date_to)
        if rd is None or not u.is_active or u.organization_id != org.id or not can_view(u, sched.report_key, org):
            run.status, run.note = "skipped", "Recipient can no longer open this report."
        else:
            ff = Filters(f.date_from, f.date_to, f.preset, f.department_id, f.employment_type)
            if ff.department_id and ff.department_id not in {d.id for d in departments_for(u)}:
                ff.department_id = None  # recipient's own scope applies instead
            run.result = rd.compute(u, ff, org)
            run.status = "ok"
        db.session.add(run)
        db.session.flush()
        if run.status == "ok":
            from flask import url_for
            try:
                link = url_for("reports.run_view", rid=run.id)
            except RuntimeError:
                link = f"/app/reports/delivered/{run.id}"
            notify(u, f"Scheduled report ready: {sched.name}", title, link=link, icon="chart-column",
                   category="reports", email=False)
            _email_copy(sched, u, run, link)
        runs.append(run)
    sched.last_run_at = datetime.now(timezone.utc)
    sched.next_run_on = next_run(sched.frequency, today)
    audit.record("report.schedule_ran", target=sched, target_label=sched.name, organization_id=org.id,
                 actor=actor, details={"delivered": sum(1 for r in runs if r.status == "ok"),
                                       "skipped": sum(1 for r in runs if r.status == "skipped"),
                                       "from": f.date_from.isoformat(), "to": f.date_to.isoformat()})
    return runs


def _email_copy(sched, user, run, link):
    """Stage 17: e-mail the recipient (if the schedule and their preferences allow), optionally with Excel."""
    import base64

    from app.services.notifications import preferences, queue_email
    if not sched.email_copy or not preferences(user)["reports"]["email"]:
        return None
    attachments = None
    if sched.attach_excel:
        attachments = [{"filename": f"{run.report_key}-{run.period_to.isoformat()}.xlsx",
                        "mimetype": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        "content_b64": base64.b64encode(to_xlsx(run.result)).decode()}]
    body = (f"{run.title}. The figures are attached as an Excel file and kept in HRMaster+ under "
            "\u201cDelivered to me\u201d." if attachments else
            f"{run.title}. Open it in HRMaster+ under \u201cDelivered to me\u201d.")
    return queue_email(user, f"Scheduled report: {sched.name}", body, link, "reports", attachments=attachments,
                       dedupe_key=f"report-run-{run.id}")


def run_due(today=None):
    """CLI entry point: run every active schedule due on or before ``today`` across all organizations."""
    from app.models import Organization
    from app.tenancy import clear_tenant, set_tenant
    today = today or date.today()
    summary = {"schedules": 0, "delivered": 0, "skipped": 0, "purged": 0}
    orgs = list(db.session.scalars(select(Organization).execution_options(skip_tenant_filter=True)))
    for org in orgs:
        set_tenant(org.id)
        try:
            due = list(db.session.scalars(select(ReportSchedule).where(
                ReportSchedule.active.is_(True), ReportSchedule.next_run_on <= today)))
            if not plan_allows(org) or org.is_suspended:
                due = []
            for s in due:
                runs = run_schedule(s, today, org)
                summary["schedules"] += 1
                summary["delivered"] += sum(1 for r in runs if r.status == "ok")
                summary["skipped"] += sum(1 for r in runs if r.status == "skipped")
            cutoff = datetime.now(timezone.utc) - timedelta(days=RUN_RETENTION_DAYS)
            for r in db.session.scalars(select(ReportRun).where(ReportRun.created_at < cutoff)):
                db.session.delete(r)
                summary["purged"] += 1
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        finally:
            clear_tenant()
    return summary
