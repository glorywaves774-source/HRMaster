"""API keys for the public REST API (Stage 20).

Tokens look like ``hrm_live_<43 random characters>`` (``hrm_test_`` outside production). Only the SHA-256 hash is
stored — a token has 256 bits of entropy, so a fast hash is appropriate — and the plain token is shown once.

A key belongs to one organization and acts *for* the administrator who created it: writes made through the API
are audited under that person with the key's prefix in the details. Keys stop working when revoked, expired,
when their creator is deactivated or loses ``integrations.manage``, when the workspace is suspended, or when the
plan no longer includes the API (Business and Enterprise).
"""
import hashlib
import ipaddress
import secrets
import time
from datetime import datetime, timedelta, timezone

from flask import current_app
from sqlalchemy import case, select, update

from app.extensions import db
from app.models import ApiKey, Organization, User, utcnow
from app.services import audit

API_PLANS = ("business", "enterprise")
MAX_KEYS = 20

# scope: (label, description)
SCOPES = {
    "employees:read": ("Read employees", "Employees, departments and positions (no Ghana Card, salary or bank details)"),
    "employees:write": ("Create and update employees", "Register employees and change their details"),
    "employees:sensitive": ("Sensitive employee fields", "Also read and write Ghana Card, SSNIT, TIN, salary and bank"),
    "leave:read": ("Read leave", "Leave types, requests and balances"),
    "leave:write": ("Submit leave", "Submit leave requests for employees (they follow the normal approvals)"),
    "attendance:read": ("Read attendance", "Daily attendance records"),
    "attendance:write": ("Send clock punches", "Send clock-in/out punches from time clocks or other systems"),
    "payroll:read": ("Read payroll", "Approved payroll runs, totals, payslip figures and the payroll journal"),
}
READ_ONLY = ("employees:read", "leave:read", "attendance:read")


class ApiKeyError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def plan_allows(org):
    return org is not None and org.plan in API_PLANS


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _token_prefix():
    return "hrm_live_" if current_app.config.get("ENV_NAME") == "production" else "hrm_test_"


def parse_allowlist(text):
    """'41.66.1.10, 154.160.0.0/16' → normalized string; raises ApiKeyError on a bad entry."""
    items = [x.strip() for x in (text or "").replace("\n", ",").split(",") if x.strip()]
    out = []
    for it in items[:20]:
        try:
            out.append(str(ipaddress.ip_network(it, strict=False)))
        except ValueError:
            raise ApiKeyError(f"“{it[:40]}” is not an IP address or range.", "ip_allowlist") from None
    return ", ".join(out) or None


def ip_allowed(key, ip):
    if not key.ip_allowlist:
        return True
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        return False
    return any(addr in ipaddress.ip_network(n.strip(), strict=False) for n in key.ip_allowlist.split(",") if n.strip())


def create_key(actor, org, *, name, scopes, expires_days=None, ip_allowlist=None):
    if not plan_allows(org):
        raise ApiKeyError("The API is included in the Business and Enterprise plans.")
    name = (name or "").strip()
    if not name:
        raise ApiKeyError("Give the key a name, e.g. “Sage payroll sync”.", "name")
    scopes = sorted({s for s in (scopes or []) if s in SCOPES})
    if not scopes:
        raise ApiKeyError("Choose at least one permission.", "scopes")
    if "employees:sensitive" in scopes and not ({"employees:read", "employees:write"} & set(scopes)):
        raise ApiKeyError("“Sensitive employee fields” needs “Read employees” or “Create and update employees”.",
                          "scopes")
    active = db.session.scalar(select(db.func.count(ApiKey.id)).where(ApiKey.revoked_at.is_(None)))
    if active >= MAX_KEYS:
        raise ApiKeyError(f"You can have up to {MAX_KEYS} active keys. Revoke one you no longer use.")
    token = _token_prefix() + secrets.token_urlsafe(32)
    key = ApiKey(organization_id=org.id, name=name[:80], prefix=token[:17], key_hash=hash_token(token),
                 scopes=scopes, ip_allowlist=parse_allowlist(ip_allowlist), created_by_id=actor.id,
                 expires_at=(utcnow() + timedelta(days=int(expires_days))) if expires_days else None)
    db.session.add(key)
    db.session.flush()
    audit.record("api.key_created", target=key, target_label=f"{key.name} ({key.prefix}…)",
                 details={"scopes": scopes, "expires_at": key.expires_at.isoformat() if key.expires_at else None,
                          "ip_allowlist": key.ip_allowlist})
    db.session.commit()
    return key, token


def revoke_key(actor, key):
    if key.revoked_at is not None:
        return
    key.revoked_at, key.revoked_by_id = utcnow(), actor.id
    audit.record("api.key_revoked", target=key, target_label=f"{key.name} ({key.prefix}…)")
    db.session.commit()


# ---------------------------------------------------------------- authentication
class AuthFailure(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def authenticate(header_value, remote_ip):
    """Return (key, org, actor) or raise AuthFailure. Runs before any tenant context exists."""
    if not header_value or not header_value.startswith("Bearer "):
        raise AuthFailure(401, "unauthenticated", "Send your API key as “Authorization: Bearer <key>”.")
    token = header_value[7:].strip()
    if not token.startswith(("hrm_live_", "hrm_test_")) or len(token) > 100:
        raise AuthFailure(401, "invalid_key", "The API key is not valid.")
    key = db.session.execute(select(ApiKey).where(ApiKey.key_hash == hash_token(token))
                             .execution_options(skip_tenant_filter=True)).scalar_one_or_none()
    if key is None:
        raise AuthFailure(401, "invalid_key", "The API key is not valid.")
    if key.revoked_at is not None:
        raise AuthFailure(401, "key_revoked", "This API key was revoked.")
    if not key.is_active:
        raise AuthFailure(401, "key_expired", "This API key has expired.")
    if not ip_allowed(key, remote_ip):
        raise AuthFailure(403, "ip_not_allowed", "Requests from this IP address are not allowed for this key.")
    org = db.session.get(Organization, key.organization_id)
    if org is None or org.is_suspended:
        raise AuthFailure(403, "workspace_suspended", "This workspace is suspended.")
    if not plan_allows(org):
        raise AuthFailure(403, "plan_required", "The API is included in the Business and Enterprise plans.")
    actor = db.session.get(User, key.created_by_id, execution_options={"skip_tenant_filter": True}) \
        if key.created_by_id else None
    if actor is None or not actor.active or actor.organization_id != org.id \
            or not actor.has_permission("integrations.manage"):
        raise AuthFailure(401, "key_owner_inactive",
                          "The person who created this key no longer manages integrations. Create a new key.")
    return key, org, actor


def hit(key, remote_ip):
    """Count one request in the key's per-minute window. Returns (allowed, limit, remaining, reset_epoch)."""
    limit = int(current_app.config.get("API_RATE_LIMIT_PER_MINUTE", 120))
    window = int(time.time() // 60)
    same = ApiKey.rl_window == window
    count = db.session.execute(
        update(ApiKey).where(ApiKey.id == key.id)
        .values(rl_count=case((same, ApiKey.rl_count + 1), else_=1), rl_window=window,
                request_count=ApiKey.request_count + 1, last_used_at=utcnow(), last_used_ip=(remote_ip or "")[:45])
        .returning(ApiKey.rl_count).execution_options(skip_tenant_filter=True, synchronize_session=False)
    ).scalar_one()
    reset = (window + 1) * 60
    return count <= limit, limit, max(0, limit - count), reset


def describe(key):
    exp = key.expires_at
    return {"name": key.name, "prefix": key.prefix, "scopes": list(key.scopes or []),
            "expires_at": exp.astimezone(timezone.utc).isoformat() if isinstance(exp, datetime) and exp.tzinfo
            else (exp.isoformat() if exp else None)}
