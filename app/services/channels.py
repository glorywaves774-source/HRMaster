"""Delivery channels (Stage 17): pluggable e-mail and SMS backends.

E-mail (``EMAIL_BACKEND``):
* ``resend``  — Resend HTTP API (``RESEND_API_KEY``). Recommended on Render: free Render services cannot
  open SMTP ports 25/465/587, and HTTPS always works.
* ``smtp``    — any SMTP relay (Brevo, Mailgun, Amazon SES, Google Workspace…) via ``SMTP_HOST`` etc.
  Needs a paid Render instance for ports 465/587.
* ``console`` — writes the message to the log (development).
* ``memory``  — keeps messages in ``MEMORY_OUTBOX`` (tests).
* ``none``    — e-mail off; messages are marked "skipped".

SMS (``SMS_BACKEND``), Ghanaian gateways:
* ``hubtel``  — Hubtel Programmable SMS, ``POST https://smsc.hubtel.com/v1/messages/send`` with HTTP Basic
  auth (``HUBTEL_CLIENT_ID`` / ``HUBTEL_CLIENT_SECRET``).
* ``arkesel`` — Arkesel SMS API v2, ``POST https://sms.arkesel.com/api/v2/sms/send`` with an ``api-key``
  header (``ARKESEL_API_KEY``).
* ``console``, ``memory``, ``none`` as above.

Every backend raises ``DeliveryError`` (``permanent=True`` for errors a retry cannot fix, such as a rejected
address or bad credentials) and returns the provider's message id on success. HTTP calls use the standard
library with a timeout, so no extra dependency is needed.
"""
import base64
import json
import logging
import smtplib
import ssl
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from flask import current_app

log = logging.getLogger("hrmaster.channels")
MEMORY_OUTBOX = []  # tests read this


class DeliveryError(Exception):
    def __init__(self, message, permanent=False):
        super().__init__(message)
        self.permanent = permanent


def _http_json(url, payload, headers, timeout):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "User-Agent": "HRMaster+/1.0", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https URLs
            body = resp.read().decode() or "{}"
            return json.loads(body) if body.strip().startswith(("{", "[")) else {"raw": body}
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        # 4xx (except 408/429) will fail again: bad key, rejected number, unverified sender…
        permanent = 400 <= e.code < 500 and e.code not in (408, 429)
        raise DeliveryError(f"HTTP {e.code}: {detail}", permanent=permanent) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise DeliveryError(f"Network error: {e}") from None


# ---------------------------------------------------------------- e-mail
def email_backend_name():
    return current_app.config.get("EMAIL_BACKEND", "console")


def from_header(sender_name=None):
    addr = current_app.config.get("EMAIL_FROM") or "no-reply@hrmaster.app"
    return formataddr((sender_name or current_app.config.get("EMAIL_FROM_NAME") or "HRMaster+", addr))


def send_email(*, to, subject, text, html=None, reply_to=None, sender_name=None, attachments=None,
               idempotency_key=None):
    backend = email_backend_name()
    timeout = current_app.config.get("CHANNEL_TIMEOUT_SECONDS", 15)
    attachments = attachments or []
    if backend == "none":
        raise DeliveryError("E-mail delivery is not configured (EMAIL_BACKEND=none).", permanent=True)
    if backend == "memory":
        MEMORY_OUTBOX.append({"channel": "email", "to": to, "subject": subject, "text": text, "html": html,
                              "reply_to": reply_to, "from": from_header(sender_name), "attachments": attachments})
        return f"memory-{len(MEMORY_OUTBOX)}"
    if backend == "console":
        log.info("E-MAIL to %s | %s\n%s", to, subject, text)
        return "console"
    if backend == "resend":
        key = current_app.config.get("RESEND_API_KEY")
        if not key:
            raise DeliveryError("RESEND_API_KEY is not set.", permanent=True)
        payload = {"from": from_header(sender_name), "to": [to], "subject": subject, "text": text}
        if html:
            payload["html"] = html
        if reply_to:
            payload["reply_to"] = reply_to
        if attachments:
            payload["attachments"] = [{"filename": a["filename"], "content": a["content_b64"]} for a in attachments]
        headers = {"Authorization": f"Bearer {key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        resp = _http_json("https://api.resend.com/emails", payload, headers, timeout)
        return str(resp.get("id") or "")
    if backend == "smtp":
        cfg = current_app.config
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = from_header(sender_name), to, subject
        msg["Message-ID"] = make_msgid(domain=(cfg.get("EMAIL_FROM") or "hrmaster.app").split("@")[-1])
        if reply_to:
            msg["Reply-To"] = reply_to
        msg.set_content(text)
        if html:
            msg.add_alternative(html, subtype="html")
        for a in attachments:
            maintype, _, subtype = (a.get("mimetype") or "application/octet-stream").partition("/")
            msg.add_attachment(base64.b64decode(a["content_b64"]), maintype=maintype, subtype=subtype,
                               filename=a["filename"])
        host, port = cfg.get("SMTP_HOST"), int(cfg.get("SMTP_PORT") or 587)
        if not host:
            raise DeliveryError("SMTP_HOST is not set.", permanent=True)
        try:
            if port == 465:
                server = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ssl.create_default_context())
            else:
                server = smtplib.SMTP(host, port, timeout=timeout)
                server.starttls(context=ssl.create_default_context())
            with server:
                if cfg.get("SMTP_USERNAME"):
                    server.login(cfg["SMTP_USERNAME"], cfg.get("SMTP_PASSWORD") or "")
                server.send_message(msg)
        except smtplib.SMTPRecipientsRefused as e:
            raise DeliveryError(f"Recipient refused: {e}", permanent=True) from None
        except smtplib.SMTPAuthenticationError as e:
            raise DeliveryError(f"SMTP authentication failed: {e.smtp_code}", permanent=True) from None
        except (smtplib.SMTPException, OSError) as e:
            raise DeliveryError(f"SMTP error: {e}") from None
        return msg["Message-ID"]
    raise DeliveryError(f"Unknown EMAIL_BACKEND '{backend}'.", permanent=True)


# ---------------------------------------------------------------- SMS
def sms_backend_name():
    return current_app.config.get("SMS_BACKEND", "none")


def normalize_msisdn(raw, default_country="233"):
    """Ghana-first MSISDN normalisation: '024 411 1222' / '+233 24 411 1222' -> '233244111222'.

    Returns None for anything that does not look like a mobile number."""
    if not raw:
        return None
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if str(raw).strip().startswith("00"):
        digits = digits[2:]
    if digits.startswith("0") and len(digits) == 10:
        digits = default_country + digits[1:]
    if digits.startswith("233") and len(digits) != 12:
        return None
    if not 10 <= len(digits) <= 15:
        return None
    return digits


def send_sms(*, to, text, sender_id=None):
    backend = sms_backend_name()
    timeout = current_app.config.get("CHANNEL_TIMEOUT_SECONDS", 15)
    sender = (sender_id or current_app.config.get("SMS_SENDER_ID") or "HRMaster")[:11]
    number = normalize_msisdn(to)
    if number is None:
        raise DeliveryError("Not a valid mobile number.", permanent=True)
    if backend == "none":
        raise DeliveryError("SMS delivery is not configured (SMS_BACKEND=none).", permanent=True)
    if backend == "memory":
        MEMORY_OUTBOX.append({"channel": "sms", "to": number, "text": text, "sender": sender})
        return f"memory-{len(MEMORY_OUTBOX)}"
    if backend == "console":
        log.info("SMS to %s from %s: %s", number, sender, text)
        return "console"
    if backend == "hubtel":
        cid, secret = current_app.config.get("HUBTEL_CLIENT_ID"), current_app.config.get("HUBTEL_CLIENT_SECRET")
        if not cid or not secret:
            raise DeliveryError("HUBTEL_CLIENT_ID / HUBTEL_CLIENT_SECRET are not set.", permanent=True)
        auth = base64.b64encode(f"{cid}:{secret}".encode()).decode()
        resp = _http_json("https://smsc.hubtel.com/v1/messages/send",
                          {"From": sender, "To": number, "Content": text}, {"Authorization": f"Basic {auth}"},
                          timeout)
        return str(resp.get("messageId") or resp.get("MessageId") or (resp.get("data") or {}).get("messageId") or "")
    if backend == "arkesel":
        key = current_app.config.get("ARKESEL_API_KEY")
        if not key:
            raise DeliveryError("ARKESEL_API_KEY is not set.", permanent=True)
        resp = _http_json("https://sms.arkesel.com/api/v2/sms/send",
                          {"sender": sender, "message": text, "recipients": [number]}, {"api-key": key}, timeout)
        if str(resp.get("status", "success")).lower() not in ("success", "ok"):
            raise DeliveryError(f"Arkesel: {resp.get('message') or resp}", permanent=False)
        data = resp.get("data") or []
        return str(data[0].get("id") if data and isinstance(data, list) and isinstance(data[0], dict) else "")
    raise DeliveryError(f"Unknown SMS_BACKEND '{backend}'.", permanent=True)


# ---------------------------------------------------------------- web push (Stage 19)
def push_configured():
    return bool(current_app.config.get("VAPID_PUBLIC_KEY") and current_app.config.get("VAPID_PRIVATE_KEY"))


def send_push(*, endpoint, p256dh, auth, payload):
    """Send one Web Push message (RFC 8030/8291, VAPID RFC 8292) via pywebpush.

    Raises ``DeliveryError``; ``permanent`` when the subscription is gone (404/410) so it can be removed."""
    if current_app.config.get("PUSH_BACKEND") == "memory":
        MEMORY_OUTBOX.append({"channel": "push", "endpoint": endpoint, "payload": payload})
        return f"memory-{len(MEMORY_OUTBOX)}"
    if not push_configured():
        raise DeliveryError("Push is not configured (VAPID keys missing).", permanent=True)
    from pywebpush import WebPushException, webpush
    try:
        resp = webpush(subscription_info={"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}},
                       data=payload, vapid_private_key=current_app.config["VAPID_PRIVATE_KEY"],
                       vapid_claims={"sub": current_app.config.get("VAPID_SUBJECT") or "mailto:support@hrmaster.app"},
                       ttl=86400, timeout=current_app.config.get("CHANNEL_TIMEOUT_SECONDS", 15))
    except WebPushException as e:
        code = getattr(e.response, "status_code", None)
        raise DeliveryError(f"Push refused ({code}): {str(e)[:200]}", permanent=code in (400, 403, 404, 410, 413)) \
            from None
    except Exception as e:  # noqa: BLE001 - network errors from requests
        raise DeliveryError(f"Push network error: {e}") from None
    return resp.headers.get("Location", "") if hasattr(resp, "headers") else ""
