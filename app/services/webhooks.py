"""Outgoing webhooks (Stage 20).

Events are raised from the audit trail: when a service records an audited action that maps to a webhook event
(``EVENT_FOR_ACTION``), ``on_audit`` builds a small JSON payload and queues one ``WebhookDelivery`` per active
endpoint subscribed to it. Nothing leaves the server inside the user's request; ``flask webhooks deliver``
(every 5 minutes, with the mailer cron) sends them.

Each request is signed: ``HRMaster-Signature: t=<unix time>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">`` with the
endpoint's secret. Receivers should check the signature, reject timestamps older than 5 minutes, and use the
``id`` (also ``HRMaster-Delivery``/``HRMaster-Event-Id`` headers) to ignore duplicates — retries resend the same
event id.

Safety: endpoints must be ``https://`` public hosts (``http://`` only when ``WEBHOOK_ALLOW_HTTP`` is set, for
development). Before every request the host is resolved and refused if any address is private, loopback,
link-local or reserved; redirects are not followed; the response body is read up to 2 KB; 10-second timeout.

Payloads carry identifiers, names, statuses and dates — never Ghana Card, SSNIT, TIN, bank or salary details.
"""
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import time
import urllib.error
import urllib.request
import uuid
from datetime import timedelta
from urllib.parse import urlsplit

from flask import current_app, g
from sqlalchemy import select

from app.extensions import db
from app.models import LeaveRequest, Organization, PayrollRun, User, WebhookDelivery, WebhookEndpoint, utcnow
from app.services import audit

log = logging.getLogger(__name__)

API_VERSION = "2026-11-29"
RETRY_MINUTES = (1, 5, 30, 120, 360, 720, 1440)   # 8 attempts over about 1.8 days
DISABLE_AFTER_FAILURES = 40
MAX_ENDPOINTS = 10
TIMEOUT = 10
MAX_RESPONSE = 2048

EVENTS = {
    "employee.created": "An employee was registered",
    "employee.updated": "An employee's personal or employment details changed",
    "employee.status_changed": "Confirmed, suspended, reinstated or left (resigned, terminated, retired, deceased)",
    "employee.transferred": "Moved to another department or position",
    "employee.promoted": "Promoted to a new position",
    "leave.requested": "A leave request was submitted",
    "leave.approved": "Leave was approved (or recorded by HR)",
    "leave.rejected": "A leave request was declined",
    "leave.cancelled": "Leave was cancelled",
    "payroll.approved": "A payroll run was approved",
    "payroll.reversed": "An approved payroll run was reversed",
}
STATUS_ACTIONS = ("confirmation", "suspension", "reinstatement", "resignation", "termination", "retirement",
                  "deceased")
EVENT_FOR_ACTION = {
    "employee.created": "employee.created", "employee.updated": "employee.updated",
    "employee.transferred": "employee.transferred", "employee.promoted": "employee.promoted",
    **{f"employee.{a}": "employee.status_changed" for a in STATUS_ACTIONS},
    "leave.requested": "leave.requested", "leave.approved": "leave.approved", "leave.recorded": "leave.approved",
    "leave.rejected": "leave.rejected", "leave.cancelled": "leave.cancelled",
    "payroll.run_approved": "payroll.approved", "payroll.run_reversed": "payroll.reversed",
}


class WebhookError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


# ---------------------------------------------------------------- URL safety
def _ip_is_public(ip):
    addr = ipaddress.ip_address(ip)
    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


def validate_url(url):
    url = (url or "").strip()
    if len(url) > 500:
        raise WebhookError("The URL is too long (500 characters at most).", "url")
    parts = urlsplit(url)
    allow_http = current_app.config.get("WEBHOOK_ALLOW_HTTP")
    if parts.scheme != "https" and not (allow_http and parts.scheme == "http"):
        raise WebhookError("Use an https:// address.", "url")
    if not parts.hostname:
        raise WebhookError("Enter a full address, e.g. https://example.com/hooks/hrmaster.", "url")
    if parts.username or parts.password:
        raise WebhookError("Don't put a user name or password in the URL; check the signature instead.", "url")
    host = parts.hostname.lower()
    if not current_app.config.get("WEBHOOK_ALLOW_PRIVATE"):
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa")):
            raise WebhookError("The address must be reachable on the public internet.", "url")
        try:
            public = _ip_is_public(host.strip("[]"))
        except ValueError:
            public = True  # a host name: checked again when resolving at delivery time
        if not public:
            raise WebhookError("The address must be reachable on the public internet.", "url")
    return url


def _resolve_public(host, port):
    if current_app.config.get("WEBHOOK_ALLOW_PRIVATE"):
        return
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise DeliveryFailure("Could not resolve the host name.") from None
    for info in infos:
        if not _ip_is_public(info[4][0]):
            raise DeliveryFailure("The host resolves to a private or reserved address; refused.")


# ---------------------------------------------------------------- endpoints
def new_secret():
    return "whsec_" + secrets.token_urlsafe(32)


def _clean_events(events):
    chosen = sorted({e for e in (events or []) if e in EVENTS})
    if not chosen:
        raise WebhookError("Choose at least one event.", "events")
    return chosen


def create_endpoint(actor, *, url, events, description=None):
    if db.session.scalar(select(db.func.count(WebhookEndpoint.id))) >= MAX_ENDPOINTS:
        raise WebhookError(f"You can have up to {MAX_ENDPOINTS} endpoints.")
    ep = WebhookEndpoint(organization_id=actor.organization_id, url=validate_url(url), events=_clean_events(events),
                         description=(description or "").strip()[:200] or None, secret=new_secret(),
                         created_by_id=actor.id, active=True)
    db.session.add(ep)
    db.session.flush()
    audit.record("webhook.created", target=ep, target_label=ep.url, details={"events": ep.events})
    db.session.commit()
    return ep


def update_endpoint(actor, ep, *, url, events, description=None, active=True):
    ep.url, ep.events = validate_url(url), _clean_events(events)
    ep.description = (description or "").strip()[:200] or None
    if active and not ep.active:
        ep.consecutive_failures, ep.disabled_reason = 0, None
    ep.active = bool(active)
    audit.record("webhook.updated", target=ep, target_label=ep.url, details={"events": ep.events, "active": ep.active})
    db.session.commit()


def rotate_secret(actor, ep):
    ep.secret = new_secret()
    audit.record("webhook.secret_rotated", target=ep, target_label=ep.url)
    db.session.commit()


def delete_endpoint(actor, ep):
    audit.record("webhook.deleted", target=ep, target_label=ep.url)
    db.session.delete(ep)
    db.session.commit()


# ---------------------------------------------------------------- events
def _envelope(org, event, data, event_id=None):
    return {"id": event_id or f"evt_{uuid.uuid4().hex}", "type": event, "api_version": API_VERSION,
            "created_at": serializers.iso(utcnow()), "organization": {"id": org.id, "name": org.name},
            "data": data}


def build_data(action, target, details):
    from app.api import serializers as s
    details = details or {}
    if action.startswith("employee."):
        if target is None or type(target).__name__ != "Employee":
            return None
        data = {"employee": s.employee_summary(target)}
        if action == "employee.updated":
            data["changed_fields"] = sorted(set((details.get("changes") or {}).keys())
                                            | set(details.get("sensitive_fields_changed") or []))
        elif EVENT_FOR_ACTION.get(action) == "employee.status_changed":
            data["change"] = {"action": action.split(".", 1)[1], "from": details.get("from"),
                              "to": details.get("to"), "effective_date": details.get("effective_date")}
        return data
    if action.startswith("leave."):
        req = db.session.get(LeaveRequest, details.get("request_id")) if details.get("request_id") else None
        if req is None:
            return None
        data = {"leave_request": s.leave_request(req)}
        if action == "leave.recorded":
            data["recorded_by_hr"] = True
        return data
    if action.startswith("payroll."):
        if not isinstance(target, PayrollRun):
            return None
        return {"payroll_run": s.payroll_run(target)}
    return None


def on_audit(action, organization_id, target, details):
    """Called by ``audit.record``. Must never break the action being audited."""
    event = EVENT_FOR_ACTION.get(action)
    if event is None or organization_id is None:
        return
    try:
        endpoints = [ep for ep in db.session.scalars(select(WebhookEndpoint).where(
            WebhookEndpoint.organization_id == organization_id, WebhookEndpoint.active.is_(True))
            .execution_options(skip_tenant_filter=True)) if event in (ep.events or [])]
        if not endpoints:
            return
        org = db.session.get(Organization, organization_id)
        from app.services.integrations import plan_allows
        if not plan_allows(org):
            return
        data = build_data(action, target, details)
        if data is None:
            return
        payload = _envelope(org, event, data)
        now = utcnow()
        for ep in endpoints:
            db.session.add(WebhookDelivery(organization_id=organization_id, endpoint_id=ep.id,
                                           event_id=payload["id"], event=event, payload=payload,
                                           status="queued", next_attempt_at=now))
    except Exception:  # noqa: BLE001 — webhooks are best-effort; the business action must still succeed
        log.exception("Could not queue webhook for %s", action)


def queue_ping(actor, ep):
    org = db.session.get(Organization, ep.organization_id)
    payload = _envelope(org, "ping", {"message": "Webhook test from HRMaster+", "endpoint_id": ep.id,
                                      "sent_by": actor.full_name})
    d = WebhookDelivery(organization_id=ep.organization_id, endpoint_id=ep.id, event_id=payload["id"], event="ping",
                        payload=payload, status="queued", next_attempt_at=utcnow())
    db.session.add(d)
    db.session.flush()
    return d


def redeliver(actor, d):
    copy = WebhookDelivery(organization_id=d.organization_id, endpoint_id=d.endpoint_id, event_id=d.event_id,
                           event=d.event, payload=d.payload, status="queued", next_attempt_at=utcnow(),
                           redelivery_of_id=d.id)
    db.session.add(copy)
    audit.record("webhook.redelivered", target=d.endpoint, target_label=d.endpoint.url,
                 details={"event": d.event, "event_id": d.event_id})
    db.session.flush()
    return copy


# ---------------------------------------------------------------- delivery
class DeliveryFailure(Exception):
    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status, self.body = status, body


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise DeliveryFailure(f"Redirect ({code}) not followed — use the final URL.", status=code)


def sign(secret, timestamp, body: bytes):
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


def verify_signature(secret, header, body: bytes, tolerance=300, now=None):
    """Reference implementation of what a receiver should do (used in tests and the docs)."""
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        ts = int(parts["t"])
    except (KeyError, ValueError):
        return False
    if abs((now or time.time()) - ts) > tolerance:
        return False
    expected = sign(secret, ts, body).split("v1=", 1)[1]
    return hmac.compare_digest(expected, parts.get("v1", ""))


def _memory():
    return current_app.extensions.setdefault("webhook_memory", {"sent": [], "responses": []})


def _post(ep, d, body: bytes, headers):
    backend = current_app.config.get("WEBHOOK_BACKEND", "http")
    if backend == "memory":
        mem = _memory()
        mem["sent"].append({"url": ep.url, "headers": headers, "body": body})
        status, text = mem["responses"].pop(0) if mem["responses"] else (200, "ok")
        if isinstance(status, Exception):
            raise status
        return status, text
    parts = urlsplit(ep.url)
    validate_url(ep.url)
    _resolve_public(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    req = urllib.request.Request(ep.url, data=body, method="POST", headers=headers)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:  # noqa: S310 — scheme and host validated above
            return resp.status, resp.read(MAX_RESPONSE).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(MAX_RESPONSE).decode("utf-8", "replace") if e.fp else ""
    except DeliveryFailure:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise DeliveryFailure(f"Could not connect: {str(reason)[:200]}") from None


def deliver(d, now=None):
    """Attempt one delivery. Returns the new status."""
    from app.tenancy import set_tenant
    now = now or utcnow()
    ep = d.endpoint
    if ep is None or not ep.active:
        return d.status
    body = json.dumps(d.payload, separators=(",", ":"), ensure_ascii=False).encode()
    ts = int(time.time())
    headers = {"Content-Type": "application/json", "User-Agent": "HRMaster-Webhooks/1.0",
               "HRMaster-Event": d.event, "HRMaster-Event-Id": d.event_id, "HRMaster-Delivery": str(d.id),
               "HRMaster-Signature": sign(ep.secret, ts, body)}
    d.attempts += 1
    started = time.monotonic()
    status, text, error = None, "", None
    try:
        status, text = _post(ep, d, body, headers)
    except DeliveryFailure as e:
        status, error = e.status, str(e)
    except Exception as e:  # noqa: BLE001
        error = f"{type(e).__name__}: {str(e)[:200]}"
    d.duration_ms = int((time.monotonic() - started) * 1000)
    d.last_status_code, d.last_response = status, (text or "")[:500] or None
    ep.last_delivery_at = now
    if status is not None and 200 <= status < 300 and error is None:
        d.status, d.delivered_at, d.last_error, d.next_attempt_at = "delivered", now, None, None
        ep.last_success_at, ep.consecutive_failures = now, 0
        return d.status
    d.last_error = (error or f"HTTP {status}")[:300]
    ep.consecutive_failures += 1
    if d.attempts > len(RETRY_MINUTES):
        d.status, d.next_attempt_at = "failed", None
    else:
        d.next_attempt_at = now + timedelta(minutes=RETRY_MINUTES[d.attempts - 1])
    if ep.consecutive_failures >= DISABLE_AFTER_FAILURES and ep.active:
        ep.active = False
        ep.disabled_reason = f"Turned off after {ep.consecutive_failures} failed attempts in a row ({d.last_error})."[:200]
        saved = (g.get("_tenant_mode"), g.get("_tenant_id"))
        set_tenant(ep.organization_id)
        try:
            audit.record("webhook.disabled", target=ep, target_label=ep.url, organization_id=ep.organization_id,
                         details={"reason": ep.disabled_reason})
            _notify_admins(ep)
        finally:
            g._tenant_mode, g._tenant_id = saved[0] or "none", saved[1]
    return d.status


def _notify_admins(ep):
    from app.services.notifications import notify
    users = db.session.scalars(select(User).where(User.organization_id == ep.organization_id,
                                                  User.active.is_(True))).all()
    for u in users:
        if u.has_permission("integrations.manage"):
            notify(u, "A webhook endpoint was turned off",
                   f"{ep.url} kept failing. Fix it, then turn it back on in Integrations.",
                   link=f"/app/integrations/webhooks/{ep.id}", icon="webhook", category="general")


def deliver_due(limit=200, now=None):
    now = now or utcnow()
    stmt = (select(WebhookDelivery).join(WebhookEndpoint)
            .where(WebhookDelivery.status == "queued", WebhookDelivery.next_attempt_at <= now,
                   WebhookEndpoint.active.is_(True))
            .order_by(WebhookDelivery.next_attempt_at, WebhookDelivery.id).limit(limit)
            .execution_options(skip_tenant_filter=True))
    if db.engine.dialect.name == "postgresql":
        stmt = stmt.with_for_update(of=WebhookDelivery, skip_locked=True)
    counts = {"delivered": 0, "failed": 0, "retry": 0}
    for d in db.session.scalars(stmt).all():
        st = deliver(d, now)
        counts["delivered" if st == "delivered" else "failed" if st == "failed" else "retry"] += 1
    db.session.commit()
    return counts


def deliver_now(d):
    """Used by "Send test event" and "Redeliver": try at once so the person sees the result."""
    st = deliver(d)
    db.session.commit()
    return st


def purge_old(days=30):
    cutoff = utcnow() - timedelta(days=days)
    n = db.session.execute(WebhookDelivery.__table__.delete().where(
        WebhookDelivery.created_at < cutoff, WebhookDelivery.status != "queued")).rowcount
    db.session.commit()
    return n


from app.api import serializers  # noqa: E402  (after definitions: serializers imports services.employees)
