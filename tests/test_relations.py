"""Stage 13: employee relations — confidential disciplinary and grievance cases."""
import html
import io
from datetime import date, datetime, timedelta, timezone

import pytest

from app.extensions import db
from app.models import (AuditLog, CaseAccess, CaseEvent, ERCase, Employee, Notification, Organization, User)
from app.services import relations as svc
from tests.conftest import add_employee, add_member, member_client

TODAY = date.today()
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")
SIGN = {"signatory_name": "Ama Asante", "signatory_title": "Head of HR"}


def _main(resp):
    return resp.get_data(as_text=True).split('id="main"', 1)[1]


def _flashes(resp):
    return html.unescape(resp.get_data(as_text=True))


def _set(app, model, id_, **fields):
    with app.app_context():
        o = db.session.get(model, id_)
        for k, v in fields.items():
            setattr(o, k, v)
        db.session.commit()


def _case(app, cid):
    with app.app_context():
        c = db.session.scalar(db.select(ERCase).where(ERCase.id == cid).execution_options(skip_tenant_filter=True))
        db.session.expunge(c)
        return c


def _count(app, model, *where):
    with app.app_context():
        return len(db.session.scalars(db.select(model).where(*where).execution_options(skip_tenant_filter=True)).all())


def _events(app, cid):
    with app.app_context():
        rows = db.session.scalars(db.select(CaseEvent).where(CaseEvent.case_id == cid).order_by(CaseEvent.id)
                                  .execution_options(skip_tenant_filter=True)).all()
        return [(e.kind, e.shared, e.body, e.letter, e.id, e.file_id) for e in rows]


def _p(prefix, **kw):
    return {f"{prefix}-{k}": v for k, v in kw.items()}


def open_case(client, employee_id, kind="disciplinary", **over):
    data = {"kind": kind, "employee_id": str(employee_id), "category": "dishonesty" if kind == "disciplinary" else "pay",
            "severity": "serious", "title": "Fuel card used for a private vehicle",
            "summary": "On 3 November the fuel card for GT 4410-22 was used at Shell Spintex for a private car.",
            "incident_date": (TODAY - timedelta(days=10)).isoformat(), "respondent_id": ""}
    data.update(over)
    r = client.post(f"/app/relations/cases/new?kind={kind}", data=data)
    assert r.status_code == 302, _main(r)[:3000]
    return int(r.headers["Location"].rstrip("/").split("/")[-1])


@pytest.fixture
def er(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _set(app, Organization, org, plan="business")
    kojo = add_employee(app, ca, first_name="Kojo", last_name="Manager", hire_date="2018-01-08", gender="male")
    efua = add_employee(app, ca, first_name="Efua", last_name="Mensah", hire_date="2021-03-01")
    yaw = add_employee(app, ca, first_name="Yaw", last_name="Boateng", hire_date="2022-03-01", gender="male")
    abena = add_employee(app, ca, first_name="Abena", last_name="Hr", hire_date="2019-03-01")
    u_kojo = add_member(app, org, "kojo@alpha.example.com", "supervisor")
    u_hr2 = add_member(app, org, "abena@alpha.example.com", "hr_manager")
    _set(app, Employee, kojo, user_id=u_kojo)
    _set(app, Employee, efua, user_id=two_tenants["emp_a"], supervisor_id=kojo)
    _set(app, Employee, yaw, supervisor_id=kojo)
    _set(app, Employee, abena, user_id=u_hr2)
    return {**two_tenants, "kojo": kojo, "efua": efua, "yaw": yaw, "abena": abena, "u_kojo": u_kojo, "u_hr2": u_hr2,
            "c_efua": member_client(app, "efua@alpha.example.com"),
            "c_kojo": member_client(app, "kojo@alpha.example.com"),
            "c_hr2": member_client(app, "abena@alpha.example.com")}


# ---------------------------------------------------------------- plan gate
def test_relations_needs_business_plan(app, two_tenants):
    _set(app, Organization, two_tenants["org_a"], plan="professional")
    ca = two_tenants["client_a"]
    r = ca.get("/app/relations/")
    assert r.status_code == 402 and "part of the Business plan" in _main(r)
    assert ca.get("/app/me/cases").status_code == 402
    page = ca.get("/app/").get_data(as_text=True)
    assert "/app/relations/" not in page and "/app/me/cases" not in page


def test_nav_and_overview(app, er):
    page = er["client_a"].get("/app/relations/").get_data(as_text=True)
    assert 'href="/app/relations/warnings"' in page and "Everything here is confidential" in page
    emp_page = er["c_efua"].get("/app/").get_data(as_text=True)
    assert 'href="/app/me/cases"' in emp_page and 'href="/app/relations/"' not in emp_page
    assert er["c_efua"].get("/app/relations/").status_code == 403
    assert er["c_efua"].get("/app/relations/cases/new").status_code == 403


# ---------------------------------------------------------------- the full disciplinary procedure
def test_full_disciplinary_procedure(app, er):
    ca, c_efua, c_hr2 = er["client_a"], er["c_efua"], er["c_hr2"]
    cid = open_case(ca, er["efua"])
    c = _case(app, cid)
    assert c.reference == f"ER/{TODAY.year}/0001" and c.status == "open" and not c.restricted
    # encrypted at rest
    with app.app_context():
        raw = db.session.execute(db.text("SELECT summary, title FROM er_cases WHERE id = :i"), {"i": cid}).one()
        assert "Spintex" not in raw[0] and "Fuel" not in raw[1]
    # the employee isn't told anything yet
    assert c_efua.get(f"/app/me/cases/{cid}").status_code == 404
    assert "Fuel card" not in _main(c_efua.get("/app/me/cases"))
    # viewing is audited (once an hour)
    ca.get(f"/app/relations/cases/{cid}")
    ca.get(f"/app/relations/cases/{cid}")
    assert _count(app, AuditLog, AuditLog.action == "relations.case_viewed") == 1
    # no sanction without hearing the employee
    ca.post(f"/app/relations/cases/{cid}/investigate", data={"note": "Check pump CCTV"})
    r = ca.post(f"/app/relations/cases/{cid}/decide", data=_p("dec", outcome="written_warning", reasons="x",
                                                              appeal_days="10", **SIGN), follow_redirects=True)
    assert "must be heard before a sanction" in _flashes(r)
    assert _case(app, cid).status == "investigation"
    # internal note + evidence stay internal
    ca.post(f"/app/relations/cases/{cid}/note", data={"note-body": "Pump attendant statement: private Toyota Vitz.",
                                                     "note-file": (io.BytesIO(PNG), "receipt.png")},
            content_type="multipart/form-data")
    # query
    r = ca.post(f"/app/relations/cases/{cid}/query", data=_p("query", allegations="You used the company fuel card "
                                                                                  "for a private vehicle.",
                                                            due=TODAY.isoformat(), **SIGN), follow_redirects=True)
    assert "at least until tomorrow" in _flashes(r)
    due = TODAY + timedelta(days=5)
    ca.post(f"/app/relations/cases/{cid}/query", data=_p("query", allegations="You used the company fuel card for a "
                                                                              "private vehicle.", due=due.isoformat(),
                                                         **SIGN))
    c = _case(app, cid)
    assert c.status == "query" and c.query_due == due
    assert _count(app, Notification, Notification.user_id == er["emp_a"],
                  Notification.title == "You have received a query") == 1
    # employee now sees the case, the query letter — but not internal notes or evidence
    page = _main(c_efua.get(f"/app/me/cases/{cid}"))
    assert "Respond to the query" in page and "Pump attendant" not in page and "receipt.png" not in page
    ev = _events(app, cid)
    q_ev = next(e for e in ev if e[0] == "query")
    note_ev = next(e for e in ev if e[0] == "evidence")
    letter = c_efua.get(f"/app/relations/cases/{cid}/events/{q_ev[4]}/letter")
    assert letter.status_code == 200 and "PRIVATE AND CONFIDENTIAL" in _main(letter)
    assert due.strftime("%B") in _main(letter) and f"ER/{TODAY.year}/0001/1" in _main(letter)
    assert c_efua.get(f"/app/relations/cases/{cid}/events/{note_ev[4]}/file").status_code == 404
    assert ca.get(f"/app/relations/cases/{cid}/events/{note_ev[4]}/file").status_code == 200
    # hearing can't be scheduled while the employee still has time to respond
    when = (datetime.now() + timedelta(days=7)).replace(second=0, microsecond=0)
    hearing = _p("hear", when=when.strftime("%Y-%m-%dT%H:%M"), location="HR meeting room, Tema",
                 panel=[str(er["u_hr2"])], **SIGN)
    r = ca.post(f"/app/relations/cases/{cid}/hearing", data=hearing, follow_redirects=True)
    assert "Wait for the employee" in _flashes(r)
    # employee responds online with an attachment
    r = c_efua.post(f"/app/me/cases/{cid}/respond", data={
        "resp-body": "I was using the card for an official errand; my car was the pool vehicle that day.",
        "resp-file": (io.BytesIO(PNG), "logbook.png")}, content_type="multipart/form-data", follow_redirects=True)
    assert "sent to HR" in _flashes(r)
    assert _case(app, cid).query_responded_at is not None
    assert c_efua.post(f"/app/me/cases/{cid}/respond", data={"resp-body": "again"},
                       follow_redirects=True).status_code == 200
    resp_ev = next(e for e in _events(app, cid) if e[0] == "response")
    assert c_efua.get(f"/app/relations/cases/{cid}/events/{resp_ev[4]}/file").status_code == 200
    # hearing with HR colleague on the panel
    ca.post(f"/app/relations/cases/{cid}/hearing", data=hearing)
    c = _case(app, cid)
    assert c.status == "hearing" and c.hearing_location == "HR meeting room, Tema"
    with app.app_context():
        assert db.session.scalar(db.select(CaseAccess.role).where(CaseAccess.case_id == cid,
                                                                  CaseAccess.user_id == er["u_hr2"])) == "panel"
    h_ev = next(e for e in _events(app, cid) if e[0] == "hearing")
    assert "colleague or a representative of your trade union" in _main(
        c_efua.get(f"/app/relations/cases/{cid}/events/{h_ev[4]}/letter"))
    # can't record a hearing that hasn't happened; dismissal needs a recorded hearing
    r = ca.post(f"/app/relations/cases/{cid}/hearing/record", data=_p("rec", minutes="x", attended="y"),
                follow_redirects=True)
    assert "hasn't taken place" in _flashes(r)
    r = ca.post(f"/app/relations/cases/{cid}/decide", data=_p("dec", outcome="dismissal", reasons="x",
                                                              appeal_days="10", **SIGN), follow_redirects=True)
    assert "Hold and record a hearing" in _flashes(r)
    _set(app, ERCase, cid, hearing_at=datetime.now(timezone.utc) - timedelta(hours=2))
    ca.post(f"/app/relations/cases/{cid}/hearing/record", data=_p("rec", minutes="Employee attended with a "
                                                                                 "colleague. Logbook shows no pool "
                                                                                 "booking that day.", attended="y"))
    # decision: written warning, default 12-month expiry, appeal window
    ca.post(f"/app/relations/cases/{cid}/decide", data=_p("dec", outcome="written_warning",
                                                          reasons="The logbook does not support the explanation.",
                                                          effective=TODAY.isoformat(), appeal_days="10", **SIGN))
    c = _case(app, cid)
    assert c.status == "decided" and c.final_outcome == "written_warning"
    assert c.warning_expires_on == svc._add_months(TODAY, 12) and c.appeal_deadline == TODAY + timedelta(days=10)
    assert c.warning_live
    assert "Ama" not in str(_count(app, AuditLog, AuditLog.details.is_(None)))  # sanity
    # no allegation text leaks into the audit log
    with app.app_context():
        for a in db.session.scalars(db.select(AuditLog).where(AuditLog.action.like("relations.%"))):
            assert "fuel" not in str(a.details).lower() and "logbook" not in str(a.details).lower()
    # warnings register and employee record
    assert "Efua Mensah" in _main(ca.get("/app/relations/warnings"))
    page = _main(ca.get(f"/app/employees/{er['efua']}?tab=history"))
    assert "Employee relations" in page and "1 live warning" in page
    # employee acknowledges and appeals
    c_efua.post(f"/app/me/cases/{cid}/acknowledge")
    assert _case(app, cid).acknowledged_at is not None
    c_efua.post(f"/app/me/cases/{cid}/appeal", data={"app-grounds": "The pool vehicle booking was made by phone."})
    c = _case(app, cid)
    assert c.status == "appeal"
    # the original decision-maker can't hear the appeal
    r = ca.post(f"/app/relations/cases/{cid}/appeal/decide", data=_p("ad", result="upheld", reasons="x", **SIGN),
                follow_redirects=True)
    assert "someone other than the person who made the decision" in _flashes(r)
    # another HR manager varies it to a verbal warning
    r = c_hr2.post(f"/app/relations/cases/{cid}/appeal/decide", data=_p("ad", result="varied", new_outcome="",
                                                                       reasons="x", **SIGN), follow_redirects=True)
    assert "Choose the new outcome" in _flashes(r)
    c_hr2.post(f"/app/relations/cases/{cid}/appeal/decide", data=_p(
        "ad", result="varied", new_outcome="verbal_warning", reasons="Booking by phone is plausible; record-keeping "
                                                                     "failure rather than dishonesty.", **SIGN))
    c = _case(app, cid)
    assert c.status == "closed" and c.final_outcome == "verbal_warning" and c.outcome == "written_warning"
    assert c.warning_expires_on == svc._add_months(TODAY, 6)
    # issued letters are frozen
    _set(app, Organization, er["org_a"], name="Renamed Ltd")
    dec_ev = next(e for e in _events(app, cid) if e[0] == "decision")
    page = _main(c_efua.get(f"/app/relations/cases/{cid}/events/{dec_ev[4]}/letter"))
    assert "Renamed Ltd" not in page and "Written warning" in page
    ad_ev = next(e for e in _events(app, cid) if e[0] == "appeal_decision")
    assert "Verbal warning" in _main(c_efua.get(f"/app/relations/cases/{cid}/events/{ad_ev[4]}/letter"))


def test_close_after_appeal_window_and_no_case(app, er):
    ca = er["client_a"]
    cid = open_case(ca, er["yaw"])
    # no case to answer needs no hearing and closes straight away
    ca.post(f"/app/relations/cases/{cid}/decide", data=_p("dec", outcome="no_case", reasons="CCTV shows otherwise.",
                                                          appeal_days="10", **SIGN))
    c = _case(app, cid)
    assert c.status == "closed" and c.appeal_deadline is None and not c.warning_live
    cid2 = open_case(ca, er["yaw"], title="Late again")
    ca.post(f"/app/relations/cases/{cid2}/query", data=_p("query", allegations="Late 6 times in October.",
                                                          due=(TODAY + timedelta(days=3)).isoformat(), **SIGN))
    ca.post(f"/app/relations/cases/{cid2}/response", data=_p("resp", body="Paper reply: bus delays."))
    assert "Recorded by HR" in next(e for e in _events(app, cid2) if e[0] == "response")[2]
    ca.post(f"/app/relations/cases/{cid2}/decide", data=_p("dec", outcome="verbal_warning", reasons="Repeated.",
                                                           appeal_days="5", **SIGN))
    r = ca.post(f"/app/relations/cases/{cid2}/close", follow_redirects=True)
    assert "appeal window is open" in _flashes(r)
    _set(app, ERCase, cid2, appeal_deadline=TODAY - timedelta(days=1))
    ca.post(f"/app/relations/cases/{cid2}/close")
    assert _case(app, cid2).status == "closed"
    assert _case(app, cid2).reference == f"ER/{TODAY.year}/0002"


# ---------------------------------------------------------------- confidentiality
def test_hr_never_sees_own_case_and_auto_restriction(app, er):
    ca, c_hr2 = er["client_a"], er["c_hr2"]
    # a case about an HR manager is restricted automatically, and she can't see it
    cid = open_case(ca, er["abena"])
    assert _case(app, cid).restricted
    assert c_hr2.get(f"/app/relations/cases/{cid}").status_code == 404
    assert er["c_hr2"].get("/app/relations/cases?status=all").get_data(as_text=True).count(f"/cases/{cid}\"") == 0
    # nor can she open a case about herself
    r = c_hr2.post("/app/relations/cases/new?kind=disciplinary", data={
        "kind": "disciplinary", "employee_id": str(er["abena"]), "category": "other", "severity": "minor",
        "title": "x", "summary": "x"})
    assert r.status_code == 200 and _count(app, ERCase) == 1
    # she can't be given access to it either
    r = ca.post(f"/app/relations/cases/{cid}/access", data=_p("acc", user_id=str(er["u_hr2"]), role="viewer"),
                follow_redirects=True)
    assert "involved in the case" in _flashes(r)
    # and the case can't be un-restricted
    r = ca.post(f"/app/relations/cases/{cid}/unrestrict", follow_redirects=True)
    assert "stays restricted" in _flashes(r)


def test_restricted_case_and_access_list(app, er):
    ca, c_hr2, c_kojo = er["client_a"], er["c_hr2"], er["c_kojo"]
    cid = open_case(ca, er["yaw"], restricted="y")
    assert c_hr2.get(f"/app/relations/cases/{cid}").status_code == 404
    assert c_kojo.get(f"/app/relations/cases/{cid}").status_code == 404
    assert c_kojo.get("/app/relations/").status_code == 403
    # the supervisor is added as an investigator: sees it, can add notes, can't run the process or decide
    ca.post(f"/app/relations/cases/{cid}/access", data=_p("acc", user_id=str(er["u_kojo"]), role="investigator"))
    assert c_kojo.get(f"/app/relations/cases/{cid}").status_code == 200
    assert 'href="/app/relations/"' in c_kojo.get("/app/").get_data(as_text=True)
    c_kojo.post(f"/app/relations/cases/{cid}/note", data={"note-body": "Spoke to the gate security."},
                content_type="multipart/form-data")
    assert any(e[0] == "note" and "gate security" in e[2] for e in _events(app, cid))
    r = c_kojo.post(f"/app/relations/cases/{cid}/query", data=_p("query", allegations="x",
                                                                 due=(TODAY + timedelta(days=3)).isoformat(), **SIGN),
                    follow_redirects=True)
    assert "can't manage this case" in _flashes(r) and _case(app, cid).status == "open"
    # an HR manager made handler-on-the-list can act; removing access hides it again
    ca.post(f"/app/relations/cases/{cid}/access", data=_p("acc", user_id=str(er["u_hr2"]), role="handler"))
    assert c_hr2.get(f"/app/relations/cases/{cid}").status_code == 200
    with app.app_context():
        aid = db.session.scalar(db.select(CaseAccess.id).where(CaseAccess.case_id == cid,
                                                               CaseAccess.user_id == er["u_kojo"]))
    ca.post(f"/app/relations/cases/{cid}/access/{aid}/remove")
    assert c_kojo.get(f"/app/relations/cases/{cid}").status_code == 404
    # the investigator can't decide (re-add, try)
    ca.post(f"/app/relations/cases/{cid}/access", data=_p("acc", user_id=str(er["u_hr2"]), role="investigator"))
    r = c_hr2.post(f"/app/relations/cases/{cid}/decide", data=_p("dec", outcome="no_case", reasons="x",
                                                                 appeal_days="10", **SIGN), follow_redirects=True)
    assert "can't manage this case" in _flashes(r) or "investigator can't decide" in _flashes(r)
    assert _case(app, cid).status == "open"


def test_tenant_isolation(app, er):
    ca, cb = er["client_a"], er["client_b"]
    _set(app, Organization, er["org_b"], plan="business")
    cid = open_case(ca, er["yaw"])
    ev = _events(app, cid)[0]
    for url in (f"/app/relations/cases/{cid}", f"/app/relations/cases/{cid}/events/{ev[4]}/letter",
                f"/app/me/cases/{cid}"):
        assert cb.get(url).status_code == 404, url
    assert cb.post(f"/app/relations/cases/{cid}/withdraw", data={"reason": "x"}).status_code == 404
    assert "Boateng" not in _main(cb.get("/app/relations/cases?status=all"))
    # reference numbering is per organization
    with app.app_context():
        kofi_b = db.session.scalar(db.select(User).where(User.organization_id == er["org_b"])
                                   .execution_options(skip_tenant_filter=True))
        assert kofi_b is not None
    emp_b = add_employee(app, cb, first_name="Kwame", last_name="Beta", hire_date="2020-01-01")
    cid_b = open_case(cb, emp_b)
    assert _case(app, cid_b).reference == f"ER/{TODAY.year}/0001"


# ---------------------------------------------------------------- grievances
def test_grievance_from_self_service(app, er):
    ca, c_efua, c_kojo = er["client_a"], er["c_efua"], er["c_kojo"]
    page = _main(c_efua.get("/app/me/cases/grievance"))
    assert "Kojo Manager" in page and "Efua Mensah" not in page.split("respondent_id")[1].split("</select>")[0]
    r = c_efua.post("/app/me/cases/grievance", data={
        "category": "management", "respondent_id": str(er["kojo"]), "title": "Shouted at in front of customers",
        "summary": "On Monday my supervisor shouted at me at the front desk.", "desired_outcome": "An apology."},
        follow_redirects=True)
    assert "sent to HR in confidence" in _flashes(r)
    with app.app_context():
        c = db.session.scalar(db.select(ERCase).where(ERCase.kind == "grievance")
                              .execution_options(skip_tenant_filter=True))
        cid, ref = c.id, c.reference
    c = _case(app, cid)
    assert c.source == "employee" and c.handler_id is None and c.respondent_id == er["kojo"]
    # HR is notified; the person complained about is not and can never see it
    assert _count(app, Notification, Notification.title == f"New grievance {ref}") >= 2  # admin + hr2
    assert _count(app, Notification, Notification.user_id == er["u_kojo"]) == 0
    assert c_kojo.get(f"/app/me/cases/{cid}").status_code == 404
    assert c_kojo.get(f"/app/relations/cases/{cid}").status_code == 404
    r = ca.post(f"/app/relations/cases/{cid}/access", data=_p("acc", user_id=str(er["u_kojo"]), role="viewer"),
                follow_redirects=True)
    assert "involved in the case" in _flashes(r)
    # the complainant follows it
    page = _main(c_efua.get(f"/app/me/cases/{cid}"))
    assert "Shouted at in front of customers" in page and "An apology." in page
    # unassigned grievance shows on the HR overview; HR takes it
    assert "No handler assigned" in _main(ca.get("/app/relations/"))
    ca.post(f"/app/relations/cases/{cid}/handler", data={"handler_id": str(er["u_hr2"])})
    assert _case(app, cid).handler_id == er["u_hr2"]
    # grievance outcome "not upheld" can be appealed by the complainant
    er["c_hr2"].post(f"/app/relations/cases/{cid}/decide", data=_p(
        "dec", outcome="not_upheld", reasons="Witnesses did not confirm raised voices.", appeal_days="7", **SIGN))
    c = _case(app, cid)
    assert c.status == "decided" and c.appeal_deadline == TODAY + timedelta(days=7)
    assert "Appeal the decision" in _main(c_efua.get(f"/app/me/cases/{cid}"))


def test_grievance_upheld_closes_and_withdraw(app, er):
    ca, c_efua = er["client_a"], er["c_efua"]
    cid = open_case(ca, er["efua"], kind="grievance", title="Overtime not paid", summary="October overtime missing.",
                    severity="")
    assert _case(app, cid).severity is None
    ca.post(f"/app/relations/cases/{cid}/decide", data=_p("dec", outcome="upheld", reasons="Payroll error; paid in "
                                                                                           "November.",
                                                          appeal_days="10", **SIGN))
    c = _case(app, cid)
    assert c.status == "closed" and c.appeal_deadline is None
    assert "Appeal the decision" not in _main(c_efua.get(f"/app/me/cases/{cid}"))
    cid2 = c_efua.post("/app/me/cases/grievance", data={"category": "conditions", "title": "No drinking water",
                                                       "summary": "The dispenser has been broken for weeks."})
    with app.app_context():
        cid2 = db.session.scalar(db.select(ERCase.id).where(ERCase.kind == "grievance", ERCase.id != cid)
                                 .execution_options(skip_tenant_filter=True))
    r = c_efua.post(f"/app/me/cases/{cid2}/withdraw", data={"reason": "It was fixed today."}, follow_redirects=True)
    assert "withdrawn" in _flashes(r)
    assert _case(app, cid2).status == "withdrawn"
    # an employee can't withdraw a disciplinary case against them
    did = open_case(ca, er["efua"])
    ca.post(f"/app/relations/cases/{did}/query", data=_p("query", allegations="x",
                                                         due=(TODAY + timedelta(days=3)).isoformat(), **SIGN))
    assert c_efua.post(f"/app/me/cases/{did}/withdraw", data={"reason": "no"}).status_code == 302
    assert _case(app, did).status == "query"


# ---------------------------------------------------------------- managers, suspension, withdrawal
def test_manager_reports_conduct_issue(app, er):
    c_kojo, c_efua = er["c_kojo"], er["c_efua"]
    assert c_efua.get("/app/me/cases/report").status_code == 403  # no team
    page = _main(c_kojo.get("/app/me/cases/report"))
    assert "Yaw Boateng" in page and "Abena" not in page
    r = c_kojo.post("/app/me/cases/report", data={
        "employee_id": str(er["yaw"]), "category": "absenteeism", "severity": "minor",
        "title": "Absent 3–5 November", "summary": "Did not report and did not call."}, follow_redirects=True)
    assert "Reported to HR in confidence" in _flashes(r)
    with app.app_context():
        cid = db.session.scalar(db.select(ERCase.id).execution_options(skip_tenant_filter=True))
    c = _case(app, cid)
    assert c.source == "manager" and c.handler_id is None and c.reported_by_id == er["u_kojo"]
    # the reporter doesn't get access to the case afterwards
    assert c_kojo.get(f"/app/relations/cases/{cid}").status_code == 404
    # can't report someone outside the team
    r = c_kojo.post("/app/me/cases/report", data={"employee_id": str(er["abena"]), "category": "other",
                                                  "severity": "minor", "title": "x", "summary": "x"})
    assert r.status_code == 200 and _count(app, ERCase) == 1


def test_suspension_and_withdrawal(app, er):
    ca, c_efua = er["client_a"], er["c_efua"]
    cid = open_case(ca, er["efua"], severity="gross")
    r = ca.post(f"/app/relations/cases/{cid}/suspend", data=_p("susp", start=TODAY.isoformat(), paid="y", reason=""),
                follow_redirects=True)
    assert "Reason" in _flashes(r) and _case(app, cid).suspended_from is None
    ca.post(f"/app/relations/cases/{cid}/suspend", data=_p("susp", start=TODAY.isoformat(), paid="y",
                                                           reason="To allow the audit to proceed."))
    c = _case(app, cid)
    assert c.is_suspended and c.suspension_paid and c.status == "investigation"
    page = _main(c_efua.get(f"/app/me/cases/{cid}"))
    assert "You are suspended on full pay" in page and "not a disciplinary sanction" in page
    assert "Suspended pending investigation" in _main(ca.get("/app/relations/"))
    ca.post(f"/app/relations/cases/{cid}/lift-suspension")
    assert not _case(app, cid).is_suspended
    ca.post(f"/app/relations/cases/{cid}/withdraw", data={"reason": "Audit found the shortfall was a counting error."})
    assert _case(app, cid).status == "withdrawn"
    assert _count(app, Notification, Notification.title == f"Case ER/{TODAY.year}/0001 has been withdrawn") == 1
    # a case withdrawn before the employee knew about it stays invisible to them
    cid2 = open_case(ca, er["efua"], title="Rumour")
    ca.post(f"/app/relations/cases/{cid2}/withdraw", data={"reason": "Unfounded."})
    assert c_efua.get(f"/app/me/cases/{cid2}").status_code == 404
    assert not any(e[1] for e in _events(app, cid2))


def test_decision_ends_interim_suspension_and_unpaid_suspension(app, er):
    ca = er["client_a"]
    cid = open_case(ca, er["yaw"])
    ca.post(f"/app/relations/cases/{cid}/suspend", data=_p("susp", start=(TODAY - timedelta(days=3)).isoformat(),
                                                           paid="y", reason="Pending audit."))
    ca.post(f"/app/relations/cases/{cid}/query", data=_p("query", allegations="x",
                                                         due=(TODAY + timedelta(days=2)).isoformat(), **SIGN))
    r = ca.post(f"/app/relations/cases/{cid}/decide", data=_p("dec", outcome="suspension", reasons="x",
                                                              appeal_days="10", **SIGN), follow_redirects=True)
    assert "unpaid suspension ends" in _flashes(r)
    ca.post(f"/app/relations/cases/{cid}/decide", data=_p(
        "dec", outcome="suspension", reasons="Negligence.", effective=TODAY.isoformat(),
        suspension_until=(TODAY + timedelta(days=5)).isoformat(), appeal_days="10", **SIGN))
    c = _case(app, cid)
    assert c.status == "decided" and c.sanction_until == TODAY + timedelta(days=5)
    assert c.suspended_until == TODAY - timedelta(days=1) and not c.is_suspended and c.warning_expires_on is None


# ---------------------------------------------------------------- reporting
def test_report_and_csv(app, er):
    ca = er["client_a"]
    open_case(ca, er["yaw"])
    cid = open_case(ca, er["efua"], kind="grievance", category="pay", severity="")
    ca.post(f"/app/relations/cases/{cid}/decide", data=_p("dec", outcome="resolved", reasons="Paid.",
                                                          appeal_days="10", **SIGN))
    page = _main(ca.get("/app/relations/reports"))
    assert ">2<" in page.replace(" ", "") and "Resolved informally" in page
    r = ca.get(f"/app/relations/reports/{TODAY.year}.csv")
    body = r.get_data(as_text=True)
    assert r.mimetype == "text/csv" and f"ER/{TODAY.year}/0001,Disciplinary" in body and "Resolved informally" in body
    assert "Spintex" not in body  # summaries never exported
    assert _count(app, AuditLog, AuditLog.action == "relations.report_exported") == 1
    # someone who can't see a case doesn't get it in their export
    r = er["c_hr2"].get(f"/app/relations/reports/{TODAY.year}.csv")
    assert r.get_data(as_text=True).count("ER/") == 2


def test_employee_record_card_hidden_without_access(app, er):
    ca = er["client_a"]
    open_case(ca, er["yaw"], restricted="y")
    assert "Employee relations" in _main(ca.get(f"/app/employees/{er['yaw']}?tab=history"))
    page = _main(er["c_hr2"].get(f"/app/employees/{er['yaw']}?tab=history"))
    assert "ER/" not in page  # restricted case not shown to other HR


def test_forms_module_has_no_shadowed_classes():
    """A second class with an existing name silently replaces the first (Stage 13 nearly broke platform suspension)."""
    import collections
    import re
    from pathlib import Path
    for mod in ("app/forms.py", "app/services/relations.py", "app/models/relations.py"):
        names = re.findall(r"^class (\w+)", (Path(__file__).parent.parent / mod).read_text(), re.M)
        assert [n for n, c in collections.Counter(names).items() if c > 1] == [], mod
