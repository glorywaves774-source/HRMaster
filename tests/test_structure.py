"""Stage 5: organization structure — grades, establishment, hierarchy scope, organogram, allocation."""
import re

import pytest

from app.extensions import db
from app.models import AuditLog, Department, Employee, EmployeeMovement, JobGrade, Position
from tests.conftest import add_employee, add_member, make_department, make_position, member_client


def _dept(app, code):
    with app.app_context():
        return db.session.scalar(db.select(Department.id).where(Department.code == code))


def _set_parent(client, dept_id, name, code, parent_id, head=""):
    r = client.post(f"/app/departments/{dept_id}/edit", data={"name": name, "code": code, "parent_id": str(parent_id),
                                                              "head_employee_id": str(head), "description": ""})
    assert r.status_code == 302


def _link_login(app, org_id, emp_id, email, role):
    uid = add_member(app, org_id, email, role)
    with app.app_context():
        db.session.get(Employee, emp_id).user_id = uid
        db.session.commit()
    return member_client(app, email)


@pytest.fixture
def tree(app, two_tenants):
    """Alpha School: Academics → {Science → Labs, Languages}; Finance (separate branch)."""
    ca = two_tenants["client_a"]
    for name, code in (("Academics", "ACAD"), ("Science", "SCI"), ("Labs", "LAB"), ("Languages", "LANG"), ("Finance", "FIN")):
        make_department(ca, name, code)
    ids = {c: _dept(app, c) for c in ("ACAD", "SCI", "LAB", "LANG", "FIN")}
    _set_parent(ca, ids["SCI"], "Science", "SCI", ids["ACAD"])
    _set_parent(ca, ids["LAB"], "Labs", "LAB", ids["SCI"])
    _set_parent(ca, ids["LANG"], "Languages", "LANG", ids["ACAD"])
    people = {
        "dean": add_employee(app, ca, first_name="Dean", last_name="Academic", department_id=ids["ACAD"]),
        "sci_head": add_employee(app, ca, first_name="Sci", last_name="Head", department_id=ids["SCI"]),
        "lab_tech": add_employee(app, ca, first_name="Lab", last_name="Tech", department_id=ids["LAB"]),
        "linguist": add_employee(app, ca, first_name="Ling", last_name="Uist", department_id=ids["LANG"]),
        "bursar": add_employee(app, ca, first_name="Bur", last_name="Sar", department_id=ids["FIN"]),
    }
    _set_parent(ca, ids["ACAD"], "Academics", "ACAD", "", head=people["dean"])
    _set_parent(ca, ids["SCI"], "Science", "SCI", ids["ACAD"], head=people["sci_head"])
    return {**two_tenants, "d": ids, "p": people}


# ---------------------------------------------------------------- hierarchy scope
def test_department_head_sees_all_sub_departments(app, tree):
    dean = _link_login(app, tree["org_a"], tree["p"]["dean"], "dean@alpha.example.com", "department_head")
    html = dean.get("/app/employees/").get_data(as_text=True)
    for name in ("Sci Head", "Lab Tech", "Ling Uist", "Dean Academic"):
        assert name in html, name
    assert "Bur Sar" not in html
    sci = _link_login(app, tree["org_a"], tree["p"]["sci_head"], "sci@alpha.example.com", "department_head")
    html = sci.get("/app/employees/").get_data(as_text=True)
    assert "Lab Tech" in html and "Ling Uist" not in html and "Dean Academic" not in html


def test_department_detail_visibility(app, tree):
    ca, d = tree["client_a"], tree["d"]
    html = ca.get(f"/app/departments/{d['LAB']}").get_data(as_text=True)
    assert "Lab Tech" in html and "Academics" in html and "Science" in html  # breadcrumb trail
    sci = _link_login(app, tree["org_a"], tree["p"]["sci_head"], "sci@alpha.example.com", "department_head")
    assert sci.get(f"/app/departments/{d['SCI']}").status_code == 200
    assert sci.get(f"/app/departments/{d['LAB']}").status_code == 200
    assert sci.get(f"/app/departments/{d['ACAD']}").status_code == 404
    assert sci.get(f"/app/departments/{d['FIN']}").status_code == 404


def test_department_totals_include_sub_units(app, tree):
    html = tree["client_a"].get(f"/app/departments/{tree['d']['ACAD']}").get_data(as_text=True)
    assert "4 including sub-departments" in html


# ---------------------------------------------------------------- organogram
def _nesting(html, outer, inner):
    """True if `inner` appears inside the <li> that contains `outer` (connected chart)."""
    i = html.index(outer)
    j = html.index(inner)
    depth = html[i:j].count("<ul>") - html[i:j].count("</ul>")
    return j > i and depth >= 1


def test_department_chart_renders_hierarchy(app, tree):
    html = tree["client_a"].get("/app/org-chart").get_data(as_text=True)
    assert 'class="org-tree"' in html
    assert _nesting(html, ">Academics<", ">Science<") and _nesting(html, ">Science<", ">Labs<")
    assert not _nesting(html, ">Academics<", ">Finance<") or html.index(">Finance<") < html.index(">Academics<")
    assert "Dean Academic" in html  # head shown on the card
    lst = tree["client_a"].get("/app/org-chart?layout=list").get_data(as_text=True)
    assert 'class="org-list"' in lst and "<details open>" in lst


def test_department_chart_limited_to_heads_branch(app, tree):
    sci = _link_login(app, tree["org_a"], tree["p"]["sci_head"], "sci@alpha.example.com", "department_head")
    html = sci.get("/app/org-chart").get_data(as_text=True)
    assert ">Science<" in html and ">Labs<" in html
    assert ">Academics<" not in html and ">Finance<" not in html and ">Languages<" not in html


def test_reporting_chart_and_depth_limit(app, tree):
    ca, p = tree["client_a"], tree["p"]
    # chain: dean ← sci_head ← lab_tech ← extra1 ← extra2 (depth 5)
    for emp, sup in ((p["sci_head"], p["dean"]), (p["lab_tech"], p["sci_head"])):
        ca.post("/app/employees/allocate", data={"employee_ids": emp, "supervisor_id": sup, "department_id": "",
                                                 "effective_date": "2026-01-05"})
    e1 = add_employee(app, ca, first_name="Extra", last_name="One", supervisor_id=p["lab_tech"])
    add_employee(app, ca, first_name="Extra", last_name="Two", supervisor_id=e1)
    html = ca.get("/app/org-chart?view=people").get_data(as_text=True).split('class="org-scroll"', 1)[1].split('toast-region', 1)[0]
    assert _nesting(html, "Dean Academic", "Sci Head") and _nesting(html, "Sci Head", "Lab Tech")
    assert "Extra One" not in html and "+2 more in Lab" in html  # depth limit 3 → link to focus
    focus = ca.get(f"/app/org-chart?view=people&root={p['lab_tech']}").get_data(as_text=True)
    assert "Extra One" in focus and "Extra Two" in focus and "Dean Academic" not in focus.split("org-scroll", 1)[1]
    # people with no supervisor and no reports are listed separately
    assert "No reporting line" in html and "Bur Sar" in html


def test_supervisor_sees_only_own_reporting_line(app, tree):
    ca, p = tree["client_a"], tree["p"]
    ca.post("/app/employees/allocate", data={"employee_ids": [p["lab_tech"], p["linguist"]], "supervisor_id": p["sci_head"],
                                             "department_id": "", "effective_date": "2026-01-05"})
    sup = _link_login(app, tree["org_a"], tree["p"]["bursar"], "bur@alpha.example.com", "supervisor")
    html = sup.get("/app/org-chart").get_data(as_text=True)  # no departments → falls back to people view
    assert "Reporting lines" in html and "Lab Tech" not in html and "Sci Head" not in html


# ---------------------------------------------------------------- grades & establishment
def test_grades_crud_and_salary_band_permissions(app, tree):
    ca = tree["client_a"]
    r = ca.post("/app/grades/new", data={"code": "gs-7", "name": "Senior Officer", "level": 7,
                                         "min_salary": "4000", "max_salary": "3000", "description": ""})
    assert r.status_code == 200 and b"greater than or equal" in r.data
    r = ca.post("/app/grades/new", data={"code": "gs-7", "name": "Senior Officer", "level": 7,
                                         "min_salary": "4000", "max_salary": "6000", "description": ""})
    assert r.status_code == 302
    r = ca.post("/app/grades/new", data={"code": "GS-7", "name": "Dup", "level": 1, "description": ""})
    assert b"already exists" in r.data
    with app.app_context():
        g = db.session.scalars(db.select(JobGrade)).one()
        assert g.code == "GS-7" and str(g.min_salary) == "4000.00"
    assert "4,000.00" in ca.get("/app/grades").get_data(as_text=True)
    add_member(app, tree["org_a"], "hro@alpha.example.com", "hr_officer")
    hro = member_client(app, "hro@alpha.example.com")
    html = hro.get("/app/grades").get_data(as_text=True)
    assert "GS-7" in html and "4,000.00" not in html and "Salary band" not in html
    assert hro.get("/app/grades/new").status_code == 403
    ca.post(f"/app/grades/{g.id}/archive")
    with app.app_context():
        assert db.session.get(JobGrade, g.id).status == "archived"


def test_salary_outside_band_is_flagged(app, tree):
    ca = tree["client_a"]
    ca.post("/app/grades/new", data={"code": "T1", "name": "Teacher I", "level": 1, "min_salary": "3000",
                                     "max_salary": "4000", "description": ""})
    with app.app_context():
        gid = db.session.scalar(db.select(JobGrade.id))
    make_position(ca, "Teacher", tree["d"]["LANG"], grade_id=gid)
    with app.app_context():
        pid = db.session.scalar(db.select(Position.id).where(Position.title == "Teacher"))
    low = add_employee(app, ca, first_name="Low", department_id=tree["d"]["LANG"], position_id=pid, basic_salary="2500")
    ok = add_employee(app, ca, first_name="Okay", department_id=tree["d"]["LANG"], position_id=pid, basic_salary="3500")
    assert "Below grade T1 band" in ca.get(f"/app/employees/{low}").get_data(as_text=True)
    assert "grade T1 band" not in ca.get(f"/app/employees/{ok}").get_data(as_text=True)


def test_establishment_and_vacancies(app, tree):
    ca, d = tree["client_a"], tree["d"]
    make_position(ca, "Science Teacher", d["SCI"], establishment=3)
    make_position(ca, "Lab Assistant", d["LAB"], establishment=1)
    with app.app_context():
        st_id = db.session.scalar(db.select(Position.id).where(Position.title == "Science Teacher"))
        la_id = db.session.scalar(db.select(Position.id).where(Position.title == "Lab Assistant"))
    add_employee(app, ca, first_name="T1", department_id=d["SCI"], position_id=st_id)
    add_employee(app, ca, first_name="A1", department_id=d["LAB"], position_id=la_id)
    add_employee(app, ca, first_name="A2", department_id=d["LAB"], position_id=la_id)
    html = ca.get("/app/positions").get_data(as_text=True)
    assert "2 vacant" in html and "1 over" in html
    vac = ca.get("/app/positions?vacant=1").get_data(as_text=True)
    assert "Science Teacher" in vac and "Lab Assistant" not in vac
    r = ca.post("/app/positions/new", data={"title": "Bad", "department_id": "", "grade_id": "", "establishment": "-1",
                                            "description": ""})
    assert r.status_code == 200
    dept = ca.get(f"/app/departments/{d['SCI']}").get_data(as_text=True)
    assert "2 vacant" in dept


# ---------------------------------------------------------------- staff allocation
def test_bulk_allocation_moves_staff_and_records_history(app, tree):
    ca, p, d = tree["client_a"], tree["p"], tree["d"]
    make_position(ca, "Linguist", d["LANG"])
    with app.app_context():
        pos = db.session.scalar(db.select(Position.id).where(Position.title == "Linguist"))
        db.session.get(Employee, p["linguist"]).position_id = pos
        db.session.commit()
    r = ca.post("/app/employees/allocate", data={"employee_ids": [p["linguist"], p["bursar"]], "department_id": d["SCI"],
                                                 "supervisor_id": p["sci_head"], "effective_date": "2026-02-01",
                                                 "notes": "Restructure", "next": "/app/employees/?q=x"})
    assert r.status_code == 302 and r.headers["Location"] == "/app/employees/?q=x"
    with app.app_context():
        ling = db.session.get(Employee, p["linguist"])
        assert ling.department_id == d["SCI"] and ling.supervisor_id == p["sci_head"]
        assert ling.position_id is None  # position belonged to the old department
        mv = db.session.scalars(db.select(EmployeeMovement).where(EmployeeMovement.employee_id == p["linguist"],
                                                                  EmployeeMovement.movement_type == "transfer")).one()
        assert mv.from_department_id == d["LANG"] and mv.to_department_id == d["SCI"] and mv.notes == "Restructure"
        log = db.session.scalars(db.select(AuditLog).where(AuditLog.action == "employee.bulk_allocated")).one()
        assert sorted(log.details["employee_ids"]) == sorted([p["linguist"], p["bursar"]])
    # Remove supervisor
    ca.post("/app/employees/allocate", data={"employee_ids": p["bursar"], "supervisor_id": "none", "department_id": "",
                                             "effective_date": "2026-03-01"})
    with app.app_context():
        assert db.session.get(Employee, p["bursar"]).supervisor_id is None


def test_bulk_allocation_validation(app, tree):
    ca, p, d = tree["client_a"], tree["p"], tree["d"]
    ca.post("/app/employees/allocate", data={"employee_ids": p["sci_head"], "supervisor_id": p["dean"],
                                             "department_id": "", "effective_date": "2026-01-01"})
    r = ca.post("/app/employees/allocate", follow_redirects=True,
                data={"employee_ids": p["dean"], "supervisor_id": p["sci_head"], "department_id": "", "effective_date": "2026-01-01"})
    assert b"circular reporting line" in r.data
    r = ca.post("/app/employees/allocate", follow_redirects=True,
                data={"employee_ids": [], "department_id": d["FIN"], "supervisor_id": "", "effective_date": "2026-01-01"})
    assert b"Select at least one employee" in r.data
    r = ca.post("/app/employees/allocate", follow_redirects=True,
                data={"employee_ids": p["dean"], "department_id": "", "supervisor_id": "", "effective_date": "2026-01-01"})
    assert b"Choose a department or a supervisor" in r.data
    ca.post(f"/app/employees/{p['bursar']}/status", data={"action": "resignation", "effective_date": "2026-01-31"})
    r = ca.post("/app/employees/allocate", follow_redirects=True,
                data={"employee_ids": p["bursar"], "department_id": d["SCI"], "supervisor_id": "", "effective_date": "2026-02-01"})
    assert b"Former employees cannot be reassigned" in r.data
    with app.app_context():
        assert db.session.get(Employee, p["dean"]).supervisor_id is None
    # open redirect via "next" is ignored
    r = ca.post("/app/employees/allocate", data={"employee_ids": p["dean"], "department_id": d["FIN"], "supervisor_id": "",
                                                 "effective_date": "2026-01-01", "next": "https://evil.example"})
    assert "evil.example" not in r.headers["Location"]


def test_bulk_allocation_permissions(app, tree):
    dean = _link_login(app, tree["org_a"], tree["p"]["dean"], "dean@alpha.example.com", "department_head")
    r = dean.post("/app/employees/allocate", data={"employee_ids": tree["p"]["lab_tech"], "department_id": tree["d"]["FIN"],
                                                   "effective_date": "2026-01-01"})
    assert r.status_code == 403
    assert "data-bulk-bar" not in dean.get("/app/employees/").get_data(as_text=True)


# ---------------------------------------------------------------- isolation
def test_structure_isolation(app, tree):
    cb = tree["client_b"]
    d, p = tree["d"], tree["p"]
    tree["client_a"].post("/app/grades/new", data={"code": "A1", "name": "Alpha grade", "level": 1, "description": ""})
    with app.app_context():
        gid = db.session.scalar(db.select(JobGrade.id))
    for path in (f"/app/departments/{d['ACAD']}", f"/app/grades/{gid}/edit", f"/app/org-chart?view=people&root={p['dean']}"):
        r = cb.get(path)
        assert r.status_code == 404 or "Dean Academic" not in r.get_data(as_text=True), path
    for path in ("/app/org-chart", "/app/org-chart?view=people", "/app/grades", "/app/positions"):
        body = cb.get(path).get_data(as_text=True)
        assert "Academics" not in body and "Dean Academic" not in body and "Alpha grade" not in body, path
    assert cb.post(f"/app/grades/{gid}/archive").status_code == 404
    r = cb.post("/app/employees/allocate", follow_redirects=True,
                data={"employee_ids": p["dean"], "department_id": "", "supervisor_id": "none", "effective_date": "2026-01-01"})
    assert b"not found" in r.data
    # cannot attach another tenant's grade to a position
    r = cb.post("/app/positions/new", data={"title": "X", "department_id": "", "grade_id": gid, "establishment": "",
                                            "description": ""})
    assert r.status_code == 200 and b"Not a valid choice" in r.data
