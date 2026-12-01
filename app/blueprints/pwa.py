"""Installable app (Stage 19): web app manifest, service worker, offline page and web push.

The service worker is deliberately conservative for an HR system used on shared phones:
* it caches only **static assets** and the public offline page — never pages with personal data;
* page navigations always go to the network; offline, the offline page is shown instead, from which an
  employee can still clock in or out (the punch is kept on the phone and synced later);
* push messages carry no confidential details (same privacy rules as e-mail).
"""
import base64
import hashlib
import hmac

import click
from flask import Blueprint, Response, abort, current_app, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import select

from app.extensions import db
from app.models import PushSubscription
from app.security.decorators import org_required
from app.services import audit, channels

bp = Blueprint("pwa", __name__, cli_group="pwa")
SW_VERSION = "hrm-v19-1"


def user_ref(user):
    """Opaque per-user tag stored with offline punches so a shared phone never syncs them to someone else."""
    key = current_app.config["SECRET_KEY"].encode()
    return hmac.new(key, f"offline-punch:{user.id}".encode(), hashlib.sha256).hexdigest()[:24]


@bp.app_context_processor
def _ctx():
    def pwa_user_ref():
        if current_user.is_authenticated and current_user.organization_id:
            return user_ref(current_user)
        return ""
    return {"pwa_user_ref": pwa_user_ref, "vapid_public_key": current_app.config.get("VAPID_PUBLIC_KEY") or "",
            "push_enabled": channels.push_configured()}


@bp.get("/manifest.webmanifest")
def manifest():
    data = {
        "name": "HRMaster+", "short_name": "HRMaster+", "id": "/app/",
        "description": "HR, leave, attendance and payroll for Ghanaian organizations.",
        "start_url": "/app/?source=pwa", "scope": "/", "display": "standalone",
        "background_color": "#f4f6fa", "theme_color": "#0b1f3a", "lang": "en-GH", "orientation": "any",
        "categories": ["business", "productivity"],
        "icons": [
            {"src": url_for("static", filename="img/pwa/icon-192.png"), "sizes": "192x192", "type": "image/png"},
            {"src": url_for("static", filename="img/pwa/icon-512.png"), "sizes": "512x512", "type": "image/png"},
            {"src": url_for("static", filename="img/pwa/icon-maskable-512.png"), "sizes": "512x512",
             "type": "image/png", "purpose": "maskable"}],
        "shortcuts": [
            {"name": "Clock in or out", "url": "/app/attendance/me", "icons": [
                {"src": url_for("static", filename="img/pwa/icon-192.png"), "sizes": "192x192"}]},
            {"name": "Request leave", "url": "/app/leave/me"},
            {"name": "My payslips", "url": "/app/payroll/me"}],
    }
    import json
    return Response(json.dumps(data), mimetype="application/manifest+json",
                    headers={"Cache-Control": "public, max-age=3600"})


@bp.get("/sw.js")
def service_worker():
    assets = [url_for("static", filename=f) for f in (
        "css/tokens.css", "css/app.css", "js/theme-init.js", "js/app.js", "icons/sprite.svg", "img/favicon.svg",
        "img/pwa/icon-192.png", "img/pwa/badge-96.png")] + [url_for("pwa.offline")]
    body = render_template("pwa/sw.js", version=SW_VERSION, assets=assets, offline_url=url_for("pwa.offline"))
    return Response(body, mimetype="application/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@bp.get("/favicon.ico")
def favicon():
    """Browsers ask for /favicon.ico on non-HTML responses (JSON, PDFs); serve the app icon."""
    from flask import send_from_directory
    return send_from_directory(current_app.static_folder, "img/pwa/icon-192.png", mimetype="image/png",
                               max_age=86400)


@bp.get("/offline")
def offline():
    """Public page shown by the service worker when there is no connection. Contains no personal data."""
    return render_template("pwa/offline.html")


# ---------------------------------------------------------------- push subscriptions
def _label(ua):
    ua = ua or ""
    browser = next((b for b in ("Edg", "Firefox", "SamsungBrowser", "OPR", "Chrome", "Safari") if b in ua), "Browser")
    browser = {"Edg": "Edge", "SamsungBrowser": "Samsung Internet", "OPR": "Opera"}.get(browser, browser)
    os_ = next((o for o in ("Android", "iPhone", "iPad", "Windows", "Mac OS", "Linux") if o in ua), "")
    os_ = {"Mac OS": "Mac"}.get(os_, os_)
    return f"{browser} on {os_}" if os_ else browser


@bp.post("/app/push/subscribe")
@login_required
@org_required
def subscribe():
    if not channels.push_configured():
        abort(404)
    data = request.get_json(silent=True) or {}
    endpoint = str(data.get("endpoint") or "")
    keys = data.get("keys") or {}
    if not endpoint.startswith("https://") or len(endpoint) > 1000 or not keys.get("p256dh") or not keys.get("auth"):
        return {"error": "Invalid subscription."}, 400
    h = hashlib.sha256(endpoint.encode()).hexdigest()
    sub = db.session.scalar(select(PushSubscription).where(PushSubscription.endpoint_hash == h)
                            .execution_options(skip_tenant_filter=True))
    if sub is not None and sub.user_id != current_user.id:
        db.session.delete(sub)  # the device changed hands: the new user takes it over
        db.session.flush()
        sub = None
    if sub is None:
        sub = PushSubscription(organization_id=current_user.organization_id, user_id=current_user.id, endpoint_hash=h,
                               endpoint=endpoint, p256dh=str(keys["p256dh"])[:200], auth=str(keys["auth"])[:100],
                               device_label=_label(request.headers.get("User-Agent")))
        db.session.add(sub)
        audit.record("push.subscribed", target=current_user._get_current_object(),
                     details={"device": sub.device_label})
    else:
        sub.p256dh, sub.auth = str(keys["p256dh"])[:200], str(keys["auth"])[:100]
    db.session.commit()
    return {"status": "ok", "device": sub.device_label}


@bp.post("/app/push/unsubscribe")
@login_required
@org_required
def unsubscribe():
    data = request.get_json(silent=True) or {}
    sub_id = data.get("id")
    endpoint = str(data.get("endpoint") or "")
    stmt = select(PushSubscription).where(PushSubscription.user_id == current_user.id)
    if sub_id:
        stmt = stmt.where(PushSubscription.id == int(sub_id))
    elif endpoint:
        stmt = stmt.where(PushSubscription.endpoint_hash == hashlib.sha256(endpoint.encode()).hexdigest())
    else:
        return {"error": "Nothing to remove."}, 400
    n = 0
    for sub in db.session.scalars(stmt):
        db.session.delete(sub)
        n += 1
    if n:
        audit.record("push.unsubscribed", target=current_user._get_current_object())
    db.session.commit()
    return {"status": "ok", "removed": n}


@bp.post("/app/push/<int:sid>/remove")
@login_required
@org_required
def remove_device(sid):
    from flask import flash, redirect

    from app.forms import EmptyForm
    if not EmptyForm().validate_on_submit():
        abort(400)
    sub = db.session.scalar(select(PushSubscription).where(PushSubscription.id == sid,
                                                           PushSubscription.user_id == current_user.id))
    if sub is None:
        abort(404)
    db.session.delete(sub)
    audit.record("push.unsubscribed", target=current_user._get_current_object(), details={"device": sub.device_label})
    db.session.commit()
    flash(f"{sub.device_label or 'Device'} will no longer get push notifications.", "success")
    return redirect(url_for("messaging.preferences") + "#push")


@bp.post("/app/push/test")
@login_required
@org_required
def test_push():
    from app.services.notifications import deliver_now, queue_push
    msgs = queue_push(current_user, "Push notifications are on",
                      "You'll see HRMaster+ alerts on this device.", "/account/notifications", "account")
    db.session.commit()
    for m in msgs:
        deliver_now(m)
    sent = sum(1 for m in msgs if m.status == "sent")
    return {"status": "ok", "sent": sent, "devices": len(msgs)}


# ---------------------------------------------------------------- CLI
@bp.cli.command("vapid-keys")
def vapid_keys():
    """Generate a VAPID key pair for web push. Put them in VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    priv = key.private_numbers().private_value.to_bytes(32, "big")
    pub = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)

    def b64(b):
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    click.echo(f"VAPID_PUBLIC_KEY={b64(pub)}")
    click.echo(f"VAPID_PRIVATE_KEY={b64(priv)}")
    click.echo("VAPID_SUBJECT=mailto:support@yourdomain.com")
