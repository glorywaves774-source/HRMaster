"""Organization structure (Stage 5): hierarchy, organogram trees, establishment and
staff allocation. Trees are built in Python from one tenant-scoped query each, which
is fast for the organization sizes HRMaster+ targets (thousands of staff)."""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import func, select

from app.extensions import db
from app.models import Department, Employee, Position
from app.services import audit
from app.services import employees as emp_svc

CURRENT = ("probation", "active", "suspended")


# ---------------------------------------------------------------- department hierarchy
def department_children_map(include_closed=False):
    stmt = select(Department.id, Department.parent_id)
    if not include_closed:
        stmt = stmt.where(Department.status == "active")
    children = defaultdict(list)
    for did, parent in db.session.execute(stmt):
        children[parent].append(did)
    return children


def descendant_ids(dept_ids, children=None):
    """Department ids plus all of their sub-departments (cycle-safe)."""
    children = children if children is not None else department_children_map(include_closed=True)
    seen, stack = set(), list(dept_ids)
    while stack:
        d = stack.pop()
        if d in seen:
            continue
        seen.add(d)
        stack.extend(children.get(d, ()))
    return seen


def ancestors(dept):
    out, seen, cur = [], set(), dept.parent
    while cur is not None and cur.id not in seen:
        seen.add(cur.id)
        out.append(cur)
        cur = cur.parent
    return list(reversed(out))


def headed_department_ids(user):
    """Departments the user heads, including every sub-department beneath them."""
    me = emp_svc.current_employee_for(user)
    if me is None:
        return set()
    headed = db.session.scalars(select(Department.id).where(Department.head_employee_id == me.id)).all()
    return descendant_ids(headed) if headed else set()


def can_view_department(user, dept):
    return user.has_permission("employees.view_all") or dept.id in headed_department_ids(user)


# ---------------------------------------------------------------- headcount & establishment
def headcounts_by_department():
    return dict(db.session.execute(
        select(Employee.department_id, func.count(Employee.id))
        .where(Employee.employment_status.in_(CURRENT)).group_by(Employee.department_id)).all())


def holders_by_position():
    return dict(db.session.execute(
        select(Employee.position_id, func.count(Employee.id))
        .where(Employee.employment_status.in_(CURRENT)).group_by(Employee.position_id)).all())


def vacancies(position, holders):
    if position.establishment is None:
        return None
    return position.establishment - holders.get(position.id, 0)  # negative = over establishment


# ---------------------------------------------------------------- organogram trees
@dataclass
class DeptNode:
    dept: Department
    direct: int = 0
    total: int = 0
    establishment: int = 0
    children: list = field(default_factory=list)


def department_tree(visible_ids=None):
    """Roots of the active department tree. ``visible_ids`` limits the tree (department
    heads see their own branch); a node whose parent is hidden becomes a root."""
    depts = db.session.scalars(select(Department).where(Department.status == "active")
                               .order_by(Department.name)).all()
    if visible_ids is not None:
        depts = [d for d in depts if d.id in visible_ids]
    counts = headcounts_by_department()
    est = dict(db.session.execute(
        select(Position.department_id, func.sum(Position.establishment))
        .where(Position.status == "active").group_by(Position.department_id)).all())
    nodes = {d.id: DeptNode(d, direct=counts.get(d.id, 0), establishment=int(est.get(d.id) or 0)) for d in depts}
    roots = []
    for n in nodes.values():
        parent = nodes.get(n.dept.parent_id)
        (parent.children if parent else roots).append(n)

    def total(n, seen):
        if n.dept.id in seen:
            return 0
        seen.add(n.dept.id)
        n.total = n.direct + sum(total(c, seen) for c in n.children)
        return n.total
    for r in roots:
        total(r, set())
    return roots, counts.get(None, 0)


@dataclass
class PersonNode:
    emp: Employee
    children: list = field(default_factory=list)
    size: int = 0  # everyone beneath this person


def reporting_tree(user, root_id=None, department_id=None):
    """Reporting-line tree of current employees within the user's scope."""
    stmt = emp_svc.scoped_employees(user).where(Employee.employment_status.in_(CURRENT))
    if department_id:
        stmt = stmt.where(Employee.department_id.in_(descendant_ids([department_id])))
    people = db.session.scalars(stmt.order_by(Employee.first_name, Employee.last_name)).all()
    nodes = {e.id: PersonNode(e) for e in people}
    roots = []
    for n in nodes.values():
        parent = nodes.get(n.emp.supervisor_id)
        (parent.children if parent else roots).append(n)

    def size(n, seen):
        if n.emp.id in seen:
            return 0
        seen.add(n.emp.id)
        n.size = sum(1 + size(c, seen) for c in n.children)
        return n.size
    for r in roots:
        size(r, set())
    # Most senior-looking first: people with the largest teams, then name
    roots.sort(key=lambda n: (-n.size, n.emp.first_name))
    if root_id is not None:
        found = nodes.get(root_id)
        return ([found] if found else []), []
    leaders = [r for r in roots if r.children]
    unassigned = [r for r in roots if not r.children]
    return leaders, unassigned


# ---------------------------------------------------------------- staff allocation
class AllocationError(ValueError):
    pass


def bulk_allocate(actor, employee_ids, *, department_id=None, supervisor_id=None, clear_supervisor=False,
                  effective_date=None, notes=None):
    """Move several employees at once. Every change is a 'transfer' movement in each
    employee's history plus one audit entry for the batch."""
    effective_date = effective_date or date.today()
    if not employee_ids:
        raise AllocationError("Select at least one employee.")
    if department_id is None and supervisor_id is None and not clear_supervisor:
        raise AllocationError("Choose a department or a supervisor.")
    emps = db.session.scalars(emp_svc.scoped_employees(actor).where(Employee.id.in_(employee_ids))).all()
    if len(emps) != len(set(employee_ids)):
        raise AllocationError("Some selected employees were not found.")
    if any(not e.is_current for e in emps):
        raise AllocationError("Former employees cannot be reassigned.")
    refs = {}
    if department_id is not None:
        refs["department_id"] = department_id
    if supervisor_id is not None:
        refs["supervisor_id"] = supervisor_id
    emp_svc._validate_refs(refs)
    if department_id is not None and not db.session.get(Department, department_id).is_active:
        raise AllocationError("Choose an active department.")
    changed = []
    for e in emps:
        new = {}
        if department_id is not None and e.department_id != department_id:
            new["department_id"] = department_id
            if e.position and e.position.department_id and e.position.department_id != department_id:
                new["position_id"] = None  # position belonged to the old department
        if clear_supervisor and e.supervisor_id is not None:
            new["supervisor_id"] = None
        elif supervisor_id is not None and e.supervisor_id != supervisor_id:
            if supervisor_id == e.id or emp_svc._creates_cycle(e.id, supervisor_id):
                raise AllocationError(f"{e.full_name} cannot report to the selected supervisor (circular reporting line).")
            new["supervisor_id"] = supervisor_id
        if new:
            emp_svc._record_structure_change(actor, e, "transfer", effective_date, new,
                                             notes=notes or "Bulk staff allocation")
            changed.append(e.id)
    if changed:
        audit.record("employee.bulk_allocated", details={
            "employee_ids": changed, "department_id": department_id,
            "supervisor_id": None if clear_supervisor else supervisor_id,
            "effective_date": effective_date.isoformat()})
    db.session.commit()
    return len(changed)
