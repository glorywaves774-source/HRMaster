"""Notifications (in-app since Stage 3; e-mail and SMS since Stage 17).

``notify(user, title, ...)`` is the single entry point used by every module. It:

1. works out the **category** (explicit, or inferred from the link: /app/leave → leave, …);
2. reads the user's **preferences** for that category (defaults in ``CATEGORIES``);
3. stores the in-app notification;
4. queues an **e-mail** and/or **SMS** in the outbox (``OutboundMessage``) when the user and the organization
   allow it. ``flask notifications deliver`` (cron, every few minutes) sends them with retries.

Privacy rules
* Confidential categories (employee relations) never put details in an e-mail or SMS: the message only says
  there is an update and asks the person to sign in.
* Pay figures are never put in e-mail or SMS; payslip messages link to the app.
* SMS is off until the organization turns it on, and is capped per month.
"""
from datetime import date, datetime, timedelta, timezone

from flask import current_app, g, has_app_context, has_request_context, request
from sqlalchemy import func, select, update

from app.extensions import db
from app.models import (MessagingSettings, Notification, NotificationPreference, Organization, OutboundMessage,
                        utcnow)

# key: (label, description, default_email, default_sms, locked)
CATEGORIES = {
    "approvals": ("Waiting for my approval", "Leave, training, payroll and other requests you need to decide on",
                  True, False, False),
    "leave": ("My leave", "Decisions on your leave requests and leave reminders", True, False, False),
    "attendance": ("Attendance", "Corrections to your attendance record", False, False, False),
    "payroll": ("Pay", "Payslips ready, payroll runs returned or approved (no amounts are ever e-mailed)",
                True, False, False),
    "documents": ("Documents & letters", "Letters to sign, policies to acknowledge and expiring documents",
                  True, False, False),
    "requests": ("HR requests", "Updates on your HR requests and profile changes", True, False, False),
    "performance": ("Performance", "Appraisal steps and objectives", True, False, False),
    "training": ("Training", "Nominations, confirmations and certificates", True, False, False),
    "recruitment": ("Recruitment", "Interviews to score and hiring updates", True, False, False),
    "relations": ("Employee relations", "Confidential case updates — e-mails only say there is an update",
                  True, False, False),
    "reports": ("Reports", "Scheduled reports delivered to you", True, False, False),
    "announcements": ("Announcements", "Company announcements", True, False, False),
    "billing": ("Billing", "Invoices, payments, trial and renewal notices (administrators)", True, False, False),
    "account": ("Account & security", "Invitations, password resets and security notices (always e-mailed)",
                True, False, True),
    "general": ("Other", "Everything else", False, False, False),
}
CONFIDENTIAL = {"relations"}
LINK_CATEGORIES = [
    ("/app/leave", "leave"), ("/app/me/leave", "leave"), ("/app/attendance", "attendance"),
    ("/app/me/attendance", "attendance"), ("/app/payroll", "payroll"), ("/app/me/payslips", "payroll"),
    ("/app/documents", "documents"), ("/app/me/library", "documents"), ("/app/me/letters", "documents"),
    ("/app/me/sign", "documents"), ("/app/me/documents", "documents"), ("/app/requests", "requests"),
    ("/app/hr-desk", "requests"), ("/app/me/requests", "requests"), ("/app/performance", "performance"),
    ("/app/me/appraisals", "performance"), ("/app/training", "training"), ("/app/me/training", "training"),
    ("/app/recruitment", "recruitment"), ("/app/relations", "relations"), ("/app/me/cases", "relations"),
    ("/app/reports", "reports"), ("/app/billing", "billing"), ("/app/announcements", "announcements"), ("/app/team", "account"),
    ("/account", "account"),
]
RETRY_MINUTES = [1, 5, 15, 60, 240]  # then the message is marked failed
SMS_MAX = 300


def _render(name, **ctx):
    """Render an e-mail template without request context processors (works from cron/CLI too)."""
    return current_app.jinja_env.get_template(name).render(**ctx)


def infer_category(link):
    for prefix, cat in LINK_CATEGORIES:
        if link and link.startswith(prefix):
            return cat
    return "general"


# ---------------------------------------------------------------- settings & preferences
def get_settings(org_id):
    cache = g.setdefault("_messaging_settings", {}) if has_app_context() else {}
    if org_id in cache:
        return cache[org_id]
    s = db.session.scalar(select(MessagingSettings).where(MessagingSettings.organization_id == org_id)
                          .execution_options(skip_tenant_filter=True))
    if s is None:
        s = MessagingSettings(organization_id=org_id, email_enabled=True, sms_enabled=False, sms_monthly_limit=500)
    cache[org_id] = s
    return s


def preferences(user):
    """{category: {"in_app", "email", "sms"}} with defaults filled in."""
    rows = {p.category: p for p in db.session.scalars(
        select(NotificationPreference).where(NotificationPreference.user_id == user.id)
        .execution_options(skip_tenant_filter=True))}
    out = {}
    for key, (_, _, d_email, d_sms, locked) in CATEGORIES.items():
        p = rows.get(key)
        out[key] = {"in_app": True if p is None else p.in_app,
                    "email": True if locked else (d_email if p is None else p.email),
                    "sms": d_sms if p is None else p.sms, "locked": locked}
    return out


def save_preferences(user, values):
    """``values``: {category: {"in_app", "email", "sms"}}. Locked categories keep e-mail on."""
    existing = {p.category: p for p in db.session.scalars(
        select(NotificationPreference).where(NotificationPreference.user_id == user.id))}
    for key, (_, _, _, _, locked) in CATEGORIES.items():
        v = values.get(key, {})
        p = existing.get(key)
        if p is None:
            p = NotificationPreference(organization_id=user.organization_id, user_id=user.id, category=key)
            db.session.add(p)
        p.in_app = bool(v.get("in_app")) or locked
        p.email = True if locked else bool(v.get("email"))
        p.sms = bool(v.get("sms"))


def phone_for(user):
    if user.phone:
        return user.phone
    from app.models import Employee
    emp = db.session.scalar(select(Employee).where(Employee.user_id == user.id)
                            .execution_options(skip_tenant_filter=True))
    return emp.phone if emp is not None else None


def sms_used_this_month(org_id, today=None):
    today = today or date.today()
    start = datetime(today.year, today.month, 1, tzinfo=timezone.utc)
    return db.session.scalar(select(func.count(OutboundMessage.id)).where(
        OutboundMessage.organization_id == org_id, OutboundMessage.channel == "sms",
        OutboundMessage.status.in_(("queued", "sent")), OutboundMessage.created_at >= start)
        .execution_options(skip_tenant_filter=True)) or 0


# ---------------------------------------------------------------- the entry point
def notify(user, title, body=None, link=None, icon="bell", category=None, email=True, sms=True, private_body=False):
    """In-app notification plus queued e-mail/SMS according to preferences. Returns the in-app row (or None).

    ``private_body``: the body stays in the app (e.g. payroll totals) and is never e-mailed."""
    if user is None:
        return None
    cat = category if category in CATEGORIES else infer_category(link)
    prefs = preferences(user)[cat]
    n = None
    if prefs["in_app"] or prefs["locked"]:
        n = Notification(organization_id=user.organization_id, user_id=user.id, title=title[:160],
                         body=(body or None) and body[:500], link=link, icon=icon)
        db.session.add(n)
    if not user.active or user.organization_id is None:
        return n
    settings = get_settings(user.organization_id)
    if email and prefs["email"] and (settings.email_enabled or cat == "account"):
        queue_email(user, title, None if private_body or cat == "payroll" else body, link, cat, settings=settings)
    if sms and prefs["sms"] and settings.sms_enabled:
        queue_sms(user, title, link, cat, settings=settings)
    if prefs["in_app"] or prefs["locked"]:  # Stage 19: push mirrors in-app, on the devices the user enabled
        queue_push(user, title, None if private_body or cat == "payroll" else body, link, cat)
    return n


def push_payload(title, body, link, category, org_id):
    import json
    if category in CONFIDENTIAL:
        title, body = "Update on a confidential matter", "Open HRMaster+ to read it."
    return json.dumps({"title": title[:120], "body": (body or "")[:200], "url": link or "/app/",
                       "tag": category, "org": org_name(org_id)[:60]})


def queue_push(user, title, body, link, category):
    from app.models import PushSubscription
    from app.services.channels import push_configured
    if not push_configured():
        return []
    subs = db.session.scalars(select(PushSubscription).where(PushSubscription.user_id == user.id)
                              .execution_options(skip_tenant_filter=True)).all()
    out = []
    for sub in subs:
        m = _enqueue(organization_id=user.organization_id, channel="push", category=category, user_id=user.id,
                     to_address=str(sub.id), body_text=push_payload(title, body, link, category, user.organization_id),
                     priority=3)
        m.to_hint = (sub.device_label or "Device")[:60]
        out.append(m)
    return out


# ---------------------------------------------------------------- composing
def absolute(link):
    if not link:
        return None
    if link.startswith("http"):
        return link
    base = current_app.config.get("APP_BASE_URL")
    if not base and has_request_context():
        base = request.host_url.rstrip("/")
    return (base or "") + link


def _mask(addr):
    if "@" in addr:
        name, _, domain = addr.partition("@")
        return (name[:2] + "***@" + domain)[:60]
    return ("*" * max(0, len(addr) - 3) + addr[-3:])[-60:]


def org_name(org_id):
    if org_id is None:
        return "HRMaster+"
    org = db.session.get(Organization, org_id)
    return org.name if org else "HRMaster+"


def compose_email(user, title, body, link, category, org_id=None):
    """(subject, text, html). Confidential categories carry no details."""
    org_id = org_id if org_id is not None else user.organization_id
    name = org_name(org_id)
    url = absolute(link) or absolute("/app/")
    if category in CONFIDENTIAL:
        subject = f"{name}: update on a confidential matter"
        heading = "You have an update on a confidential matter"
        lines = ["For your privacy, details are not sent by e-mail. Sign in to HRMaster+ to read it."]
    else:
        subject = f"{name}: {title}"
        heading = title
        lines = [body] if body else []
    prefs_url = absolute("/account/notifications")
    ctx = {"heading": heading, "lines": lines, "url": url, "org_name": name, "user": user,
           "prefs_url": prefs_url, "category_label": CATEGORIES.get(category, CATEGORIES["general"])[0],
           "locked": CATEGORIES.get(category, CATEGORIES["general"])[4]}
    text = _render("email/notification.txt", **ctx)
    html = _render("email/notification.html", **ctx)
    return subject[:200], text, html


def compose_sms(title, link, category, org_id):
    name = org_name(org_id)[:30]
    if category in CONFIDENTIAL:
        msg = f"{name}: you have an update on a confidential matter. Sign in to HRMaster+ to read it."
    else:
        msg = f"{name}: {title}."
    url = absolute(link)
    if url and len(msg) + len(url) + 1 <= SMS_MAX:
        msg += " " + url
    return msg[:SMS_MAX]


def _enqueue(**kw):
    m = OutboundMessage(**kw)
    m.to_hint = _mask(kw["to_address"])
    db.session.add(m)
    return m


def queue_email(user, title, body, link, category, settings=None, attachments=None, priority=5, dedupe_key=None,
                to_address=None):
    if dedupe_key and _exists(dedupe_key):
        return None
    org_id = user.organization_id if user is not None else None
    subject, text, html = compose_email(user, title, body, link, category, org_id)
    return _enqueue(organization_id=org_id, channel="email", category=category,
                    user_id=user.id if user is not None else None, to_address=to_address or user.email,
                    subject=subject, body_text=text, body_html=html, attachments=attachments, priority=priority,
                    dedupe_key=dedupe_key)


def queue_sms(user, title, link, category, settings=None):
    settings = settings or get_settings(user.organization_id)
    phone = phone_for(user)
    from app.services.channels import normalize_msisdn
    number = normalize_msisdn(phone)
    if number is None:
        return None
    text = compose_sms(title, link, category, user.organization_id)
    over = sms_used_this_month(user.organization_id) >= settings.sms_monthly_limit
    m = _enqueue(organization_id=user.organization_id, channel="sms", category=category, user_id=user.id,
                 to_address=number, body_text=text)
    if over:
        m.status, m.last_error = "skipped", "Monthly SMS limit reached"
    return m


def _exists(key):
    return db.session.scalar(select(OutboundMessage.id).where(OutboundMessage.dedupe_key == key)
                             .execution_options(skip_tenant_filter=True)) is not None


def send_direct_email(to_address, subject_title, lines, link, *, user=None, org_id=None, category="account",
                      priority=1, link_label="Open HRMaster+"):
    """Transactional e-mail not tied to an in-app notification (password reset, invitation)."""
    name = org_name(org_id)
    ctx = {"heading": subject_title, "lines": lines, "url": link, "org_name": name, "user": user,
           "prefs_url": None, "category_label": CATEGORIES[category][0], "locked": True, "link_label": link_label}
    m = _enqueue(organization_id=org_id, channel="email", category=category, user_id=user.id if user else None,
                 to_address=to_address, subject=f"{name}: {subject_title}"[:200],
                 body_text=_render("email/notification.txt", **ctx),
                 body_html=_render("email/notification.html", **ctx), priority=priority)
    return m


# ---------------------------------------------------------------- delivery
def deliver(msg):
    """Try to send one queued message now. Commits nothing; returns the new status."""
    from app.services import channels
    msg.attempts += 1
    try:
        if msg.channel == "email":
            settings = get_settings(msg.organization_id) if msg.organization_id else None
            if msg.attachments and any("generate" in a for a in msg.attachments):
                msg.attachments = resolve_attachments(msg)
            pid = channels.send_email(
                to=msg.to_address, subject=msg.subject or "HRMaster+", text=msg.body_text, html=msg.body_html,
                reply_to=settings.reply_to if settings else None,
                sender_name=settings.sender_name if settings and settings.sender_name else None,
                attachments=msg.attachments or [], idempotency_key=f"hrm-{msg.id}")
            msg.provider = channels.email_backend_name()
        elif msg.channel == "push":
            from app.models import PushSubscription
            sub = db.session.scalar(select(PushSubscription).where(PushSubscription.id == int(msg.to_address))
                                    .execution_options(skip_tenant_filter=True))
            if sub is None:
                raise channels.DeliveryError("The device is no longer registered.", permanent=True)
            try:
                pid = channels.send_push(endpoint=sub.endpoint, p256dh=sub.p256dh, auth=sub.auth,
                                         payload=msg.body_text)
            except channels.DeliveryError as e:
                sub.failures += 1
                if e.permanent:  # the browser unsubscribed or the subscription expired
                    db.session.delete(sub)
                raise
            sub.last_success_at, sub.failures = utcnow(), 0
            msg.provider = "webpush"
        else:
            settings = get_settings(msg.organization_id)
            pid = channels.send_sms(to=msg.to_address, text=msg.body_text, sender_id=settings.sms_sender_id)
            msg.provider = channels.sms_backend_name()
        msg.status, msg.sent_at, msg.provider_message_id, msg.last_error = "sent", utcnow(), (pid or "")[:120], None
    except channels.DeliveryError as e:
        msg.last_error = str(e)[:500]
        if e.permanent or msg.attempts > len(RETRY_MINUTES):
            msg.status = "failed"
        else:
            msg.next_attempt_at = utcnow() + timedelta(minutes=RETRY_MINUTES[msg.attempts - 1])
    return msg.status


def resolve_attachments(msg):
    """Build attachments that are generated at send time (Stage 19 payslip PDFs) so approving a payroll of
    hundreds of people stays fast; the generated file then replaces the placeholder (encrypted at rest)."""
    import base64

    from app.tenancy import clear_tenant, current_tenant_id, set_tenant
    out, previous = [], current_tenant_id()
    db.session.flush()  # earlier messages in this batch may belong to other organizations
    set_tenant(msg.organization_id)
    try:
        for a in msg.attachments:
            if a.get("generate") == "payslip":
                from app.models import Organization, PayrollLine
                from app.services.payroll import payslip_file
                line = db.session.get(PayrollLine, a["line_id"])
                if line is None:
                    continue
                data, name = payslip_file(line, db.session.get(Organization, msg.organization_id))
                out.append({"filename": name, "mimetype": "application/pdf",
                            "content_b64": base64.b64encode(data).decode()})
            else:
                out.append(a)
    finally:
        if previous is None:
            clear_tenant()
        else:
            set_tenant(previous)
    return out


def deliver_now(msg):
    """Best-effort immediate send for urgent messages (after the caller has committed). Failures stay queued."""
    try:
        deliver(msg)
        db.session.commit()
    except Exception:  # noqa: BLE001 - never break the user's request because a provider is down
        db.session.rollback()
        current_app.logger.exception("Immediate delivery failed; the message stays queued")


def deliver_due(limit=200, now=None):
    """Send queued messages whose time has come, most urgent first. Returns counts."""
    now = now or utcnow()
    stmt = (select(OutboundMessage).where(OutboundMessage.status == "queued", OutboundMessage.next_attempt_at <= now)
            .order_by(OutboundMessage.priority, OutboundMessage.id).limit(limit)
            .execution_options(skip_tenant_filter=True))
    if db.engine.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)  # two overlapping cron runs never double-send
    counts = {"sent": 0, "failed": 0, "retry": 0}
    for msg in db.session.scalars(stmt).all():
        status = deliver(msg)
        counts["sent" if status == "sent" else "failed" if status == "failed" else "retry"] += 1
    db.session.commit()
    return counts


def retry(msg):
    if msg.status in ("failed", "skipped"):
        msg.status, msg.next_attempt_at, msg.attempts = "queued", utcnow(), 0


def purge_old(days=180):
    cutoff = utcnow() - timedelta(days=days)
    n = db.session.execute(OutboundMessage.__table__.delete().where(
        OutboundMessage.created_at < cutoff, OutboundMessage.status != "queued")).rowcount
    db.session.commit()
    return n


# ---------------------------------------------------------------- in-app helpers (unchanged API)
def unread_count(user):
    return db.session.scalar(
        select(func.count(Notification.id)).where(Notification.user_id == user.id, Notification.read_at.is_(None))
    ) or 0


def recent(user, limit=8):
    return list(db.session.scalars(
        select(Notification).where(Notification.user_id == user.id)
        .order_by(Notification.created_at.desc()).limit(limit)
    ))


def mark_all_read(user):
    db.session.execute(
        update(Notification).where(Notification.user_id == user.id, Notification.read_at.is_(None))
        .values(read_at=utcnow())
    )

