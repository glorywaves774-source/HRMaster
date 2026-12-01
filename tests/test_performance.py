"""Stage 11: performance management."""
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.extensions import db
from app.models import (Appraisal, AppraisalCycle, AppraisalTemplate, AuditLog, Department, DevelopmentAction,
                        Employee, Notification, Objective, Organization)
from tests.conftest import add_employee, add_member, member_client

YEAR = date.today().year


def _main(resp):
    return resp.get_data(as_text=True).split('id="main"', 1)[1]


def _set(app, model, id_, **fields):
    with app.app_context():
        o = db.session.get(model, id_)
        for k, v in fields.items():
            setattr(o, k, v)
        db.session.commit()


def _get(app, model, id_):
    with app.app_context():
        o = db.session.get(model, id_)
        db.session.expunge(o)
        return o


def _appraisal_of(app, emp_id):
    with app.app_context():
        a = db.session.scalar(db.select(Appraisal).where(Appraisal.employee_id == emp_id))
        db.session.expunge(a)
        return a


def _plan(app, org_id, plan="professional"):
    _set(app, Organization, org_id, plan=plan)


@pytest.fixture
def perf(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _plan(app, org)
    ca.post("/app/departments/new", data={"name": "Head Office", "code": "HO"})
    with app.app_context():
        ho = db.session.scalar(db.select(Department).where(Department.code == "HO")).id
    ca.post("/app/departments/new", data={"name": "Finance", "code": "FIN", "parent_id": ho})
    with app.app_context():
        fin = db.session.scalar(db.select(Department).where(Department.code == "FIN")).id
        db.session.get(Department, fin).parent_id = ho
        db.session.commit()
    esi = add_employee(app, ca, first_name="Esi", last_name="Director", hire_date="2015-01-05", department_id=ho)
    kojo = add_employee(app, ca, first_name="Kojo", last_name="Manager", hire_date="2018-01-08", department_id=fin,
                        gender="male")
    ama = add_employee(app, ca, first_name="Ama", last_name="Officer", hire_date="2021-03-01", department_id=fin)
    newbie = add_employee(app, ca, first_name="New", last_name="Joiner", hire_date=f"{YEAR}-12-01",
                          department_id=fin)
    u_esi = add_member(app, org, "esi@alpha.example.com", "department_head")
    u_kojo = add_member(app, org, "kojo@alpha.example.com", "supervisor")
    _set(app, Employee, esi, user_id=u_esi)
    _set(app, Employee, kojo, user_id=u_kojo)
    _set(app, Employee, ama, user_id=two_tenants["emp_a"], supervisor_id=kojo)
    _set(app, Department, ho, head_employee_id=esi)
    _set(app, Department, fin, head_employee_id=kojo)
    r = ca.post("/app/performance/templates/load-default", follow_redirects=True)
    assert b"Standard annual appraisal template added" in r.data
    with app.app_context():
        tpl = db.session.scalar(db.select(AppraisalTemplate)).id
    return {**two_tenants, "ho": ho, "fin": fin, "esi": esi, "kojo": kojo, "ama": ama, "newbie": newbie, "tpl": tpl,
            "c_ama": member_client(app, "efua@alpha.example.com"), "c_kojo": member_client(app, "kojo@alpha.example.com"),
            "c_esi": member_client(app, "esi@alpha.example.com")}


def make_cycle(ca, tpl, name=f"{YEAR} Annual appraisal", **over):
    data = {"name": name, "template_id": str(tpl), "period_start": f"{YEAR}-01-01", "period_end": f"{YEAR}-12-31",
            "department_id": "", "min_service_months": "3"}
    data.update(over)
    r = ca.post("/app/performance/cycles/new", data=data)
    assert r.status_code == 302, r.get_data(as_text=True)[:3000]
    return int(r.headers["Location"].rstrip("/").split("/")[-1])


def ratings(prefix, a, obj_vals, comp_val, extra=None):
    data = {f"{prefix}obj-{o.id}": str(v) for o, v in zip(a.objectives, obj_vals)}
    for i in range(8):
        data[f"{prefix}comp-{i}"] = str(comp_val)
    data.update(extra or {})
    return data


def _objectives(app, aid):
    with app.app_context():
        a = db.session.get(Appraisal, aid)
        objs = list(a.objectives)
        for o in objs:
            db.session.expunge(o)
        return objs


class _A:
    def __init__(self, objectives):
        self.objectives = objectives


# ---------------------------------------------------------------- plan & templates
def test_plan_gate(app, two_tenants):
    ca = two_tenants["client_a"]
    assert ca.get("/app/performance/").status_code == 402
    assert b'href="/app/performance/"' not in ca.get("/app/").data


def test_template_rules(app, perf):
    ca = perf["client_a"]
    r = ca.post("/app/performance/templates/new", data={"name": "Objectives only?", "objectives_weight": "70",
                                                       "competencies": "", "min_objectives": "2", "max_objectives": "5"})
    assert b"Add at least one competency" in r.data
    r = ca.post("/app/performance/templates/new", data={
        "name": "Clinical staff", "objectives_weight": "50", "min_objectives": "2", "max_objectives": "5",
        "competencies": "Patient care | Safe, respectful care\nClinical knowledge\nPatient care", "self_assessment": "y"},
        follow_redirects=True)
    assert b"Template saved" in r.data
    with app.app_context():
        t = db.session.scalar(db.select(AppraisalTemplate).where(AppraisalTemplate.name == "Clinical staff"))
        assert [c["name"] for c in t.competencies] == ["Patient care", "Clinical knowledge"]
        assert t.second_review is False and t.competencies_weight == 50
    assert b"already exists" in ca.post("/app/performance/templates/load-default", follow_redirects=True).data


# ---------------------------------------------------------------- the full review chain
def test_full_appraisal_chain_and_scoring(app, perf):
    ca, c_ama, c_kojo, c_esi = perf["client_a"], perf["c_ama"], perf["c_kojo"], perf["c_esi"]
    cid = make_cycle(ca, perf["tpl"], objectives_due=f"{YEAR}-02-28")
    page = _main(ca.get(f"/app/performance/cycles/{cid}"))
    assert "Who will be included (3)" in page and "Ama Officer" in page and "New Joiner" not in page
    r = ca.post(f"/app/performance/cycles/{cid}/launch", follow_redirects=True)
    assert b"3 appraisals created" in r.data
    a = _appraisal_of(app, perf["ama"])
    assert a.reviewer_id == perf["kojo"] and a.second_reviewer_id == perf["esi"] and a.stage == "objectives"
    assert a.position_title is None and a.department_name == "Finance"
    with app.app_context():
        assert db.session.scalar(db.select(Notification).where(Notification.user_id == perf["emp_a"],
                                                               Notification.title.like("Your % has started")))
        assert db.session.scalar(db.select(Notification).where(Notification.title.like("%1 team member to appraise")))
    url = f"/app/performance/appraisals/{a.id}"
    # objectives: employee proposes, manager agrees (weights must total 100)
    for title, w in (("Close books in 5 days", 50), ("Clear supplier backlog", 30), ("Train 2 juniors", 10)):
        c_ama.post(f"{url}/objectives", data={"obj-title": title, "obj-measure": "", "obj-target": "", "obj-weight": w})
    c_ama.post(f"{url}/send-objectives")
    with app.app_context():
        assert db.session.scalar(db.select(Notification).where(Notification.title == "Ama Officer proposed objectives"))
    r = c_kojo.post(f"{url}/agree", follow_redirects=True)
    assert b"add up to 90%" in r.data
    last = _objectives(app, a.id)[-1]
    c_kojo.post(f"{url}/objectives/{last.id}", data={"obj-title": "Train 2 juniors", "obj-weight": "20"})
    assert b"Objectives agreed" in c_kojo.post(f"{url}/agree", follow_redirects=True).data
    assert _get(app, Appraisal, a.id).stage == "self_assessment"
    # employee can no longer change objectives
    r = c_ama.post(f"{url}/objectives", data={"obj-title": "Sneaky", "obj-weight": "0"}, follow_redirects=True)
    assert b"self-assessment stage" in r.data
    # self-assessment
    objs = _A(_objectives(app, a.id))
    r = c_ama.post(f"{url}/self", data={"submit": "1", "self_summary": "Good year"}, follow_redirects=True)
    assert b"Give every rating" in r.data
    c_ama.post(f"{url}/self", data=ratings("self-", objs, [5, 5, 4], 4, {"submit": "1", "self_summary": "Great year"}))
    assert _get(app, Appraisal, a.id).stage == "manager_review"
    # employee can't do the manager review; can't see it either
    r = c_ama.post(f"{url}/review", data=ratings("mgr-", objs, [5, 5, 5], 5, {"submit": "1", "manager_summary": "x"}),
                   follow_redirects=True)
    assert b"can&#39;t do this" in r.data or b"can't do this" in r.data
    # manager review
    r = c_kojo.post(f"{url}/review", data=ratings("mgr-", objs, [5, 4, 3], 4, {"submit": "1"}), follow_redirects=True)
    assert b"Write an overall comment" in r.data
    c_kojo.post(f"{url}/review", data=ratings("mgr-", objs, [5, 4, 3], 4, {
        "submit": "1", "manager_summary": "Reliable and improving.", "strengths": "Accuracy",
        "improvements": "Delegation", "recommendation": "increment"}))
    a = _get(app, Appraisal, a.id)
    # objectives (50×5 + 30×4 + 20×3)/100 = 4.30; competencies 4.00; overall 0.6×4.30 + 0.4×4.00 = 4.18
    assert a.objective_score == D("4.30") and a.competency_score == D("4.00") and a.overall_score == D("4.18")
    assert a.stage == "second_review"
    emp_view = _main(c_ama.get(url))
    assert "Reliable and improving." not in emp_view and "visible when the appraisal is completed" in emp_view
    # development plan by the manager is not allowed after he has submitted? (still allowed until completion)
    c_kojo.post(f"{url}/development", data={"dev-need": "Advanced Excel", "dev-action_type": "training",
                                            "dev-action": "GIMPA short course", "dev-due_date": ""})
    # second reviewer endorses
    c_esi.post(f"{url}/second", data={"second_comment": "Agree with the manager.", "submit": "1"})
    assert _get(app, Appraisal, a.id).stage == "hr_review"
    # HR calibrates: changing the rating needs a reason
    r = ca.post(f"{url}/complete", data={"done-final_rating": "5", "done-reason": "", "done-comment": ""},
                follow_redirects=True)
    assert b"Explain why the final rating differs" in r.data
    ca.post(f"{url}/complete", data={"done-final_rating": "5", "done-reason": "Led the ERP migration",
                                     "done-comment": "Well done."})
    a = _get(app, Appraisal, a.id)
    assert a.stage == "completed" and a.final_rating == 5 and a.calibration_reason == "Led the ERP migration"
    emp_view = _main(c_ama.get(url))
    assert "Outstanding" in emp_view and "Reliable and improving." in emp_view and "Led the ERP" not in emp_view
    c_ama.post(f"{url}/acknowledge", data={"comment": "Thank you."})
    assert _get(app, Appraisal, a.id).acknowledged_at is not None
    with app.app_context():
        d = db.session.scalar(db.select(DevelopmentAction))
    c_ama.post(f"{url}/development/{d.id}/status", data={"status": "in_progress"})
    assert _get(app, DevelopmentAction, d.id).status == "in_progress"
    # reporting
    stats = _main(ca.get(f"/app/performance/cycles/{cid}"))
    assert "33%" in stats and "1 of 3" in stats
    csv_text = ca.get(f"/app/performance/cycles/{cid}/results.csv").get_data(as_text=True)
    assert "Ama Officer" in csv_text and "4.18" in csv_text and "Outstanding" in csv_text and "Salary increment" in csv_text
    hist = ca.get(f"/app/employees/{perf['ama']}?tab=history").get_data(as_text=True)
    assert "Performance history" in hist and "5 · Outstanding" in hist
    assert ca.get(f"{url}/print").status_code == 200
    with app.app_context():
        assert db.session.scalar(db.select(AuditLog).where(AuditLog.action == "performance.appraisal_completed")
                                 ).details["calibrated"] is True


def test_returns_and_self_service_edge_cases(app, perf):
    ca, c_ama, c_kojo, c_esi = perf["client_a"], perf["c_ama"], perf["c_kojo"], perf["c_esi"]
    cid = make_cycle(ca, perf["tpl"])
    ca.post(f"/app/performance/cycles/{cid}/launch")
    a = _appraisal_of(app, perf["ama"])
    url = f"/app/performance/appraisals/{a.id}"
    for t, w in (("A", 40), ("B", 30), ("C", 30)):
        c_kojo.post(f"{url}/objectives", data={"obj-title": t, "obj-weight": w})
    c_kojo.post(f"{url}/agree")
    # manager returns to objectives with a note
    r = c_kojo.post(f"{url}/return", data={"note": ""}, follow_redirects=True)
    assert b"Say what needs to change" in r.data
    c_kojo.post(f"{url}/return", data={"note": "Add a customer objective"})
    a = _get(app, Appraisal, a.id)
    assert a.stage == "objectives" and a.return_note == "Add a customer objective"
    c_kojo.post(f"{url}/agree")
    objs = _A(_objectives(app, a.id))
    c_ama.post(f"{url}/self", data=ratings("self-", objs, [3, 3, 3], 3, {"submit": "1"}))
    c_kojo.post(f"{url}/review", data=ratings("mgr-", objs, [3, 3, 3], 3, {"submit": "1", "manager_summary": "OK"}))
    c_esi.post(f"{url}/return", data={"note": "Ratings look too low"})
    assert _get(app, Appraisal, a.id).stage == "manager_review"
    c_kojo.post(f"{url}/review", data=ratings("mgr-", objs, [4, 4, 4], 4, {"submit": "1", "manager_summary": "Better"}))
    c_esi.post(f"{url}/second", data={"submit": "1"})
    ca.post(f"{url}/return", data={"note": "Department head please comment"})
    assert _get(app, Appraisal, a.id).stage == "second_review"
    # Kojo's own appraisal: reviewer is Esi (department head of the parent), no second reviewer;
    # Esi's appraisal: no line manager → HR reviews.
    k = _appraisal_of(app, perf["kojo"])
    assert k.reviewer_id == perf["esi"] and k.second_reviewer_id is None
    e = _appraisal_of(app, perf["esi"])
    assert e.reviewer_id is None
    # an employee without a login skips self-assessment automatically
    _set(app, Employee, perf["esi"], user_id=None)
    eurl = f"/app/performance/appraisals/{e.id}"
    for t, w in (("X", 50), ("Y", 30), ("Z", 20)):
        ca.post(f"{eurl}/objectives", data={"obj-title": t, "obj-weight": w})
    ca.post(f"{eurl}/agree")
    assert _get(app, Appraisal, e.id).stage == "manager_review"
    eobjs = _A(_objectives(app, e.id))
    ca.post(f"{eurl}/review", data=ratings("mgr-", eobjs, [4, 4, 4], 3, {"submit": "1", "manager_summary": "HR review"}))
    assert _get(app, Appraisal, e.id).stage == "hr_review"  # no second reviewer for Esi
    ca.post(f"{eurl}/complete", data={"done-final_rating": "", "done-reason": "", "done-comment": ""})
    e = _get(app, Appraisal, e.id)
    assert e.stage == "completed" and e.final_rating == 4 and e.calibration_reason is None  # 0.6×4 + 0.4×3 = 3.6 → 4


def test_hr_cannot_complete_own_and_closing_freezes(app, perf):
    ca = perf["client_a"]
    me = add_employee(app, ca, first_name="Admin", last_name="Self", hire_date="2019-01-07", department_id=perf["fin"])
    _set(app, Employee, me, user_id=perf["admin_a"], supervisor_id=perf["kojo"])
    cid = make_cycle(ca, perf["tpl"])
    ca.post(f"/app/performance/cycles/{cid}/launch")
    a = _appraisal_of(app, me)
    _set(app, Appraisal, a.id, stage="hr_review", overall_score=D("3.5"))
    r = ca.post(f"/app/performance/appraisals/{a.id}/complete", data={"done-final_rating": "", "done-reason": ""},
                follow_redirects=True)
    assert b"can&#39;t do this" in r.data or b"can't do this" in r.data
    assert _get(app, Appraisal, a.id).stage == "hr_review"
    r = ca.post(f"/app/performance/cycles/{cid}/close", follow_redirects=True)
    assert b"now read-only" in r.data
    ama = _appraisal_of(app, perf["ama"])
    r = perf["c_kojo"].post(f"/app/performance/appraisals/{ama.id}/objectives", data={"obj-title": "Late", "obj-weight": "10"},
                            follow_redirects=True)
    assert b"cycle is closed" in r.data
    assert b"read-only" in perf["c_kojo"].get(f"/app/performance/appraisals/{ama.id}").data


def test_permissions_and_isolation(app, perf):
    ca, cb = perf["client_a"], perf["client_b"]
    cid = make_cycle(ca, perf["tpl"])
    ca.post(f"/app/performance/cycles/{cid}/launch")
    a = _appraisal_of(app, perf["ama"])
    url = f"/app/performance/appraisals/{a.id}"
    add_member(app, perf["org_a"], "peer@alpha.example.com", "employee")
    peer = member_client(app, "peer@alpha.example.com")
    assert peer.get(url).status_code == 404
    assert peer.get("/app/performance/cycles").status_code == 403
    assert perf["c_ama"].get("/app/performance/cycles").status_code == 403
    assert perf["c_ama"].get(f"/app/performance/cycles/{cid}/results.csv").status_code == 403
    assert perf["c_kojo"].get(url).status_code == 200  # reviewer
    assert perf["c_esi"].get(url).status_code == 200  # second reviewer
    _plan(app, perf["org_b"])
    for u in (url, f"/app/performance/cycles/{cid}", f"/app/performance/templates/{perf['tpl']}/edit",
              f"/app/performance/cycles/{cid}/results.csv"):
        assert cb.get(u).status_code == 404, u
    assert cb.post(f"{url}/agree").status_code == 404
    # template in use can't be changed
    r = ca.post(f"/app/performance/templates/{perf['tpl']}/edit", data={"name": "Changed", "objectives_weight": "10",
                                                                         "competencies": "X"}, follow_redirects=True)
    assert b"used by a launched cycle" in r.data
    with app.app_context():
        assert db.session.get(AppraisalTemplate, perf["tpl"]).name == "Standard annual appraisal"


def test_pages_render(app, perf):
    ca = perf["client_a"]
    cid = make_cycle(ca, perf["tpl"])
    assert ca.get(f"/app/performance/cycles/{cid}/edit").status_code == 200
    ca.post(f"/app/performance/cycles/{cid}/launch")
    a = _appraisal_of(app, perf["ama"])
    for c, urls in ((ca, ("/app/performance/", "/app/performance/cycles", "/app/performance/cycles/new",
                          f"/app/performance/cycles/{cid}", f"/app/performance/cycles/{cid}?stage=objectives",
                          "/app/performance/templates", "/app/performance/templates/new",
                          f"/app/performance/templates/{perf['tpl']}/edit", f"/app/performance/appraisals/{a.id}",
                          f"/app/performance/appraisals/{a.id}/print", "/app/")),
                    (perf["c_kojo"], ("/app/performance/", "/app/performance/team", f"/app/performance/appraisals/{a.id}")),
                    (perf["c_ama"], ("/app/performance/", f"/app/performance/appraisals/{a.id}"))):
        for u in urls:
            assert c.get(u).status_code == 200, u
    assert perf["c_ama"].get(f"/app/performance/appraisals/{a.id}/print").status_code == 404  # not completed
    assert "Your turn" in _main(perf["c_kojo"].get("/app/performance/team"))
