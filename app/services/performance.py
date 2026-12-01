"""Performance management (Stage 11).

Review chain for each appraisal::

    objectives ──agree──▶ self_assessment ──submit──▶ manager_review ──submit──▶ second_review ──▶ hr_review ──▶ completed
        ▲                     │ (skipped if the employee     │                    (department head;     (calibration,
        └──── return ─────────┘  has no login or the template)└─ return ◀──────── optional)            final rating)

* Reviewer = the employee's line manager (supervisor, else the nearest department head), resolved at
  launch. Second reviewer = the head of the department above the reviewer (when the template asks for it).
* Anyone with ``performance.manage`` (HR) can act at any step — e.g. when there is no manager.
* Nobody can review or complete their own appraisal.
* Scores: objectives = Σ(weight × rating) / 100; competencies = average rating; overall = weighted by
  the template. HR may calibrate the final rating only with a written reason.
"""
import csv
import io
from collections import Counter, defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select

from app.extensions import db
from app.models import (Appraisal, AppraisalCycle, AppraisalTemplate, DevelopmentAction, Employee, Objective, User,
                        utcnow)
from app.models.employee import CURRENT_STATUSES
from app.models.performance import (DEFAULT_COMPETENCIES, DEV_STATUSES, DEV_TYPES, RATING_LABELS, RECOMMENDATIONS,
                                    STAGE_LABELS)
from app.services import audit
from app.services.notifications import notify

PERFORMANCE_PLANS = ("professional", "business", "enterprise")
EDITABLE_OBJECTIVE_STAGES = ("objectives",)


class PerformanceError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def plan_allows(org):
    return org is not None and org.plan in PERFORMANCE_PLANS


def d2(x):
    return Decimal(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def rating_from_score(score):
    if score is None:
        return None
    return int(Decimal(score).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def hr_users(org):
    return [u for u in db.session.scalars(select(User).where(User.organization_id == org.id, User.active.is_(True)))
            if u.has_permission("performance.manage")]


def _user_of(emp):
    return emp.user if emp is not None and emp.user is not None and emp.user.active else None


def _notify(target, title, body, a, icon="target"):
    users = target if isinstance(target, list) else [target]
    for u in users:
        if u is not None:
            notify(u, title, body, link=f"/app/performance/appraisals/{a.id}", icon=icon)


# ================================================================ templates
def load_default_template(actor):
    if db.session.scalar(select(AppraisalTemplate.id).where(AppraisalTemplate.name == "Standard annual appraisal")):
        return None
    t = AppraisalTemplate(name="Standard annual appraisal",
                          description="Objectives (60%) and eight core competencies (40%), rated 1–5. "
                                      "Self-assessment, line manager, department head and HR review.",
                          competencies=[dict(c) for c in DEFAULT_COMPETENCIES], objectives_weight=60,
                          self_assessment=True, second_review=True, min_objectives=3, max_objectives=8)
    db.session.add(t)
    db.session.flush()
    audit.record("performance.template_saved", target=t, target_label=t.name, details={"default": True})
    db.session.commit()
    return t


def parse_competencies(text):
    out = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        name, _, desc = line.partition("|")
        name = name.strip()[:80]
        if name and name.lower() not in {c["name"].lower() for c in out}:
            out.append({"name": name, "description": desc.strip()[:200]})
    return out[:15]


def save_template(actor, t, *, new):
    if t.objectives_weight < 100 and not t.competencies:
        raise PerformanceError("Add at least one competency, or give objectives 100% of the score.", "competencies")
    if t.min_objectives > t.max_objectives:
        raise PerformanceError("The minimum is higher than the maximum.", "min_objectives")
    if new:
        db.session.add(t)
    db.session.flush()
    audit.record("performance.template_saved", target=t, target_label=t.name, details={"new": new})
    db.session.commit()


# ================================================================ cycles
def save_cycle(actor, c, *, new):
    if c.period_end < c.period_start:
        raise PerformanceError("The period ends before it starts.", "period_end")
    if c.template is None or c.template.status != "active":
        raise PerformanceError("Choose an active template.", "template_id")
    if not new and c.status != "draft":
        raise PerformanceError("Only draft cycles can be changed.")
    if new:
        c.created_by_id = actor.id
        db.session.add(c)
    db.session.flush()
    audit.record("performance.cycle_saved", target=c, target_label=c.name, details={"new": new})
    db.session.commit()


def _months_between(a, b):
    return (b.year - a.year) * 12 + b.month - a.month - (1 if b.day < a.day else 0)


def eligible_employees(cycle):
    stmt = select(Employee).where(Employee.employment_status.in_(CURRENT_STATUSES),
                                  Employee.hire_date <= cycle.period_end)
    if cycle.department_id:
        from app.services.structure import descendant_ids
        stmt = stmt.where(Employee.department_id.in_(descendant_ids([cycle.department_id])))
    emps = db.session.scalars(stmt.order_by(Employee.first_name, Employee.last_name)).all()
    return [e for e in emps if _months_between(e.hire_date, cycle.period_end) >= cycle.min_service_months]


def _second_reviewer(employee, reviewer):
    """Head of the department above the reviewer (or of the employee's department), if a different person."""
    start = (reviewer.department if reviewer is not None else None) or employee.department
    dept, seen = start, set()
    while dept is not None and dept.id not in seen:
        seen.add(dept.id)
        head = dept.head
        if head and head.id not in (employee.id, getattr(reviewer, "id", None)) and head.is_current:
            return head
        dept = dept.parent
    return None


def launch(actor, org, cycle):
    from app.services.leave import line_manager
    if cycle.status != "draft":
        raise PerformanceError("This cycle has already been launched.")
    emps = eligible_employees(cycle)
    if not emps:
        raise PerformanceError("No employees are eligible for this cycle (check the department and minimum service).")
    existing = {a.employee_id for a in cycle.appraisals}
    created = 0
    for e in emps:
        if e.id in existing:
            continue
        reviewer, _ = line_manager(e)
        second = _second_reviewer(e, reviewer) if cycle.template.second_review else None
        a = Appraisal(cycle_id=cycle.id, employee_id=e.id, reviewer_id=reviewer.id if reviewer else None,
                      second_reviewer_id=second.id if second else None, stage="objectives",
                      position_title=e.position.title if e.position else None,
                      department_name=e.department.name if e.department else None,
                      self_competencies={}, manager_competencies={})
        db.session.add(a)
        db.session.flush()
        _notify(_user_of(e), f"Your {cycle.name} has started", "Agree your objectives with your manager.", a)
        created += 1
    reviewers = Counter(a.reviewer_id for a in cycle.appraisals if a.reviewer_id)
    for emp_id, n in reviewers.items():
        u = _user_of(db.session.get(Employee, emp_id))
        if u:
            notify(u, f"{cycle.name}: {n} team member{'s' if n != 1 else ''} to appraise", None,
                   link="/app/performance/team", icon="target")
    cycle.status, cycle.launched_at = "active", utcnow()
    audit.record("performance.cycle_launched", target=cycle, target_label=cycle.name, details={"appraisals": created})
    db.session.commit()
    return created


def close_cycle(actor, cycle):
    if cycle.status != "active":
        raise PerformanceError("Only active cycles can be closed.")
    open_count = cycle.appraisals.filter(Appraisal.stage != "completed").count()
    cycle.status, cycle.closed_at = "closed", utcnow()
    audit.record("performance.cycle_closed", target=cycle, target_label=cycle.name,
                 details={"incomplete": open_count})
    db.session.commit()
    return open_count


# ================================================================ roles & access
def roles(user, a):
    r = set()
    emp_id = getattr(_employee_of(user), "id", None)
    if emp_id is not None:
        if a.employee_id == emp_id:
            r.add("employee")
        if a.reviewer_id == emp_id:
            r.add("reviewer")
        if a.second_reviewer_id == emp_id:
            r.add("second")
    if user.has_permission("performance.manage") and "employee" not in r:
        r.add("hr")
    return r


def _employee_of(user):
    from app.services.employees import current_employee_for
    return current_employee_for(user)


def can_view(user, a):
    return bool(roles(user, a))


def _editable(a):
    if a.cycle.status != "active":
        raise PerformanceError("This cycle is closed; appraisals can no longer be changed.")


def _need(user, a, allowed, stage):
    _editable(a)
    if a.stage != stage:
        raise PerformanceError(f"This appraisal is at the {a.stage_label.lower()} stage.")
    if not (roles(user, a) & set(allowed)):
        raise PerformanceError("You can't do this on this appraisal.")


def _rating(value, field, required):
    if value in (None, ""):
        if required:
            raise PerformanceError("Give every rating before submitting.", field)
        return None
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise PerformanceError("Ratings are 1 to 5.", field)
    if not 1 <= v <= 5:
        raise PerformanceError("Ratings are 1 to 5.", field)
    return v


# ================================================================ objectives
def save_objective(actor, a, obj, values):
    _need(actor, a, ("employee", "reviewer", "hr"), "objectives")
    title = (values.get("title") or "").strip()
    if not title:
        raise PerformanceError("Describe the objective.", "title")
    try:
        weight = int(values.get("weight") or 0)
    except ValueError:
        raise PerformanceError("Weight is a whole number from 0 to 100.", "weight")
    if not 0 <= weight <= 100:
        raise PerformanceError("Weight is a whole number from 0 to 100.", "weight")
    if obj is None:
        if len(a.objectives) >= a.cycle.template.max_objectives:
            raise PerformanceError(f"Up to {a.cycle.template.max_objectives} objectives.")
        obj = Objective(appraisal_id=a.id, organization_id=a.organization_id,
                        sort_order=len(a.objectives) + 1)
        db.session.add(obj)
    obj.title, obj.weight = title[:200], weight
    obj.measure = (values.get("measure") or "").strip()[:300] or None
    obj.target = (values.get("target") or "").strip()[:200] or None
    a.objectives_agreed_at = None
    audit.record("performance.objective_saved", target=a, target_label=a.employee.full_name)
    db.session.commit()
    return obj


def delete_objective(actor, a, obj):
    _need(actor, a, ("employee", "reviewer", "hr"), "objectives")
    db.session.delete(obj)
    audit.record("performance.objective_deleted", target=a, target_label=a.employee.full_name)
    db.session.commit()


def send_objectives(actor, a):
    _need(actor, a, ("employee",), "objectives")
    if not a.objectives:
        raise PerformanceError("Add your objectives first.")
    target = _user_of(a.reviewer) if a.reviewer else None
    _notify(target or hr_users(_org_of(a)),
            f"{a.employee.full_name} proposed objectives", "Review and agree them.", a)
    audit.record("performance.objectives_sent", target=a, target_label=a.employee.full_name)
    db.session.commit()


def _org_of(a):
    from app.models import Organization
    return db.session.get(Organization, a.organization_id)


def self_assessment_applies(a):
    return a.cycle.template.self_assessment and _user_of(a.employee) is not None


def agree_objectives(actor, a):
    _need(actor, a, ("reviewer", "hr"), "objectives")
    t = a.cycle.template
    if t.objectives_weight > 0:
        if len(a.objectives) < t.min_objectives:
            raise PerformanceError(f"Set at least {t.min_objectives} objectives.")
        if a.weight_total != 100:
            raise PerformanceError(f"Objective weights add up to {a.weight_total}%; they must total 100%.")
    a.objectives_agreed_at = utcnow()
    a.return_note = None
    a.stage = "self_assessment" if self_assessment_applies(a) else "manager_review"
    audit.record("performance.objectives_agreed", target=a, target_label=a.employee.full_name)
    if a.stage == "self_assessment":
        _notify(_user_of(a.employee), "Objectives agreed — complete your self-assessment", a.cycle.name, a)
    db.session.commit()


# ================================================================ assessments
def _apply_ratings(a, form, prefix, comp_field, submit):
    t = a.cycle.template
    for o in a.objectives:
        r = _rating(form.get(f"{prefix}obj-{o.id}"), "ratings", submit and t.objectives_weight > 0)
        c = (form.get(f"{prefix}obj-{o.id}-comment") or "").strip()[:2000] or None
        if prefix == "self-":
            o.self_rating, o.self_comment = r, c
        else:
            o.manager_rating, o.manager_comment = r, c
    ratings = {}
    for i, comp in enumerate(t.competencies or []):
        r = _rating(form.get(f"{prefix}comp-{i}"), "ratings", submit and t.objectives_weight < 100)
        if r is not None:
            ratings[comp["name"]] = r
    setattr(a, comp_field, ratings)


def save_self(actor, a, form, submit):
    _need(actor, a, ("employee",), "self_assessment")
    _apply_ratings(a, form, "self-", "self_competencies", submit)
    a.self_summary = (form.get("self_summary") or "").strip()[:5000] or None
    if submit:
        a.self_submitted_at, a.stage, a.return_note = utcnow(), "manager_review", None
        target = _user_of(a.reviewer) if a.reviewer else None
        _notify(target or hr_users(_org_of(a)), f"{a.employee.full_name} submitted their self-assessment",
                "Your review is next.", a)
    audit.record("performance.self_saved", target=a, target_label=a.employee.full_name, details={"submitted": submit})
    db.session.commit()


def skip_self(actor, a, reason):
    _need(actor, a, ("reviewer", "hr"), "self_assessment")
    if not (reason or "").strip():
        raise PerformanceError("Give a reason.", "reason")
    a.self_skipped_reason, a.stage = reason.strip()[:300], "manager_review"
    audit.record("performance.self_skipped", target=a, target_label=a.employee.full_name)
    db.session.commit()


def compute_scores(a):
    t = a.cycle.template
    obj = None
    rated = [o for o in a.objectives if o.manager_rating]
    if a.objectives and len(rated) == len(a.objectives) and a.weight_total == 100:
        obj = d2(sum(Decimal(o.weight) * o.manager_rating for o in a.objectives) / 100)
    comps = [v for v in (a.manager_competencies or {}).values() if v]
    comp = d2(Decimal(sum(comps)) / len(comps)) if comps else None
    if t.objectives_weight == 100:
        overall = obj
    elif t.objectives_weight == 0:
        overall = comp
    elif obj is not None and comp is not None:
        overall = d2(obj * t.objectives_weight / 100 + comp * t.competencies_weight / 100)
    else:
        overall = None
    a.objective_score, a.competency_score, a.overall_score = obj, comp, overall
    return overall


def save_review(actor, a, form, submit):
    _need(actor, a, ("reviewer", "hr"), "manager_review")
    _apply_ratings(a, form, "mgr-", "manager_competencies", submit)
    a.manager_summary = (form.get("manager_summary") or "").strip()[:5000] or None
    a.strengths = (form.get("strengths") or "").strip()[:3000] or None
    a.improvements = (form.get("improvements") or "").strip()[:3000] or None
    rec = form.get("recommendation") or None
    if rec and rec not in dict(RECOMMENDATIONS):
        raise PerformanceError("Choose a recommendation.", "recommendation")
    a.recommendation = rec
    compute_scores(a)
    if submit:
        if a.overall_score is None:
            raise PerformanceError("Rate every objective and competency before submitting.", "ratings")
        if not a.manager_summary:
            raise PerformanceError("Write an overall comment.", "manager_summary")
        a.manager_submitted_at, a.return_note = utcnow(), None
        if a.second_reviewer_id and a.cycle.template.second_review:
            a.stage = "second_review"
            _notify(_user_of(a.second_reviewer) or hr_users(_org_of(a)),
                    f"Appraisal of {a.employee.full_name} is ready for your review", a.cycle.name, a)
        else:
            a.stage = "hr_review"
            _notify(hr_users(_org_of(a)), f"Appraisal of {a.employee.full_name} is ready for HR review",
                    a.cycle.name, a)
    audit.record("performance.review_saved", target=a, target_label=a.employee.full_name,
                 details={"submitted": submit, "overall": str(a.overall_score) if a.overall_score else None})
    db.session.commit()


def save_second(actor, a, comment, submit):
    _need(actor, a, ("second", "hr"), "second_review")
    a.second_comment = (comment or "").strip()[:3000] or None
    if submit:
        a.second_submitted_at, a.stage, a.return_note = utcnow(), "hr_review", None
        _notify(hr_users(_org_of(a)), f"Appraisal of {a.employee.full_name} is ready for HR review", a.cycle.name, a)
    audit.record("performance.second_review_saved", target=a, target_label=a.employee.full_name,
                 details={"submitted": submit})
    db.session.commit()


def complete(actor, a, final_rating=None, reason=None, comment=None):
    _need(actor, a, ("hr",), "hr_review")
    computed = rating_from_score(a.overall_score)
    final = int(final_rating) if final_rating else computed
    if final is None or not 1 <= final <= 5:
        raise PerformanceError("Choose a final rating.", "final_rating")
    reason = (reason or "").strip()
    if final != computed and not reason:
        raise PerformanceError("Explain why the final rating differs from the calculated score.", "reason")
    a.final_rating = final
    a.calibration_reason = reason[:500] if final != computed else None
    a.hr_comment = (comment or "").strip()[:3000] or None
    a.stage, a.completed_at, a.completed_by_id, a.return_note = "completed", utcnow(), actor.id, None
    audit.record("performance.appraisal_completed", target=a, target_label=a.employee.full_name,
                 details={"final": final, "calculated": computed, "calibrated": final != computed})
    _notify(_user_of(a.employee), f"Your {a.cycle.name} is complete", f"Final rating: {RATING_LABELS[final]}", a)
    if a.reviewer and _user_of(a.reviewer):
        _notify(_user_of(a.reviewer), f"Appraisal of {a.employee.full_name} completed", RATING_LABELS[final], a)
    db.session.commit()


RETURN_TO = {"self_assessment": "objectives", "second_review": "manager_review"}


def return_stage(actor, a, note):
    _editable(a)
    r = roles(actor, a)
    note = (note or "").strip()
    if not note:
        raise PerformanceError("Say what needs to change.", "note")
    if a.stage == "self_assessment" and r & {"reviewer", "hr"}:
        to = "objectives"
    elif a.stage == "manager_review" and r & {"reviewer", "hr"} and self_assessment_applies(a) \
            and not a.self_skipped_reason:
        to = "self_assessment"
    elif a.stage == "second_review" and r & {"second", "hr"}:
        to = "manager_review"
    elif a.stage == "hr_review" and "hr" in r:
        to = "second_review" if (a.second_reviewer_id and a.cycle.template.second_review) else "manager_review"
    else:
        raise PerformanceError("This appraisal can't be returned from here.")
    frm, a.stage, a.return_note = a.stage, to, note[:500]
    target = {"objectives": a.employee, "self_assessment": a.employee, "manager_review": a.reviewer,
              "second_review": a.second_reviewer}.get(to)
    _notify(_user_of(target) if target else hr_users(_org_of(a)),
            f"Appraisal of {a.employee.full_name} returned to {STAGE_LABELS[to].lower()}", note[:200], a)
    audit.record("performance.appraisal_returned", target=a, target_label=a.employee.full_name,
                 details={"from": frm, "to": to})
    db.session.commit()


def acknowledge(actor, a, comment):
    if "employee" not in roles(actor, a) or a.stage != "completed":
        raise PerformanceError("Only the employee can acknowledge a completed appraisal.")
    if a.acknowledged_at:
        raise PerformanceError("Already acknowledged.")
    a.acknowledged_at = utcnow()
    a.employee_comment = (comment or "").strip()[:3000] or None
    audit.record("performance.appraisal_acknowledged", target=a, target_label=a.employee.full_name,
                 details={"comment": bool(a.employee_comment)})
    db.session.commit()


# ================================================================ development plan
def save_development(actor, a, values, action=None):
    r = roles(actor, a)
    if action is not None and set(values) == {"status"}:
        if not r & {"employee", "reviewer", "hr"}:
            raise PerformanceError("You can't update this plan.")
        if values["status"] not in dict(DEV_STATUSES):
            raise PerformanceError("Choose a status.")
        action.status = values["status"]
        db.session.commit()
        return action
    if not r & {"reviewer", "hr"} or a.stage in ("objectives", "self_assessment"):
        raise PerformanceError("Development actions are agreed during the manager review.")
    need = (values.get("need") or "").strip()
    if not need:
        raise PerformanceError("Describe the development need.", "need")
    t = values.get("action_type") or "training"
    if t not in dict(DEV_TYPES):
        raise PerformanceError("Choose a type.", "action_type")
    action = action or DevelopmentAction(appraisal_id=a.id, organization_id=a.organization_id)
    action.need, action.action_type = need[:200], t
    action.action = (values.get("action") or "").strip()[:300] or None
    action.due_date = values.get("due_date") or None
    db.session.add(action)
    audit.record("performance.development_saved", target=a, target_label=a.employee.full_name)
    db.session.commit()
    return action


def delete_development(actor, a, action):
    if not roles(actor, a) & {"reviewer", "hr"} or a.stage == "completed":
        raise PerformanceError("You can't change this plan.")
    db.session.delete(action)
    db.session.commit()


# ================================================================ lists & reports
def my_appraisals(emp):
    return list(db.session.scalars(select(Appraisal).where(Appraisal.employee_id == emp.id)
                                   .order_by(Appraisal.created_at.desc())))


def to_review(emp):
    """Appraisals waiting for this employee as reviewer or second reviewer."""
    if emp is None:
        return []
    rows = db.session.scalars(select(Appraisal).join(AppraisalCycle).where(
        AppraisalCycle.status == "active",
        ((Appraisal.reviewer_id == emp.id) & Appraisal.stage.in_(("objectives", "self_assessment", "manager_review")))
        | ((Appraisal.second_reviewer_id == emp.id) & (Appraisal.stage == "second_review"))))
    return list(rows)


def team_appraisals(emp):
    if emp is None:
        return []
    return list(db.session.scalars(select(Appraisal).where(
        (Appraisal.reviewer_id == emp.id) | (Appraisal.second_reviewer_id == emp.id))
        .order_by(Appraisal.created_at.desc())))


def waiting_on(user, a):
    """Is the next action on this appraisal the user's?"""
    r = roles(user, a)
    if a.cycle.status != "active":
        return False
    return bool((a.stage == "objectives" and r & {"employee", "reviewer"})
            or (a.stage == "self_assessment" and "employee" in r)
            or (a.stage == "manager_review" and ("reviewer" in r or ("hr" in r and not a.reviewer_id)))
            or (a.stage == "second_review" and "second" in r)
            or (a.stage == "hr_review" and "hr" in r))


def action_count(user):
    emp = _employee_of(user)
    n = len([a for a in to_review(emp) if waiting_on(user, a)])
    if emp is not None:
        n += sum(1 for a in my_appraisals(emp) if a.cycle.status == "active" and a.stage in ("objectives", "self_assessment")
                 and waiting_on(user, a))
    if user.has_permission("performance.manage"):
        n += db.session.scalar(select(func.count(Appraisal.id)).join(AppraisalCycle).where(
            AppraisalCycle.status == "active", Appraisal.stage == "hr_review",
            Appraisal.employee_id != getattr(emp, "id", 0)))
    return n


def cycle_stats(cycle):
    apps = cycle.appraisals.all()
    stages = Counter(a.stage for a in apps)
    dist = Counter(a.final_rating for a in apps if a.final_rating)
    by_dept = defaultdict(list)
    for a in apps:
        if a.final_rating:
            by_dept[a.department_name or "No department"].append(a.final_rating)
    dept_avg = sorted(((k, round(sum(v) / len(v), 2), len(v)) for k, v in by_dept.items()), key=lambda x: -x[1])
    done = stages.get("completed", 0)
    return {"total": len(apps), "stages": stages, "distribution": dist, "completed": done,
            "percent": round(done * 100 / len(apps)) if apps else 0, "by_department": dept_avg,
            "calibrated": sum(1 for a in apps if a.calibration_reason)}


def export_csv(cycle):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Employee No.", "Name", "Department", "Position", "Reviewer", "Stage", "Objectives score",
                "Competencies score", "Overall score", "Final rating", "Rating", "Calibrated", "Recommendation",
                "Completed", "Acknowledged"])
    from app.services.employees import _csv_safe
    for a in cycle.appraisals.order_by(Appraisal.id):
        w.writerow([_csv_safe(v) for v in (
            a.employee.employee_number, a.employee.full_name, a.department_name, a.position_title,
            a.reviewer.full_name if a.reviewer else "", a.stage_label, a.objective_score, a.competency_score,
            a.overall_score, a.final_rating, a.rating_label or "", "Yes" if a.calibration_reason else "",
            dict(RECOMMENDATIONS).get(a.recommendation or "", ""),
            a.completed_at.date() if a.completed_at else "", "Yes" if a.acknowledged_at else "")])
    audit.record("performance.results_exported", target=cycle, target_label=cycle.name, commit=True)
    return buf.getvalue()


def history(employee):
    return list(db.session.scalars(select(Appraisal).where(Appraisal.employee_id == employee.id,
                                                          Appraisal.stage == "completed")
                                   .order_by(Appraisal.completed_at.desc())))
