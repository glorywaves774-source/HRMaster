"""Stage 17: e-mail and SMS notifications, preferences, outbox delivery and retries, password reset, invitation
e-mails, scheduled-report e-mails, approval digests and approval delegation."""
import base64
import html
import io
import json
import re
import urllib.error
from datetime import date, timedelta

import pytest

from app.extensions import db
from app.models import (ApprovalDelegation, AuditLog, LeaveRequest, MessagingSettings, Notification,
                        NotificationPreference, Organization, OutboundMessage, User, utcnow)
from app.services import channels
from app.services import notifications as svc
from tests.conftest import PASSWORD, add_member, member_client
from tests.test_leave import apply, last_request, lv, monday  # noqa: F401 - lv is a fixture

OUT = channels.MEMORY_OUTBOX


@pytest.fixture(autouse=True)
def _clear_outbox():
    OUT.clear()
    yield
    OUT.clear()


def _main(resp):
    return html.unescape(resp.get_data(as_text=True).split('id="main"', 1)[-1])


def _user(app, email):
    with app.app_context():
        u = db.session.scalar(db.select(User).where(User.email == email).execution_options(skip_tenant_filter=True))
        db.session.expunge(u)
        return u


_BASE = {"id": 0}


def _mark(app):
    """Ignore messages queued while fixtures set up workspaces (welcome notes etc.)."""
    with app.app_context():
        _BASE["id"] = db.session.scalar(db.select(db.func.max(OutboundMessage.id))
                                        .execution_options(skip_tenant_filter=True)) or 0
        db.session.execute(OutboundMessage.__table__.update().where(OutboundMessage.status == "queued")
                           .values(status="cancelled"))
        db.session.commit()
    OUT.clear()


def _msgs(app, *where):
    with app.app_context():
        rows = db.session.scalars(db.select(OutboundMessage).where(OutboundMessage.id > _BASE["id"], *where)
                                  .order_by(OutboundMessage.id)
                                  .execution_options(skip_tenant_filter=True)).all()
        for r in rows:
            _ = (r.to_address, r.body_text, r.body_html, r.attachments)  # decrypt while attached
            db.session.expunge(r)
        return rows


def _deliver(app):
    out = app.test_cli_runner().invoke(args=["notifications", "deliver"])
    assert out.exit_code == 0, out.output
    return out.output


def _notify(app, email, title, body=None, link=None, **kw):
    with app.app_context():
        from app.tenancy import set_tenant
        u = db.session.scalar(db.select(User).where(User.email == email).execution_options(skip_tenant_filter=True))
        set_tenant(u.organization_id)
        svc.notify(u, title, body, link, **kw)
        db.session.commit()


def _settings(app, org_id, **kw):
    with app.app_context():
        s = db.session.scalar(db.select(MessagingSettings).where(MessagingSettings.organization_id == org_id)
                              .execution_options(skip_tenant_filter=True))
        if s is None:
            s = MessagingSettings(organization_id=org_id)
            db.session.add(s)
        for k, v in kw.items():
            setattr(s, k, v)
        db.session.commit()


# ---------------------------------------------------------------- notify → outbox → delivery
def test_notification_is_emailed_by_the_delivery_job(app, two_tenants):
    _mark(app)
    _notify(app, "efua@alpha.example.com", "Leave approved", "Annual leave: 02 Mar – 06 Mar",
            "/app/leave/requests/7")
    (m,) = _msgs(app)
    assert m.status == "queued" and m.category == "leave" and m.to_hint.startswith("ef***@")
    assert "Leave approved" in m.subject and m.subject.startswith("Alpha School:")
    assert "https://hrmaster.test/app/leave/requests/7" in m.body_text and "Change what you receive" in m.body_html
    assert "Delivered 1, failed 0, will retry 0." in _deliver(app)
    (m,) = _msgs(app)
    assert m.status == "sent" and m.provider == "memory"
    assert OUT[-1]["to"] == "efua@alpha.example.com" and OUT[-1]["subject"] == m.subject
    assert "Annual leave: 02 Mar" in OUT[-1]["text"] and "<a href=\"https://hrmaster.test/app/leave/requests/7\"" \
        in OUT[-1]["html"]
    # in-app notification exists too
    with app.app_context():
        assert db.session.scalar(db.select(Notification).where(Notification.title == "Leave approved")
                                 .execution_options(skip_tenant_filter=True)) is not None


def test_preferences_control_channels_and_account_is_locked(app, two_tenants):
    _mark(app)
    c = member_client(app, "efua@alpha.example.com")
    page = _main(c.get("/account/notifications"))
    assert "Account &amp; security" in page or "Account & security" in page
    form = {f"{k}:in_app": "on" for k in svc.CATEGORIES}
    form.update({f"{k}:email": "on" for k in svc.CATEGORIES if k != "leave"})
    form.pop("general:in_app")
    form.pop("general:email")
    assert c.post("/account/notifications", data=form, follow_redirects=True).status_code == 200
    _notify(app, "efua@alpha.example.com", "Leave approved", None, "/app/leave/requests/1")
    _notify(app, "efua@alpha.example.com", "Something else", None, None)
    assert _msgs(app) == []  # leave e-mail off; "general" defaults to no e-mail
    with app.app_context():
        titles = [n.title for n in db.session.scalars(db.select(Notification).execution_options(
            skip_tenant_filter=True))]
    assert "Leave approved" in titles and "Something else" not in titles  # in-app for "Other" switched off
    # Account e-mails cannot be switched off
    c.post("/account/notifications", data={})
    u = _user(app, "efua@alpha.example.com")
    with app.app_context():
        p = svc.preferences(db.session.get(User, u.id))
    assert p["account"]["email"] is True and p["account"]["in_app"] is True and p["leave"]["email"] is False


def test_confidential_and_pay_details_never_leave_the_app(app, two_tenants):
    _mark(app)
    _notify(app, "efua@alpha.example.com", "Hearing scheduled for case ER/2026/0003", "Hearing on 4 May",
            "/app/me/cases/3")
    _notify(app, "ama@alpha.example.com", "Payroll for Oct 2026 is ready for approval",
            "12 employees · net GHS 45,000.00", "/app/payroll/runs/1", category="approvals", private_body=True)
    rel, pay = _msgs(app)
    assert "ER/2026" not in rel.subject + rel.body_text + rel.body_html and "Hearing" not in rel.body_text
    assert "confidential matter" in rel.subject
    assert "45,000" not in pay.body_text + pay.body_html and "ready for approval" in pay.subject
    with app.app_context():  # the in-app notification keeps the details
        n = db.session.scalar(db.select(Notification).where(Notification.title.like("Payroll for Oct%"))
                              .execution_options(skip_tenant_filter=True))
        assert "45,000" in n.body


def test_sms_needs_org_opt_in_phone_and_respects_monthly_cap(app, two_tenants):
    _mark(app)
    org = two_tenants["org_a"]
    with app.app_context():
        u = db.session.scalar(db.select(User).where(User.email == "efua@alpha.example.com")
                              .execution_options(skip_tenant_filter=True))
        u.phone = "024 411 1222"
        db.session.add(NotificationPreference(organization_id=org, user_id=u.id, category="leave", in_app=True,
                                              email=False, sms=True))
        db.session.commit()
    _notify(app, "efua@alpha.example.com", "Leave approved", None, "/app/leave/requests/1")
    assert _msgs(app) == []  # SMS off for the organization
    _settings(app, org, sms_enabled=True, sms_sender_id="ALPHA", sms_monthly_limit=1)
    _notify(app, "efua@alpha.example.com", "Leave approved", None, "/app/leave/requests/1")
    _notify(app, "efua@alpha.example.com", "Leave approved again", None, "/app/leave/requests/2")
    first, second = _msgs(app)
    assert first.channel == "sms" and first.to_address == "233244111222" and first.status == "queued"
    assert second.status == "skipped" and "limit" in second.last_error
    _deliver(app)
    assert OUT[-1] == {"channel": "sms", "to": "233244111222", "sender": "ALPHA",
                       "text": "Alpha School: Leave approved. https://hrmaster.test/app/leave/requests/1"}
    assert channels.normalize_msisdn("0244111222") == "233244111222"
    assert channels.normalize_msisdn("+233 24 411 1222") == "233244111222"
    assert channels.normalize_msisdn("12345") is None and channels.normalize_msisdn("02441112") is None


def test_retries_with_backoff_then_failure_and_manual_retry(app, two_tenants, monkeypatch):
    _mark(app)
    calls = {"n": 0}

    def flaky(**kw):
        calls["n"] += 1
        raise channels.DeliveryError("HTTP 503: try later")
    monkeypatch.setattr(channels, "send_email", flaky)
    _notify(app, "efua@alpha.example.com", "Leave approved", None, "/app/leave/requests/1")
    _deliver(app)
    (m,) = _msgs(app)
    assert m.status == "queued" and m.attempts == 1 and "503" in m.last_error
    _deliver(app)
    assert calls["n"] == 1  # not due yet: next attempt is a minute later
    with app.app_context():  # run through every retry
        for _ in range(6):
            db.session.execute(OutboundMessage.__table__.update().values(next_attempt_at=utcnow() - timedelta(seconds=1)))
            db.session.commit()
            svc.deliver_due()
    (m,) = _msgs(app)
    assert m.status == "failed" and m.attempts == len(svc.RETRY_MINUTES) + 1
    # Permanent errors fail at once
    monkeypatch.setattr(channels, "send_email", lambda **kw: (_ for _ in ()).throw(
        channels.DeliveryError("HTTP 422: invalid address", permanent=True)))
    _notify(app, "ama@alpha.example.com", "Welcome", None, "/account/")
    _deliver(app)
    assert _msgs(app)[-1].status == "failed" and _msgs(app)[-1].attempts == 1
    # An administrator can retry from the delivery log
    monkeypatch.undo()
    ca = two_tenants["client_a"]
    log = _main(ca.get("/app/settings/notifications/log?status=failed"))
    assert "HTTP 422" in log and "ef***@" in log
    r = ca.post(f"/app/settings/notifications/log/{m.id}/retry", follow_redirects=True)
    assert "Queued again" in _main(r)
    _deliver(app)
    assert _msgs(app)[0].status == "sent"


def test_password_reset_flow(app, two_tenants):
    _mark(app)
    c = app.test_client()
    assert "Forgot password?" in c.get("/login").get_data(as_text=True)
    r = c.post("/forgot-password", data={"email": "nobody@nowhere.example.com"})
    assert "Check your e-mail" in _main(r) and _msgs(app) == []  # no account: same answer, nothing sent
    r = c.post("/forgot-password", data={"email": "EFUA@alpha.example.com"})
    assert "Check your e-mail" in _main(r)
    (m,) = _msgs(app)
    assert m.status == "sent" and m.priority == 1  # urgent: sent immediately, not left for the cron job
    link = re.search(r"https?://\S+/reset-password/\S+", OUT[-1]["text"]).group(0)
    token_path = "/" + link.split("/", 3)[3]
    assert c.get(token_path).status_code == 200
    r = c.post(token_path, data={"password": "short", "confirm": "short"})
    assert r.status_code == 200 and "at least" in _main(r).lower()
    r = c.post(token_path, data={"password": "NewPassw0rd2026", "confirm": "NewPassw0rd2026"}, follow_redirects=True)
    assert "Your password has been changed" in _main(r)
    assert c.get(token_path).status_code == 400  # single use: the password changed
    r = c.post("/login", data={"email": "efua@alpha.example.com", "password": "NewPassw0rd2026"})
    assert r.status_code == 302
    assert c.get("/reset-password/not-a-token").status_code == 400
    # a security notice is e-mailed and audited
    assert any("Your password was changed" in (x.subject or "") for x in _msgs(app))
    with app.app_context():
        actions = {a.action for a in db.session.scalars(db.select(AuditLog).execution_options(skip_tenant_filter=True))}
    assert {"auth.password_reset_requested", "auth.password_reset"} <= actions


def test_password_reset_is_throttled_and_tokens_expire(app, two_tenants, monkeypatch):
    _mark(app)
    c = app.test_client()
    for _ in range(5):
        c.post("/forgot-password", data={"email": "efua@alpha.example.com"})
    assert len(_msgs(app, OutboundMessage.dedupe_key == "password-reset")) == 3
    from app.services import accounts
    with app.app_context():
        u = db.session.scalar(db.select(User).where(User.email == "efua@alpha.example.com")
                              .execution_options(skip_tenant_filter=True))
        token = accounts.password_reset_token(u)
        app.config["PASSWORD_RESET_MINUTES"] = 0
        import time
        time.sleep(1.1)
        assert accounts.user_from_reset_token(token) is None
        app.config["PASSWORD_RESET_MINUTES"] = 60
        assert accounts.user_from_reset_token(token).id == u.id


def test_invitation_is_emailed(app, two_tenants):
    _mark(app)
    ca = two_tenants["client_a"]
    r = ca.post("/app/team/invite", data={"email": "kojo@alpha.example.com", "full_name": "Kojo Mensah",
                                          "role": "hr_officer"})
    page = _main(r)
    assert r.status_code == 200 and "We e-mailed the invitation to kojo@alpha.example.com" in page
    link = re.search(r'value="([^"]+/invite/[^"]+)"', r.get_data(as_text=True)).group(1)
    assert OUT[-1]["to"] == "kojo@alpha.example.com" and link in OUT[-1]["text"]
    assert "invited you to Alpha School" in OUT[-1]["subject"] and "Accept invitation" in OUT[-1]["html"]


def test_org_settings_test_message_and_email_switch(app, two_tenants):
    _mark(app)
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    assert member_client(app, "efua@alpha.example.com").get("/app/settings/notifications").status_code == 403
    r = ca.get("/app/settings/notifications")
    assert r.status_code == 200 and "Memory" in _main(r)
    r = ca.post("/app/settings/notifications", data={"email_enabled": "", "sender_name": "Alpha HR",
                                                     "reply_to": "hr@alpha.example.com", "sms_enabled": "y",
                                                     "sms_sender_id": "ALPHA HR", "sms_monthly_limit": "50"},
                follow_redirects=True)
    assert "Notification settings saved" in _main(r)
    r = ca.post("/app/settings/notifications/test", data={"t-channel": "email", "t-to": "ama@alpha.example.com"},
                follow_redirects=True)
    assert "Test e-mail sent to am***@alpha.example.com via memory" in _main(r)
    assert OUT[-1]["from"] == "Alpha HR <hr@hrmaster.test>" and OUT[-1]["reply_to"] == "hr@alpha.example.com"
    r = ca.post("/app/settings/notifications/test", data={"t-channel": "sms", "t-to": "not a number"},
                follow_redirects=True)
    assert "not a valid mobile number" in _main(r)
    r = ca.post("/app/settings/notifications/test", data={"t-channel": "sms", "t-to": "0201234567"},
                follow_redirects=True)
    assert "Test SMS sent" in _main(r) and OUT[-1]["sender"] == "ALPHA HR"
    # E-mail switched off for the organization: only account e-mails go out
    n_before = len(_msgs(app))
    _notify(app, "efua@alpha.example.com", "Leave approved", None, "/app/leave/requests/1")
    _notify(app, "efua@alpha.example.com", "Security notice", None, "/account/", category="account")
    new = _msgs(app)[n_before:]
    assert [m.category for m in new] == ["account"]
    # Org B cannot see or retry org A's messages
    cb = two_tenants["client_b"]
    assert "ama" not in _main(cb.get("/app/settings/notifications/log"))
    assert cb.post(f"/app/settings/notifications/log/{new[0].id}/retry").status_code == 404
    _ = org


def test_http_backends_send_the_documented_requests(app, monkeypatch):
    _mark(app)
    seen = []

    class Resp:
        def __init__(self, body):
            self.body = body

        def read(self):
            return json.dumps(self.body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        seen.append({"url": req.full_url, "headers": {k.lower(): v for k, v in req.header_items()},
                     "json": json.loads(req.data)})
        if "resend" in req.full_url:
            return Resp({"id": "re_123"})
        if "hubtel" in req.full_url:
            return Resp({"messageId": "hb-1", "status": 0})
        return Resp({"status": "success", "data": [{"recipient": "233244111222", "id": "ark-9"}]})
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    with app.app_context():
        app.config.update(EMAIL_BACKEND="resend", RESEND_API_KEY="re_test", SMS_BACKEND="hubtel",
                          HUBTEL_CLIENT_ID="cid", HUBTEL_CLIENT_SECRET="sec", ARKESEL_API_KEY="ak")
        pid = channels.send_email(to="a@b.gh", subject="Hi", text="Body", html="<p>Body</p>", reply_to="hr@x.gh",
                                  attachments=[{"filename": "r.xlsx", "mimetype": "x/y",
                                                "content_b64": base64.b64encode(b"x").decode()}],
                                  idempotency_key="hrm-1")
        assert pid == "re_123"
        assert seen[-1]["url"] == "https://api.resend.com/emails"
        assert seen[-1]["headers"]["authorization"] == "Bearer re_test" and seen[-1]["headers"]["idempotency-key"] == "hrm-1"
        assert seen[-1]["json"]["to"] == ["a@b.gh"] and seen[-1]["json"]["attachments"][0]["filename"] == "r.xlsx"
        assert channels.send_sms(to="0244111222", text="Hello", sender_id="KENTE") == "hb-1"
        assert seen[-1]["url"] == "https://smsc.hubtel.com/v1/messages/send"
        assert seen[-1]["headers"]["authorization"] == "Basic " + base64.b64encode(b"cid:sec").decode()
        assert seen[-1]["json"] == {"From": "KENTE", "To": "233244111222", "Content": "Hello"}
        app.config["SMS_BACKEND"] = "arkesel"
        assert channels.send_sms(to="0244111222", text="Hello") == "ark-9"
        assert seen[-1]["url"] == "https://sms.arkesel.com/api/v2/sms/send" and seen[-1]["headers"]["api-key"] == "ak"
        assert seen[-1]["json"] == {"sender": "HRMaster", "message": "Hello", "recipients": ["233244111222"]}

        def http_error(code):
            def f(req, timeout):
                raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(b'{"message":"bad"}'))
            return f
        monkeypatch.setattr("urllib.request.urlopen", http_error(401))
        with pytest.raises(channels.DeliveryError) as e:
            channels.send_email(to="a@b.gh", subject="Hi", text="x")
        assert e.value.permanent
        monkeypatch.setattr("urllib.request.urlopen", http_error(503))
        with pytest.raises(channels.DeliveryError) as e:
            channels.send_sms(to="0244111222", text="x")
        assert not e.value.permanent
        app.config.update(EMAIL_BACKEND="memory", SMS_BACKEND="memory")


# ---------------------------------------------------------------- approvals: digest and delegation
def test_daily_digest_for_waiting_approvals(app, lv):  # noqa: F811 - pytest fixture
    _mark(app)
    start = monday(3)
    apply(lv["c_wk"], app, "ANNUAL", start, start + timedelta(days=1))
    req = last_request(app)
    runner = app.test_cli_runner()
    out = runner.invoke(args=["notifications", "remind"])
    assert "Queued 0 approval digest" in out.output  # not waiting for more than a day yet
    with app.app_context():
        db.session.get(LeaveRequest, req.id).created_at = utcnow() - timedelta(days=3)
        db.session.commit()
    out = runner.invoke(args=["notifications", "remind"])
    assert "Queued" in out.output and "Queued 0" not in out.output
    out = runner.invoke(args=["notifications", "remind"])
    assert "Queued 0 approval digest" in out.output  # at most one a day
    with app.app_context():
        mary = db.session.scalar(db.select(User).where(User.email == "mary@alpha.example.com")
                                 .execution_options(skip_tenant_filter=True))
        n = db.session.scalar(db.select(Notification).where(Notification.user_id == mary.id,
                                                            Notification.title.like("Waiting for your approval%"))
                              .execution_options(skip_tenant_filter=True))
        assert n is not None and "1 leave request" in n.body and n.link == "/app/leave/approvals"
    assert any(m.category == "approvals" and "Waiting for your approval" in m.subject for m in _msgs(app))


def test_approval_delegation(app, lv):  # noqa: F811 - pytest fixture
    _mark(app)
    org = lv["org_a"]
    add_member(app, org, "deputy@alpha.example.com", "supervisor")
    c_dep = member_client(app, "deputy@alpha.example.com")
    c_mgr = lv["c_mgr"]
    today = date.today()
    # Validation: not to self, only to people who can approve
    mary = _user(app, "mary@alpha.example.com")
    efua = _user(app, "efua@alpha.example.com")
    r = c_mgr.post("/account/delegations", data={"delegate_id": efua.id, "start_date": today.isoformat(),
                                                 "end_date": (today + timedelta(days=5)).isoformat()},
                   follow_redirects=True)
    assert "Not a valid choice" in _main(r)  # employees are not offered as delegates
    dep = _user(app, "deputy@alpha.example.com")
    start = monday(3)
    apply(lv["c_wk"], app, "ANNUAL", start, start + timedelta(days=1))
    req = last_request(app)
    assert c_dep.post(f"/app/leave/requests/{req.id}/approve", data={"note": ""}).status_code in (403, 404, 302)
    with app.app_context():
        assert db.session.get(LeaveRequest, req.id).status == "pending"
    r = c_mgr.post("/account/delegations", data={"delegate_id": dep.id, "start_date": today.isoformat(),
                                                 "end_date": (today + timedelta(days=5)).isoformat(),
                                                 "note": "Annual leave"}, follow_redirects=True)
    assert "Delegation saved" in _main(r)
    # the deputy is told, sees the request in their queue, and can approve
    with app.app_context():
        assert db.session.scalar(db.select(Notification).where(Notification.user_id == dep.id,
                                                               Notification.title.like("%asked you to approve%"))
                                 .execution_options(skip_tenant_filter=True)) is not None
    assert f"/app/leave/requests/{req.id}" in c_dep.get("/app/leave/approvals").get_data(as_text=True)
    r = c_dep.post(f"/app/leave/requests/{req.id}/approve", data={"note": "Enjoy"}, follow_redirects=True)
    with app.app_context():
        rq = db.session.get(LeaveRequest, req.id)
        assert rq.status == "approved" and rq.approvals[0].decided_by_id == dep.id
        note = rq.approvals[0].note
        assert note == "Enjoy — decided by Deputy on behalf of Mary", note  # user display names
    # overlapping delegations are refused; cancelling ends the delegate's authority
    r = c_mgr.post("/account/delegations", data={"delegate_id": dep.id, "start_date": today.isoformat(),
                                                 "end_date": (today + timedelta(days=2)).isoformat()},
                   follow_redirects=True)
    assert "already have a delegation" in _main(r)
    with app.app_context():
        d = db.session.scalar(db.select(ApprovalDelegation).execution_options(skip_tenant_filter=True))
        did = d.id
    assert c_dep.post(f"/account/delegations/{did}/cancel").status_code == 404  # only the delegator cancels
    c_mgr.post(f"/account/delegations/{did}/cancel")
    apply(lv["c_man"], app, "ANNUAL", start + timedelta(days=7), start + timedelta(days=8))
    req2 = last_request(app)
    c_dep.post(f"/app/leave/requests/{req2.id}/approve", data={"note": ""})
    with app.app_context():
        assert db.session.get(LeaveRequest, req2.id).status == "pending"
    _ = (mary, org)


def test_scheduled_report_is_emailed_with_excel(app, two_tenants):
    _mark(app)
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    with app.app_context():
        db.session.get(Organization, org).plan = "business"
        db.session.commit()
    admin = _user(app, "ama@alpha.example.com")
    r = ca.post("/app/reports/schedules/new", data={
        "name": "Monthly headcount", "report_key": "headcount", "frequency": "monthly", "range_key": "last_month",
        "department_id": "0", "employment_type": "", "active": "y", "email_copy": "y", "attach_excel": "y",
        "recipients": [str(admin.id)]}, follow_redirects=True)
    assert "Schedule saved" in _main(r)
    from app.models import ReportSchedule
    with app.app_context():
        s = db.session.scalar(db.select(ReportSchedule).execution_options(skip_tenant_filter=True))
        due = s.next_run_on
    app.test_cli_runner().invoke(args=["reports", "run-scheduled", "--date", due.isoformat()])
    (m,) = [x for x in _msgs(app) if x.category == "reports"]
    assert m.subject.endswith("Scheduled report: Monthly headcount") and len(m.attachments) == 1
    _deliver(app)
    att = OUT[-1]["attachments"][0]
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(base64.b64decode(att["content_b64"])))
    assert att["filename"].startswith("headcount-") and wb.sheetnames[0] == "Summary"


def test_login_page_and_preferences_need_sign_in(app, two_tenants):
    _mark(app)
    c = app.test_client()
    assert c.get("/account/notifications").status_code in (302, 401)
    assert c.get("/forgot-password").status_code == 200
    c2 = member_client(app, "efua@alpha.example.com")
    assert c2.get("/forgot-password").status_code == 302  # already signed in
    _ = PASSWORD
