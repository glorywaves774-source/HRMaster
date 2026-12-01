"""Stage 20: public REST API, webhooks and accounting exports."""
import csv
import io
import json
import re
import socket
from datetime import date, timedelta

import pytest

from app.extensions import db
from app.models import (ApiKey, AuditLog, Employee, PayrollRun, User, WebhookDelivery, WebhookEndpoint,
                        utcnow)
from app.services import webhooks
from tests.conftest import add_employee, add_member, member_client
from tests.test_billing import _set_org
from tests.test_payroll import create_run, pay  # noqa: F401 - pay is a fixture


def _business(app, org_id, plan="business"):
    _set_org(app, org_id, plan=plan)


def make_key(client, scopes, name="Sync", expires="", ip=""):
    r = client.post("/app/integrations/keys/new", data={"name": name, "scopes": scopes, "expires": expires,
                                                        "ip_allowlist": ip})
    assert r.status_code == 200, r.status_code
    m = re.search(rb'value="(hrm_test_[A-Za-z0-9_\-]+)"', r.data)
    assert m, r.data[:2000]
    return m.group(1).decode()


def api(client, method, path, token, **kw):
    headers = kw.pop("headers", {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return client.open(f"/api/v1{path}", method=method, headers=headers, **kw)


@pytest.fixture
def biz(app, two_tenants):
    _business(app, two_tenants["org_a"])
    _business(app, two_tenants["org_b"])
    return two_tenants


@pytest.fixture
def mem(app):
    m = app.extensions.setdefault("webhook_memory", {"sent": [], "responses": []})
    m["sent"].clear()
    m["responses"].clear()
    return m


# ---------------------------------------------------------------- keys & auth
def test_api_requires_business_plan(app, two_tenants):
    ca = two_tenants["client_a"]
    page = ca.get("/app/integrations/").get_data(as_text=True)
    assert "Business" in page and "Enterprise" in page and "New API key" not in page
    r = ca.get("/app/integrations/keys/new", follow_redirects=True)
    assert b"included in the Business and Enterprise plans" in r.data
    # a key made on Business stops working after a downgrade
    _business(app, two_tenants["org_a"])
    token = make_key(ca, ["employees:read"])
    assert api(ca, "GET", "/", token).status_code == 200
    _business(app, two_tenants["org_a"], "professional")
    r = api(ca, "GET", "/", token)
    assert r.status_code == 403 and r.json["error"]["code"] == "plan_required"


def test_key_shown_once_hashed_and_authenticates(app, biz):
    ca = biz["client_a"]
    token = make_key(ca, ["employees:read", "leave:read"], name="Intranet", expires="30")
    with app.app_context():
        key = db.session.scalar(db.select(ApiKey).execution_options(skip_tenant_filter=True))
        assert key.key_hash != token and token.startswith(key.prefix) and len(key.key_hash) == 64
        assert key.expires_at is not None
        assert db.session.scalar(db.select(AuditLog).where(AuditLog.action == "api.key_created")) is not None
    page = ca.get("/app/integrations/").get_data(as_text=True)
    assert key.prefix in page and token not in page
    fresh = ca.application.test_client()   # no session cookie at all
    r = api(fresh, "GET", "/", token)
    assert r.status_code == 200
    assert r.json["data"]["organization"]["name"] == "Alpha School"
    assert r.json["data"]["key"]["scopes"] == ["employees:read", "leave:read"]
    assert r.headers["Cache-Control"] == "no-store" and r.headers["X-RateLimit-Limit"] == "120"
    assert api(fresh, "GET", "/", None).status_code == 401
    assert api(fresh, "GET", "/", None).headers["WWW-Authenticate"].startswith("Bearer")
    assert api(fresh, "GET", "/", "hrm_test_nonsense").json["error"]["code"] == "invalid_key"
    assert api(fresh, "GET", "/", token, headers={"Cookie": ""}).status_code == 200
    # unknown API paths answer JSON
    r = api(fresh, "GET", "/nope", token)
    assert r.status_code == 404 and r.json["error"]["code"] == "not_found"
    # revoke
    ca.post(f"/app/integrations/keys/{key.id}/revoke")
    r = api(fresh, "GET", "/", token)
    assert r.status_code == 401 and r.json["error"]["code"] == "key_revoked"


def test_expired_owner_and_ip_rules(app, biz):
    ca = biz["client_a"]
    token = make_key(ca, ["employees:read"])
    with app.app_context():
        key = db.session.scalar(db.select(ApiKey).execution_options(skip_tenant_filter=True))
        key.expires_at = utcnow() - timedelta(minutes=1)
        db.session.commit()
    assert api(ca, "GET", "/", token).json["error"]["code"] == "key_expired"
    # owner loses the permission → key refused
    token2 = make_key(ca, ["employees:read"], name="Two")
    with app.app_context():
        owner = db.session.scalar(db.select(User).where(User.email == "ama@alpha.example.com")
                                  .execution_options(skip_tenant_filter=True))
        owner.active = False
        db.session.commit()
    assert api(biz["client_b"], "GET", "/", token2).json["error"]["code"] == "key_owner_inactive"
    with app.app_context():
        owner = db.session.scalar(db.select(User).where(User.email == "ama@alpha.example.com")
                                  .execution_options(skip_tenant_filter=True))
        owner.active = True
        db.session.commit()
    # IP allow-list (the test client is 127.0.0.1)
    ca2 = ca
    bad = ca2.post("/app/integrations/keys/new", data={"name": "Bad", "scopes": ["employees:read"],
                                                      "ip_allowlist": "not-an-ip"})
    assert "is not an IP address" in bad.get_data(as_text=True)
    t3 = make_key(ca2, ["employees:read"], name="Office only", ip="41.66.0.0/16")
    r = api(ca2, "GET", "/", t3)
    assert r.status_code == 403 and r.json["error"]["code"] == "ip_not_allowed"
    t4 = make_key(ca2, ["employees:read"], name="Local", ip="127.0.0.1")
    assert api(ca2, "GET", "/", t4).status_code == 200


def test_tenant_isolation_and_scopes(app, biz):
    ca, cb = biz["client_a"], biz["client_b"]
    efua = add_employee(app, ca, first_name="Efua", last_name="Alpha")
    add_employee(app, cb, first_name="Bea", last_name="Beta")
    with app.app_context():
        e = db.session.get(Employee, efua, execution_options={"skip_tenant_filter": True})
        e.ghana_card_number, e.basic_salary = "GHA-111222333-4", "3000.00"
        db.session.commit()
        b_emp = db.session.scalar(db.select(Employee).where(Employee.first_name == "Bea")
                                  .execution_options(skip_tenant_filter=True)).id
    token = make_key(ca, ["employees:read"])
    r = api(ca, "GET", "/employees?status=all", token)
    names = {x["first_name"] for x in r.json["data"]}
    assert "Bea" not in names and r.json["data"]
    one = api(ca, "GET", f"/employees/{efua}", token).json["data"]
    assert one["sensitive"] is None and "ghana_card_number" not in json.dumps(one)
    assert api(ca, "GET", f"/employees/{b_emp}", token).status_code == 404
    r = api(ca, "POST", "/employees", token, json={"first_name": "X", "last_name": "Y", "hire_date": "2026-01-05"})
    assert r.status_code == 403 and r.json["error"]["code"] == "insufficient_scope"
    assert api(ca, "GET", "/payroll/runs", token).status_code == 403
    sens = make_key(ca, ["employees:read", "employees:sensitive"], name="HRIS")
    one = api(ca, "GET", f"/employees/{efua}", sens).json["data"]
    assert one["sensitive"]["ghana_card_number"] == "GHA-111222333-4"
    # sensitive without read/write is refused at creation
    r = ca.post("/app/integrations/keys/new", data={"name": "Odd", "scopes": ["employees:sensitive"]})
    assert "needs “Read employees”" in r.get_data(as_text=True)


def test_create_update_employee_idempotent_and_audited(app, biz):
    ca = biz["client_a"]
    token = make_key(ca, ["employees:read", "employees:write"])
    body = {"first_name": "Akosua", "last_name": "Boateng", "gender": "female", "hire_date": "2026-12-01",
            "email": "akosua@alpha.example.com", "employee_number": "API-001"}
    r1 = api(ca, "POST", "/employees", token, json=body, headers={"Idempotency-Key": "abc-1"})
    assert r1.status_code == 201, r1.json
    emp_id = r1.json["data"]["id"]
    assert r1.json["data"]["employee_number"] == "API-001"
    r2 = api(ca, "POST", "/employees", token, json=body, headers={"Idempotency-Key": "abc-1"})
    assert r2.status_code == 201 and r2.json["data"]["id"] == emp_id and r2.headers["Idempotent-Replayed"] == "true"
    r3 = api(ca, "POST", "/employees", token, json={**body, "first_name": "Other"},
             headers={"Idempotency-Key": "abc-1"})
    assert r3.status_code == 422 and r3.json["error"]["code"] == "idempotency_mismatch"
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(Employee.id)).where(Employee.first_name == "Akosua")
                                 .execution_options(skip_tenant_filter=True)) == 1
        log = db.session.scalar(db.select(AuditLog).where(AuditLog.action == "employee.created",
                                                          AuditLog.target_id == str(emp_id))
                                .execution_options(skip_tenant_filter=True))
        assert log.actor_email == "ama@alpha.example.com" and log.details["via_api_key"].startswith("hrm_test_")
    # validation
    r = api(ca, "POST", "/employees", token, json={"first_name": "A", "last_name": "B"})
    assert r.status_code == 422 and r.json["error"]["field"] == "hire_date"
    r = api(ca, "POST", "/employees", token, json={**body, "gender": "x", "employee_number": "API-2"})
    assert r.json["error"]["field"] == "gender"
    r = api(ca, "POST", "/employees", token, json={**body, "salary": 5})
    assert r.json["error"]["code"] == "unknown_field"
    r = api(ca, "POST", "/employees", token, data="nope", content_type="text/plain")
    assert r.status_code == 400 and r.json["error"]["code"] == "invalid_json"
    r = api(ca, "POST", "/employees", token, json={**body, "employee_number": "API-002",
                                                    "sensitive": {"tin": "P1"}})
    assert r.status_code == 403
    # update
    r = api(ca, "PATCH", f"/employees/{emp_id}", token, json={"phone": "+233 20 444 9090"})
    assert r.status_code == 200 and r.json["changed"] and r.json["data"]["phone"] == "+233 20 444 9090"
    assert api(ca, "PATCH", f"/employees/{emp_id}", token, json={"employee_number": "Z"}).status_code == 422
    assert api(ca, "PATCH", f"/employees/{emp_id}", token, json={"last_name": ""}).status_code == 422


def test_pagination_and_rate_limit(app, biz):
    ca = biz["client_a"]
    for i in range(3):
        add_employee(app, ca, first_name=f"P{i}", last_name="Page")
    token = make_key(ca, ["employees:read"])
    seen, cursor = [], None
    for _ in range(10):
        r = api(ca, "GET", "/employees?limit=2" + (f"&cursor={cursor}" if cursor else ""), token)
        seen += [e["id"] for e in r.json["data"]]
        cursor = r.json["next_cursor"]
        if not r.json["has_more"]:
            break
    assert len(seen) == len(set(seen)) == 3 and seen == sorted(seen)
    assert api(ca, "GET", "/employees?cursor=@@@", token).json["error"]["code"] == "invalid_cursor"
    assert api(ca, "GET", "/employees?limit=x", token).status_code == 400
    app.config["API_RATE_LIMIT_PER_MINUTE"] = 3
    try:
        token2 = make_key(ca, ["employees:read"], name="Busy")
        codes = [api(ca, "GET", "/", token2).status_code for _ in range(4)]
        assert codes[:3] == [200, 200, 200] and codes[3] == 429
        r = api(ca, "GET", "/", token2)
        assert r.json["error"]["code"] == "rate_limited" and int(r.headers["Retry-After"]) >= 1
        assert r.headers["X-RateLimit-Remaining"] == "0"
    finally:
        app.config["API_RATE_LIMIT_PER_MINUTE"] = 120


def test_leave_and_attendance_endpoints(app, biz):
    ca = biz["client_a"]
    ca.post("/app/leave/types/load-defaults")
    ca.post("/app/attendance/schedules/new", data={"name": "Std", "start_time": "08:00", "end_time": "17:00",
                                                   "break_minutes": 60, "working_days": ["0", "1", "2", "3", "4"],
                                                   "late_grace_minutes": 10, "early_grace_minutes": 10,
                                                   "overtime_threshold_minutes": 30, "is_default": "y"})
    wk = add_employee(app, ca, first_name="Wendy", last_name="Worker", hire_date="2020-01-06")
    token = make_key(ca, ["leave:read", "leave:write", "attendance:read", "attendance:write"])
    types = api(ca, "GET", "/leave/types", token).json["data"]
    assert any(t["code"] == "ANNUAL" for t in types)
    start = date.today() + timedelta(days=30)
    while start.weekday() != 0:
        start += timedelta(days=1)
    r = api(ca, "POST", "/leave/requests", token, json={"employee_id": wk, "leave_type_code": "ANNUAL",
                                                         "start_date": start.isoformat(),
                                                         "end_date": (start + timedelta(days=2)).isoformat(),
                                                         "reason": "Family"})
    assert r.status_code == 201, r.json
    assert r.json["data"]["status"] == "pending" and r.json["data"]["days"] in ("3", "3.0", "3.00")
    lst = api(ca, "GET", f"/leave/requests?employee_id={wk}&status=pending", token).json["data"]
    assert [x["id"] for x in lst] == [r.json["data"]["id"]]
    bal = api(ca, "GET", f"/leave/balances?employee_id={wk}&year={start.year}", token).json["data"]
    assert any(b["leave_type"]["code"] == "ANNUAL" and b["pending"] in ("3", "3.0", "3.00") for b in bal)
    bad = api(ca, "POST", "/leave/requests", token, json={"employee_id": wk, "leave_type_code": "NOPE",
                                                           "start_date": "2026-12-01", "end_date": "2026-12-01"})
    assert bad.status_code == 422
    # punches by employee number, then the daily record
    with app.app_context():
        num = db.session.get(Employee, wk, execution_options={"skip_tenant_filter": True}).employee_number
    day = date.today() - timedelta(days=1)
    punches = [{"employee_number": num, "timestamp": f"{day}T07:58:00+00:00", "direction": "in"},
               {"employee_number": num, "timestamp": f"{day}T17:05:00+00:00", "direction": "out"}]
    r = api(ca, "POST", "/attendance/punches", token, json={"punches": punches}, headers={"Idempotency-Key": "p1"})
    assert r.status_code == 201, r.json
    again = api(ca, "POST", "/attendance/punches", token, json={"punches": punches})
    assert again.json["data"].get("duplicates", 0) == 2
    recs = api(ca, "GET", f"/attendance/records?from={day}&to={day}&employee_id={wk}", token).json["data"]
    assert len(recs) == 1 and recs[0]["source"] == "api" and recs[0]["clock_in_at"].startswith(f"{day}T07:58")
    assert api(ca, "GET", "/attendance/records?from=2026-01-01&to=2026-12-31", token).status_code == 400
    r = api(ca, "POST", "/attendance/punches", token, json={"punches": [{"employee_number": num,
                                                                          "timestamp": "2020-01-01T08:00:00"}]})
    assert r.status_code == 422 and "60 days" in r.json["error"]["message"]


# ---------------------------------------------------------------- payroll & accounting
def _approved(app, pay):  # noqa: F811 - pytest fixture
    ca, c_fin = pay["client_a"], pay["c_fin"]
    run_id = create_run(ca)
    ca.post(f"/app/payroll/runs/{run_id}/calculate")
    ca.post(f"/app/payroll/runs/{run_id}/submit")
    assert b"Payroll approved" in c_fin.post(f"/app/payroll/runs/{run_id}/approve", follow_redirects=True).data
    return run_id


def test_payroll_api_and_journal(app, pay):  # noqa: F811 - pytest fixture
    ca = pay["client_a"]
    _business(app, pay["org_a"])
    draft = create_run(ca)
    token = make_key(ca, ["payroll:read"])
    assert api(ca, "GET", f"/payroll/runs/{draft}", token).status_code == 404   # drafts are never exposed
    with app.app_context():
        db.session.execute(db.delete(PayrollRun).where(PayrollRun.id == draft)
                           .execution_options(skip_tenant_filter=True))
        db.session.commit()
    run_id = _approved(app, pay)
    runs = api(ca, "GET", "/payroll/runs", token).json["data"]
    assert [r["id"] for r in runs] == [run_id] and runs[0]["totals"]["gross"] == "6200.00"
    slips = api(ca, "GET", f"/payroll/runs/{run_id}/payslips", token).json["data"]
    ama = [x for x in slips if x["employee_id"] == pay["ama"]][0]
    assert "account_number" not in ama["payment"] and ama["payment"]["account_number_masked"].endswith("890")
    j = api(ca, "GET", f"/payroll/runs/{run_id}/journal", token).json["data"]
    assert j["total_debits"] == j["total_credits"] and j["reference"].startswith("PAY-")
    keys = {ln["line"] for ln in j["lines"]}
    assert {"salaries_expense", "employer_ssnit_expense", "paye_payable", "tier1_payable", "tier2_payable",
            "net_pay_payable"} <= keys


def test_accounting_settings_and_journal_formats(app, pay):  # noqa: F811 - pytest fixture
    c_fin = pay["c_fin"]
    run_id = _approved(app, pay)
    # finance officers (payroll.process) may set up accounting but not API keys
    assert c_fin.get("/app/integrations/accounting").status_code == 200
    assert c_fin.get("/app/integrations/keys/new").status_code == 403
    form = {"journal_format": "xero", "split_by_department": "y", "tracking_name": "Cost centre",
            "xero_tax_rate": "No VAT", "narration": "Salaries {period}"}
    form.update({"salaries_expense_code": "SALARIES-EXPENSE", "salaries_expense_name": "Wages"})
    r = c_fin.post("/app/integrations/accounting", data=form, follow_redirects=True)
    assert "at most 10 characters" in r.get_data(as_text=True)
    form["salaries_expense_code"] = "477"
    r = c_fin.post("/app/integrations/accounting", data=form, follow_redirects=True)
    assert "settings saved" in r.get_data(as_text=True)
    r = c_fin.get(f"/app/integrations/accounting/runs/{run_id}/journal.csv")
    assert r.status_code == 200 and "xero" in r.headers["Content-Disposition"]
    rows = list(csv.reader(io.StringIO(r.get_data(as_text=True).lstrip("﻿"))))
    assert rows[0][:6] == ["*Narration", "*Date", "Description", "*AccountCode", "*TaxRate", "*Amount"]
    assert sum(float(x[5]) for x in rows[1:]) == pytest.approx(0, abs=0.001)
    sal = [x for x in rows[1:] if x[3] == "477"]
    assert sal and all(x[6] == "Cost centre" and x[7] for x in sal) and all(x[4] == "No VAT" for x in rows[1:])
    assert rows[1][0].startswith("Salaries ")
    q = c_fin.get(f"/app/integrations/accounting/runs/{run_id}/journal.csv?format=quickbooks")
    qrows = list(csv.reader(io.StringIO(q.get_data(as_text=True).lstrip("﻿"))))
    assert qrows[0] == ["Journal No", "Journal Date", "Account Name", "Debits", "Credits", "Description", "Class"]
    deb = sum(float(x[3] or 0) for x in qrows[1:])
    cre = sum(float(x[4] or 0) for x in qrows[1:])
    assert deb == pytest.approx(cre) and deb > 6200
    g = c_fin.get(f"/app/integrations/accounting/runs/{run_id}/journal.csv?format=generic").get_data(as_text=True)
    assert "TOTAL" in g and "Wages" in g
    page = c_fin.get(f"/app/integrations/accounting/runs/{run_id}/journal").get_data(as_text=True)
    assert "Balanced" in page and "Cost centre" in page
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(AuditLog.id)).where(
            AuditLog.action == "accounting.journal_exported").execution_options(skip_tenant_filter=True)) == 3
    # employees cannot export
    assert pay["c_ama"].get(f"/app/integrations/accounting/runs/{run_id}/journal.csv").status_code == 403
    assert pay["client_b"].get(f"/app/integrations/accounting/runs/{run_id}/journal.csv").status_code in (403, 404)


def test_invoice_exports(app, two_tenants):
    from tests.test_billing import _end_trial, _run
    for org in (two_tenants["org_a"], two_tenants["org_b"]):
        _end_trial(app, org)
    _run(app)
    r = two_tenants["client_a"].get("/app/billing/invoices.csv")
    text = r.get_data(as_text=True)
    assert r.status_code == 200 and "Supplier" in text and "HRMaster" in text
    assert "Alpha" not in text.split("\n", 1)[1] or "Beta" not in text
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    assert len(rows) == 3 and rows[-1][0].startswith("TOTAL")   # header, one invoice, total
    from tests.test_platform import make_superadmin
    platform = make_superadmin(app)
    p = platform.get("/platform/billing/invoices.csv")
    prow = list(csv.reader(io.StringIO(p.get_data(as_text=True).lstrip("﻿"))))
    assert p.status_code == 200 and prow[0][5] == "Customer" and len(prow) == 4
    assert two_tenants["client_a"].get("/platform/billing/invoices.csv").status_code == 403


# ---------------------------------------------------------------- webhooks
def _endpoint(client, events, url="https://hooks.example.com/hr"):
    r = client.post("/app/integrations/webhooks/new", data={"url": url, "events": events, "description": "ERP"})
    assert r.status_code == 302, r.get_data(as_text=True)[:3000]
    return int(r.headers["Location"].rstrip("/").rsplit("/", 1)[1])


def test_webhook_url_safety(app, biz):
    ca = biz["client_a"]
    for url, msg in (("http://hooks.example.com/x", "https://"), ("https://127.0.0.1/x", "public internet"),
                     ("https://169.254.169.254/latest", "public internet"), ("https://10.1.2.3/", "public internet"),
                     ("https://localhost/x", "public internet"), ("https://user:pw@example.com/", "user name")):
        r = ca.post("/app/integrations/webhooks/new", data={"url": url, "events": ["employee.created"]})
        assert msg in r.get_data(as_text=True), url
    with app.test_request_context():
        def fake(host, port, **kw):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port))]
        orig = socket.getaddrinfo
        socket.getaddrinfo = fake
        try:
            with pytest.raises(webhooks.DeliveryFailure, match="private"):
                webhooks._resolve_public("evil.example.com", 443)
        finally:
            socket.getaddrinfo = orig


def test_events_are_signed_delivered_and_retried(app, biz, mem):
    ca, cb = biz["client_a"], biz["client_b"]
    wid = _endpoint(ca, ["employee.created", "employee.updated"])
    _endpoint(cb, ["employee.created"], url="https://b.example.com/hook")
    emp = add_employee(app, ca, first_name="Yaw", last_name="Owusu")
    with app.app_context():
        ds = db.session.scalars(db.select(WebhookDelivery).execution_options(skip_tenant_filter=True)).all()
        assert len(ds) == 1 and ds[0].event == "employee.created" and ds[0].endpoint_id == wid
        payload = ds[0].payload
        assert payload["data"]["employee"]["id"] == emp and payload["organization"]["name"] == "Alpha School"
        secret = db.session.get(WebhookEndpoint, wid, execution_options={"skip_tenant_filter": True}).secret
    for word in ("ghana_card", "salary", "bank", "ssnit", "tin\""):
        assert word not in json.dumps(payload)
    out = app.test_cli_runner().invoke(args=["webhooks", "deliver"])
    assert "1 delivered" in out.output
    sent = mem["sent"][0]
    assert sent["url"] == "https://hooks.example.com/hr" and sent["headers"]["HRMaster-Event"] == "employee.created"
    assert webhooks.verify_signature(secret, sent["headers"]["HRMaster-Signature"], sent["body"])
    assert not webhooks.verify_signature("whsec_wrong", sent["headers"]["HRMaster-Signature"], sent["body"])
    assert not webhooks.verify_signature(secret, sent["headers"]["HRMaster-Signature"], sent["body"] + b" ")
    # a failure is retried later with the same event id
    mem["responses"].append((500, "boom"))
    from app.services import employees as emp_svc
    with app.test_request_context():
        from app.tenancy import set_tenant
        set_tenant(biz["org_a"])
        owner = db.session.scalar(db.select(User).where(User.email == "ama@alpha.example.com"))
        e = db.session.get(Employee, emp)
        emp_svc.update_employee(owner, e, {"phone": "+233 24 000 1111"})
    app.test_cli_runner().invoke(args=["webhooks", "deliver"])
    with app.app_context():
        d = db.session.scalar(db.select(WebhookDelivery).where(WebhookDelivery.event == "employee.updated")
                              .execution_options(skip_tenant_filter=True))
        assert d.status == "queued" and d.attempts == 1 and d.last_status_code == 500
        assert d.next_attempt_at.replace(tzinfo=None) > utcnow().replace(tzinfo=None)
        assert d.payload["data"]["changed_fields"] == ["phone"]
        did, event_id = d.id, d.event_id
    later = utcnow() + timedelta(minutes=2)
    with app.app_context():
        webhooks.deliver_due(now=later)
        d = db.session.get(WebhookDelivery, did, execution_options={"skip_tenant_filter": True})
        assert d.status == "delivered" and d.attempts == 2
    assert mem["sent"][-1]["headers"]["HRMaster-Event-Id"] == event_id
    # the delivery log and payload view
    page = ca.get(f"/app/integrations/webhooks/{wid}").get_data(as_text=True)
    assert "employee.updated" in page and "Delivered" in page
    assert "Yaw" in ca.get(f"/app/integrations/webhooks/deliveries/{did}").get_data(as_text=True)
    # other tenants cannot see it
    assert cb.get(f"/app/integrations/webhooks/{wid}").status_code == 404
    assert cb.get(f"/app/integrations/webhooks/deliveries/{did}").status_code == 404


def test_ping_redeliver_rotate_and_auto_disable(app, biz, mem):
    ca = biz["client_a"]
    wid = _endpoint(ca, ["leave.approved"])
    r = ca.post(f"/app/integrations/webhooks/{wid}/test", follow_redirects=True)
    assert "Test event delivered" in r.get_data(as_text=True)
    assert json.loads(mem["sent"][-1]["body"])["type"] == "ping"
    with app.app_context():
        d = db.session.scalar(db.select(WebhookDelivery).execution_options(skip_tenant_filter=True))
        old_secret = d.endpoint.secret
    r = ca.post(f"/app/integrations/webhooks/deliveries/{d.id}/redeliver", follow_redirects=True)
    assert "resent and delivered" in r.get_data(as_text=True)
    ca.post(f"/app/integrations/webhooks/{wid}/rotate")
    with app.app_context():
        ep = db.session.get(WebhookEndpoint, wid, execution_options={"skip_tenant_filter": True})
        assert ep.secret != old_secret and ep.secret.startswith("whsec_")
        ep.consecutive_failures = webhooks.DISABLE_AFTER_FAILURES - 1
        db.session.commit()
    mem["responses"].append((503, "down"))
    r = ca.post(f"/app/integrations/webhooks/{wid}/test", follow_redirects=True)
    assert "not delivered" in r.get_data(as_text=True)
    with app.app_context():
        ep = db.session.get(WebhookEndpoint, wid, execution_options={"skip_tenant_filter": True})
        assert not ep.active and "failed attempts" in ep.disabled_reason
        assert db.session.scalar(db.select(AuditLog).where(AuditLog.action == "webhook.disabled")
                                 .execution_options(skip_tenant_filter=True)) is not None
    page = ca.get(f"/app/integrations/webhooks/{wid}").get_data(as_text=True)
    assert "This endpoint is off" in page
    # disabled endpoints get no new events
    with app.app_context():
        n = db.session.scalar(db.select(db.func.count(WebhookDelivery.id)).execution_options(skip_tenant_filter=True))
    add_employee(app, ca, first_name="No", last_name="Event")
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(WebhookDelivery.id))
                                 .execution_options(skip_tenant_filter=True)) == n
    ca.post(f"/app/integrations/webhooks/{wid}/delete")
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(WebhookDelivery.id))
                                 .execution_options(skip_tenant_filter=True)) == 0


def test_leave_and_payroll_events(app, pay, mem):  # noqa: F811 - pytest fixture
    ca = pay["client_a"]
    _business(app, pay["org_a"])
    _endpoint(ca, ["payroll.approved", "leave.requested"])
    _approved(app, pay)
    with app.app_context():
        d = db.session.scalar(db.select(WebhookDelivery).where(WebhookDelivery.event == "payroll.approved")
                              .execution_options(skip_tenant_filter=True))
        run = d.payload["data"]["payroll_run"]
        assert run["status"] == "approved" and run["totals"]["gross"] == "6200.00"
    ca.post("/app/leave/types/load-defaults")
    tok = make_key(ca, ["leave:write"])
    start = date.today() + timedelta(days=40)
    while start.weekday() != 0:
        start += timedelta(days=1)
    r = api(ca, "POST", "/leave/requests", tok, json={"employee_id": pay["kojo"], "leave_type_code": "ANNUAL",
                                                       "start_date": start.isoformat(), "end_date": start.isoformat()})
    assert r.status_code == 201, r.json
    with app.app_context():
        d = db.session.scalar(db.select(WebhookDelivery).where(WebhookDelivery.event == "leave.requested")
                              .execution_options(skip_tenant_filter=True))
        assert d.payload["data"]["leave_request"]["id"] == r.json["data"]["id"]


# ---------------------------------------------------------------- docs & permissions
def test_openapi_and_developer_page(app, two_tenants):
    c = app.test_client()
    spec = c.get("/api/v1/openapi.json").json
    assert spec["openapi"].startswith("3.1") and "/employees" in spec["paths"]
    rules = {(m, r.rule) for r in app.url_map.iter_rules() for m in r.methods}
    for path, ops in spec["paths"].items():
        flask_path = "/api/v1" + re.sub(r"\{id\}", "<int:", path)
        for method in ops:
            assert any(m == method.upper() and (rule == "/api/v1" + path or rule.startswith(flask_path.split("<")[0])
                                                and "<int:" in rule) for m, rule in rules), (method, path)
    page = c.get("/developers").get_data(as_text=True)
    assert "HRMaster-Signature" in page and "employees:sensitive" in page and "/payroll/runs/{id}/journal" in page


def test_integrations_permissions(app, biz):
    add_member(app, biz["org_a"], "hro@alpha.example.com", "hr_officer")
    c = member_client(app, "hro@alpha.example.com")
    for path in ("/app/integrations/", "/app/integrations/keys/new", "/app/integrations/webhooks/new"):
        assert c.get(path).status_code == 403, path
    assert "Integrations" not in c.get("/app/").get_data(as_text=True).split("<main", 1)[0]
    assert "Integrations" in biz["client_a"].get("/app/").get_data(as_text=True)
