"""Machine-to-machine endpoints for time clocks (Stage 6).

No browser session: these authenticate the *device*, then run inside that device's
tenant context. CSRF does not apply (no cookies); access is controlled by the device
token (REST) or registered serial number + optional IP allow-list (ZKTeco ADMS).
"""
import hashlib

from flask import Blueprint, Response, current_app, jsonify, request
from sqlalchemy import select

from app.extensions import csrf, db
from app.integrations.biometric import AdapterError, JSONAPIAdapter, ZKTecoADMSAdapter
from app.models import BiometricDevice, Organization, utcnow
from app.services import audit
from app.services.attendance import ingest_punches, org_tz
from app.tenancy import set_tenant

bp = Blueprint("devices_api", __name__)
csrf.exempt(bp)

MAX_BODY = 2 * 1024 * 1024


def _activate(device):
    org = db.session.get(Organization, device.organization_id)
    if org is None or org.is_suspended or device.status != "active":
        return None
    if not device.ip_allowed(request.remote_addr):
        return None
    set_tenant(org.id)
    device.last_seen_at, device.last_seen_ip = utcnow(), (request.remote_addr or "")[:45]
    return org


def _device_by_serial(sn):
    if not sn or len(sn) > 64:
        return None
    return db.session.execute(select(BiometricDevice).where(BiometricDevice.serial_number == sn,
                                                            BiometricDevice.vendor == "zkteco_adms")
                              .execution_options(skip_tenant_filter=True)).scalar_one_or_none()


# ---------------------------------------------------------------- ZKTeco ADMS (iclock)
@bp.route("/iclock/cdata", methods=["GET", "POST"])
def iclock_cdata():
    sn = request.args.get("SN", "")
    device = _device_by_serial(sn)
    org = _activate(device) if device else None
    if org is None:
        db.session.rollback()
        return Response("UNKNOWN DEVICE", status=403, mimetype="text/plain")
    if request.method == "GET":
        db.session.commit()
        return Response(ZKTecoADMSAdapter.handshake(sn), mimetype="text/plain")
    table = request.args.get("table", "")
    if table != "ATTLOG":
        db.session.commit()
        return Response("OK", mimetype="text/plain")  # OPERLOG, photos etc. are acknowledged and ignored
    if (request.content_length or 0) > MAX_BODY:
        return Response("TOO LARGE", status=413, mimetype="text/plain")
    body = request.get_data(as_text=True)
    punches, errors = ZKTecoADMSAdapter.parse_attlog(body, org_tz(org))
    stats = ingest_punches(org, punches, device=device, source="device", batch=f"adms:{utcnow():%Y%m%d%H%M}")
    if errors:
        current_app.logger.warning("ADMS %s: %d unparsable lines", sn, len(errors))
    db.session.commit()
    return Response(f"OK: {stats['received']}", mimetype="text/plain")


@bp.get("/iclock/getrequest")
def iclock_getrequest():
    device = _device_by_serial(request.args.get("SN", ""))
    if device is None or _activate(device) is None:
        db.session.rollback()
        return Response("UNKNOWN DEVICE", status=403, mimetype="text/plain")
    db.session.commit()
    return Response("OK", mimetype="text/plain")  # no server-side commands are queued


# ---------------------------------------------------------------- Generic REST API
def api_punches():
    """Stage 6 device-token endpoint. Since Stage 20 the URL belongs to the public API blueprint, which hands
    requests whose bearer token is not an ``hrm_`` API key to this function (time clocks keep working)."""
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token or len(token) > 200:
        return jsonify(error="Missing bearer token."), 401
    device = db.session.execute(select(BiometricDevice).where(
        BiometricDevice.token_hash == hashlib.sha256(token.encode()).hexdigest())
        .execution_options(skip_tenant_filter=True)).scalar_one_or_none()
    org = _activate(device) if device else None
    if org is None:
        db.session.rollback()
        return jsonify(error="Invalid, disabled or IP-restricted device token."), 401
    if (request.content_length or 0) > MAX_BODY:
        return jsonify(error="Payload too large."), 413
    try:
        punches, errors = JSONAPIAdapter.parse(request.get_json(silent=True), org_tz(org))
    except AdapterError as e:
        db.session.rollback()
        return jsonify(error=str(e)), 400
    stats = ingest_punches(org, punches, device=device, source="api", batch=f"api:{utcnow():%Y%m%d%H%M%S}")
    audit.record("device.punches_received", target=device, target_label=device.name, organization_id=org.id,
                 details={**stats, "errors": len(errors)})
    db.session.commit()
    return jsonify(**stats, errors=errors[:50]), 200
