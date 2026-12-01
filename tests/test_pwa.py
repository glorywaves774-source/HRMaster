"""Stage 19: installable app (manifest, service worker, offline page), offline clock-in sync, web push, and
server-side PDFs (payslips — optionally password-protected and e-mailed — and tax invoices)."""
import base64
import html
import io
import json
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from pypdf import PdfReader

from app.extensions import db
from app.models import (AttendanceRecord, AuditLog, Invoice, OfflinePunch, OutboundMessage, PayrollRun,
                        PushSubscription, User, utcnow)
from app.services import channels
from app.services import pdf as pdf_svc
from tests.conftest import add_employee, add_member, member_client
from tests.test_payroll import _set, create_run, pay  # noqa: F401 - pay is a fixture

OUT = channels.MEMORY_OUTBOX


@pytest.fixture(autouse=True)
def _clear():
    OUT.clear()
    yield
    OUT.clear()


def _main(resp):
    return html.unescape(resp.get_data(as_text=True).split('id="main"', 1)[-1])


def _text(data, password=None):
    r = PdfReader(io.BytesIO(data))
    if r.is_encrypted:
        assert r.decrypt(password) != 0, "wrong password"
    return "\n".join(p.extract_text() for p in r.pages)


# ---------------------------------------------------------------- installable app
def test_manifest_service_worker_and_offline_page_are_public_and_safe(app, two_tenants):
    c = app.test_client()
    m = c.get("/manifest.webmanifest")
    data = json.loads(m.data)
    assert m.mimetype == "application/manifest+json" and data["display"] == "standalone"
    assert data["start_url"].startswith("/app/") and any(i.get("purpose") == "maskable" for i in data["icons"])
    for icon in data["icons"]:
        assert c.get(icon["src"]).status_code == 200
    sw = c.get("/sw.js")
    body = sw.get_data(as_text=True)
    assert sw.mimetype == "application/javascript" and sw.headers["Service-Worker-Allowed"] == "/"
    assert sw.headers["Cache-Control"] == "no-cache"
    assert "/static/css/app.css" in body and "/offline" in body and "showNotification" in body
    assert "req.mode === 'navigate'" in body  # pages go to the network, never the cache
    assert c.get("/favicon.ico").mimetype == "image/png"
    off = c.get("/offline")
    assert off.status_code == 200 and "data-offline-clock-panel" in off.get_data(as_text=True)
    page = two_tenants["client_a"].get("/app/").get_data(as_text=True)
    assert 'rel="manifest"' in page and 'name="csrf-token"' in page and 'name="hrm-user"' in page
    assert 'name="hrm-user"' not in c.get("/login").get_data(as_text=True)  # no user tag when signed out


# ---------------------------------------------------------------- offline clocking
@pytest.fixture
def worker(app, two_tenants):
    ca = two_tenants["client_a"]
    ca.post("/app/attendance/schedules/new", data={"name": "Std", "start_time": "08:00", "end_time": "17:00",
                                                   "break_minutes": 60, "working_days": ["0", "1", "2", "3", "4", "5", "6"],
                                                   "late_grace_minutes": 10, "early_grace_minutes": 10,
                                                   "overtime_threshold_minutes": 30, "is_default": "y"})
    eid = add_employee(app, ca, first_name="Yaw", last_name="Driver", hire_date="2024-01-01")
    uid = add_member(app, two_tenants["org_a"], "yaw.driver@alpha.example.com", "employee")
    _set(app, eid, user_id=uid)
    c = member_client(app, "yaw.driver@alpha.example.com")
    page = c.get("/app/attendance/me").get_data(as_text=True)
    ref = page.split('name="hrm-user" content="', 1)[1].split('"', 1)[0]
    return {**two_tenants, "c": c, "eid": eid, "uid": uid, "ref": ref}


def _sync(client, ref, punches):
    return client.post("/app/attendance/me/clock/sync", json={"user": ref, "punches": punches})


def test_offline_punches_sync_idempotently(app, worker):
    c, ref = worker["c"], worker["ref"]
    now = utcnow()
    t_in, t_out = now - timedelta(hours=3), now - timedelta(minutes=30)
    p_in, p_out = str(uuid.uuid4()), str(uuid.uuid4())
    punches = [{"id": p_out, "action": "out", "at": t_out.isoformat()},  # arrives out of order
               {"id": p_in, "action": "in", "at": t_in.isoformat().replace("+00:00", "Z")}]
    r = _sync(c, ref, punches)
    assert r.status_code == 200
    res = {x["id"]: x for x in r.get_json()["results"]}
    assert res[p_in]["status"] == "applied" and res[p_out]["status"] == "applied"
    with app.app_context():
        rec = db.session.scalar(db.select(AttendanceRecord).where(AttendanceRecord.employee_id == worker["eid"])
                                .execution_options(skip_tenant_filter=True))
        assert rec.source == "offline"
        assert abs((rec.clock_in_at.replace(tzinfo=timezone.utc) if rec.clock_in_at.tzinfo is None else rec.clock_in_at)
                   - t_in) < timedelta(seconds=1)
        assert rec.clock_out_at is not None
        rows = db.session.scalars(db.select(OfflinePunch).execution_options(skip_tenant_filter=True)).all()
        assert len(rows) == 2 and {r_.status for r_ in rows} == {"applied"}
    # replay: nothing changes, same answers
    again = _sync(c, ref, punches).get_json()["results"]
    assert {x["status"] for x in again} == {"applied"}
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(OfflinePunch.id))
                                 .execution_options(skip_tenant_filter=True)) == 2


def test_offline_punch_validation_and_owner_check(app, worker):
    c, ref = worker["c"], worker["ref"]
    now = utcnow()
    old, future, bad = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    r = _sync(c, ref, [{"id": old, "action": "in", "at": (now - timedelta(hours=80)).isoformat()},
                       {"id": future, "action": "in", "at": (now + timedelta(minutes=30)).isoformat()},
                       {"id": bad, "action": "out", "at": (now - timedelta(minutes=5)).isoformat()}])
    res = {x["id"]: x for x in r.get_json()["results"]}
    assert "72 hours" in res[old]["message"] and "ahead" in res[future]["message"]
    assert res[bad]["status"] == "rejected" and "not clocked in" in res[bad]["message"]
    # punches made by someone else on a shared phone are never applied to this account
    assert _sync(c, "someone-else", [{"id": str(uuid.uuid4()), "action": "in", "at": now.isoformat()}]).status_code == 409
    # another tenant's user cannot replay this user's punch ids
    cb = worker["client_b"]
    assert cb.post("/app/attendance/me/clock/sync", json={"user": "x", "punches": []}).status_code in (403, 409)


# ---------------------------------------------------------------- web push
def test_push_subscribe_notify_deliver_and_cleanup(app, two_tenants, monkeypatch):
    from tests.conftest import login
    c = app.test_client()
    c.environ_base["HTTP_USER_AGENT"] = "Mozilla/5.0 (Linux; Android 14) Chrome/130"  # a phone, for the whole session
    assert login(c, "efua@alpha.example.com").status_code == 302
    sub = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc123", "keys": {"p256dh": "BPkey", "auth": "authkey"}}
    r = c.post("/app/push/subscribe", json=sub)
    assert r.status_code == 200 and r.get_json()["device"] == "Chrome on Android"
    assert c.post("/app/push/subscribe", json=sub).status_code == 200  # same device again: no duplicate
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(PushSubscription.id))
                                 .execution_options(skip_tenant_filter=True)) == 1
        u = db.session.scalar(db.select(User).where(User.email == "efua@alpha.example.com")
                              .execution_options(skip_tenant_filter=True))
        from app.services.notifications import notify
        from app.tenancy import set_tenant
        set_tenant(u.organization_id)
        notify(u, "Leave approved", "Annual leave 2–6 Mar", "/app/leave/requests/9")
        notify(u, "Hearing scheduled for ER/2026/0003", "4 May", "/app/me/cases/3")
        db.session.commit()
    runner = app.test_cli_runner()
    assert "Delivered" in runner.invoke(args=["notifications", "deliver"]).output
    pushes = [m for m in OUT if m["channel"] == "push"]
    assert len(pushes) == 2
    leave, case = (json.loads(p["payload"]) for p in pushes)
    assert leave == {"title": "Leave approved", "body": "Annual leave 2–6 Mar", "url": "/app/leave/requests/9",
                     "tag": "leave", "org": "Alpha School"}
    assert "ER/2026" not in json.dumps(case) and case["title"] == "Update on a confidential matter"
    # page shows the device; a 410 from the push service removes it
    assert "Chrome on Android" in _main(c.get("/account/notifications"))
    monkeypatch.setattr(channels, "send_push", lambda **kw: (_ for _ in ()).throw(
        channels.DeliveryError("Push refused (410): gone", permanent=True)))
    r = c.post("/app/push/test")
    assert r.get_json() == {"status": "ok", "sent": 0, "devices": 1}
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(PushSubscription.id))
                                 .execution_options(skip_tenant_filter=True)) == 0
    assert c.post("/app/push/subscribe", json={"endpoint": "http://insecure", "keys": {}}).status_code == 400


def test_push_unsubscribe_and_device_handover(app, two_tenants):
    sub = {"endpoint": "https://updates.push.services.mozilla.com/wpush/v2/xyz", "keys": {"p256dh": "k", "auth": "a"}}
    efua = member_client(app, "efua@alpha.example.com")
    ama = two_tenants["client_a"]
    efua.post("/app/push/subscribe", json=sub)
    ama.post("/app/push/subscribe", json=sub)  # the phone changed hands
    with app.app_context():
        rows = db.session.scalars(db.select(PushSubscription).execution_options(skip_tenant_filter=True)).all()
        owner = db.session.get(User, rows[0].user_id).email
    assert len(rows) == 1 and owner == "ama@alpha.example.com"
    assert ama.post("/app/push/unsubscribe", json={"endpoint": sub["endpoint"]}).get_json()["removed"] == 1


def test_vapid_key_generation():
    from app import create_app
    a = create_app("testing")
    out = a.test_cli_runner().invoke(args=["pwa", "vapid-keys"]).output
    pub = out.split("VAPID_PUBLIC_KEY=")[1].split()[0]
    raw = base64.urlsafe_b64decode(pub + "=" * (-len(pub) % 4))
    assert len(raw) == 65 and raw[0] == 4  # uncompressed P-256 point, as browsers expect


# ---------------------------------------------------------------- PDFs
def _approved_run(app, pay):  # noqa: F811 - pytest fixture
    ca, c_fin = pay["client_a"], pay["c_fin"]
    run_id = create_run(ca)
    ca.post(f"/app/payroll/runs/{run_id}/calculate")
    ca.post(f"/app/payroll/runs/{run_id}/submit")
    r = c_fin.post(f"/app/payroll/runs/{run_id}/approve", follow_redirects=True)
    assert b"Payroll approved" in r.data
    return run_id


def test_payslip_pdf_is_password_protected_and_audited(app, pay):  # noqa: F811 - pytest fixture
    _set(app, pay["ama"], date_of_birth=date(1990, 5, 14))
    _set(app, pay["kojo"], date_of_birth=None)
    run_id = _approved_run(app, pay)
    with app.app_context():
        line_id = db.session.get(PayrollRun, run_id).lines[0].id
        line = [ln for ln in db.session.get(PayrollRun, run_id).lines if ln.employee_id == pay["ama"]][0]
        line_id = line.id
    c_ama = pay["c_ama"]
    page = _main(c_ama.get(f"/app/payroll/payslips/{line_id}"))
    assert "Download PDF" in page
    r = c_ama.get(f"/app/payroll/payslips/{line_id}.pdf")
    assert r.status_code == 200 and r.mimetype == "application/pdf" and r.headers["Cache-Control"] == "no-store"
    assert PdfReader(io.BytesIO(r.data)).is_encrypted
    with pytest.raises(AssertionError):
        _text(r.data, "wrong")
    text = _text(r.data, "14051990")
    assert "PAYSLIP" in text and "Ama Mensah" in text and "Net pay" in text and "GHS" in text
    assert "Income tax (PAYE)" in text and "SSNIT (5.5%)" in text
    # Kojo has no date of birth: his staff number opens it
    kojo_line = [ln for ln in _lines(app, run_id) if ln[1] == pay["kojo"]][0]
    data = pay["client_a"].get(f"/app/payroll/payslips/{kojo_line[0]}.pdf").data
    assert "Kojo Boateng" in _text(data, pay["num"][pay["kojo"]])
    # other employees cannot download it; audit recorded
    assert member_client(app, "efua@alpha.example.com").get(f"/app/payroll/payslips/{line_id}.pdf").status_code \
        in (403, 404)
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(AuditLog.id)).where(
            AuditLog.action == "payroll.payslip_downloaded").execution_options(skip_tenant_filter=True)) == 2


def _lines(app, run_id):
    with app.app_context():
        return [(ln.id, ln.employee_id) for ln in db.session.get(PayrollRun, run_id).lines]


def test_payslips_emailed_as_pdf_when_enabled(app, pay):  # noqa: F811 - pytest fixture
    ca = pay["client_a"]
    r = ca.post("/app/payroll/settings", data={"pay_day": 28, "proration_basis": "working_days",
                                               "overtime_multiplier": "1.5", "hours_per_month": "173.33",
                                               "payslip_note": "", "email_payslips": "y",
                                               "payslip_password": "staff_number"}, follow_redirects=True)
    assert b"Payroll settings saved" in r.data
    run_id = _approved_run(app, pay)
    with app.app_context():
        msgs = db.session.scalars(db.select(OutboundMessage).where(OutboundMessage.category == "payroll")
                                  .execution_options(skip_tenant_filter=True)).all()
        payslip_msgs = [m for m in msgs if m.subject and "Your payslip" in m.subject]
        assert len(payslip_msgs) == 1  # only Ama has a user account
        m = payslip_msgs[0]
        assert m.attachments[0]["generate"] == "payslip" and "staff number" in m.body_text
        assert pay["num"][pay["ama"]] not in m.body_text  # the password itself is never e-mailed
    res = app.test_cli_runner().invoke(args=["notifications", "deliver"])
    assert "Delivered" in res.output, repr(res.exception)
    mail = [x for x in OUT if x.get("subject", "").endswith(f"Your payslip for {_label(app, run_id)}")][0]
    att = mail["attachments"][0]
    assert att["filename"].endswith(".pdf") and att["mimetype"] == "application/pdf"
    assert "Ama Mensah" in _text(base64.b64decode(att["content_b64"]), pay["num"][pay["ama"]])


def _label(app, run_id):
    with app.app_context():
        return db.session.get(PayrollRun, run_id).label


def test_invoice_pdf(app, two_tenants):
    from tests.test_billing import _end_trial, _run
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _end_trial(app, org)
    _run(app)
    with app.app_context():
        inv = db.session.scalar(db.select(Invoice).execution_options(skip_tenant_filter=True))
        iid, number = inv.id, inv.number
    r = ca.get(f"/app/billing/invoices/{iid}.pdf")
    assert r.status_code == 200 and r.mimetype == "application/pdf"
    text = _text(r.data)
    assert "TAX INVOICE" in text and number in text and "Alpha School" in text
    assert "VAT 15%" in text and "NHIL 2.5%" in text and "GETFund Levy 2.5%" in text and "180.00" in text
    assert "GH₵" in text  # the cedi sign survives (embedded Unicode font)
    assert two_tenants["client_b"].get(f"/app/billing/invoices/{iid}.pdf").status_code == 404


def test_payslip_password_rules():
    class E:
        date_of_birth = date(1988, 2, 3)
        employee_number = "KL-0007"
    assert pdf_svc.payslip_password("dob", E) == "03021988"
    assert pdf_svc.payslip_password("staff_number", E) == "KL-0007"
    assert pdf_svc.payslip_password("none", E) is None
    E.date_of_birth = None
    assert pdf_svc.payslip_password("dob", E) == "KL-0007"
    _ = datetime
