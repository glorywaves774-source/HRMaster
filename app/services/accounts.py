"""Registration, authentication (with lockout), onboarding and invitations."""
import re
from datetime import timedelta

from flask import current_app
from sqlalchemy import func, select

from app.extensions import db
from app.models import Invitation, Organization, User, hash_token, utcnow
from app.security.permissions import ORG_ADMIN_ROLE
from app.services import audit
from app.services.notifications import notify
from app.services.rbac import role_by_key
from app.tenancy import set_tenant


class AccountError(ValueError):
    pass


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def find_user_by_email(email):
    return db.session.execute(
        select(User).where(func.lower(User.email) == normalize_email(email))
        .execution_options(skip_tenant_filter=True)
    ).scalar_one_or_none()


def password_problems(password: str, email: str = "", name: str = ""):
    problems = []
    min_len = current_app.config["PASSWORD_MIN_LENGTH"]
    if len(password or "") < min_len:
        problems.append(f"Use at least {min_len} characters.")
    if not re.search(r"[A-Za-z]", password or "") or not re.search(r"\d", password or ""):
        problems.append("Include both letters and numbers.")
    lowered = (password or "").lower()
    local = normalize_email(email).split("@")[0] if email else ""
    if len(local) >= 4 and local in lowered:
        problems.append("Do not include your email name in the password.")
    if lowered in {"password123", "qwerty12345", "1234567890a", "hrmaster123"}:
        problems.append("This password is too common.")
    return problems


# ------------------------------------------------------------------ register
def register_user(full_name, email, password):
    email = normalize_email(email)
    if find_user_by_email(email):
        raise AccountError("An account with this email already exists. Try signing in.")
    user = User(full_name=full_name.strip(), email=email, last_login_at=utcnow())
    user.set_password(password)
    db.session.add(user)
    db.session.flush()
    audit.record("auth.register", target=user, actor=user, organization_id=None)
    db.session.commit()
    return user


# ------------------------------------------------------------------ login
GENERIC_LOGIN_ERROR = "Incorrect email or password."


def authenticate(email, password):
    """Return the user or raise AccountError. Applies account lockout after repeated
    failures. Error messages never reveal whether the email exists."""
    cfg = current_app.config
    user = find_user_by_email(email)
    if user is None:
        # Equalize timing a little by hashing anyway.
        from werkzeug.security import generate_password_hash
        generate_password_hash(password or "x")
        raise AccountError(GENERIC_LOGIN_ERROR)

    if user.is_locked:
        raise AccountError(f"Too many failed attempts. Try again in {cfg['LOGIN_LOCKOUT_MINUTES']} minutes.")

    if not user.check_password(password or ""):
        user.failed_login_count = (user.failed_login_count or 0) + 1
        audit.record("auth.login_failed", target=user, actor=user, organization_id=user.organization_id,
                     details={"attempt": user.failed_login_count})
        if user.failed_login_count >= cfg["LOGIN_MAX_ATTEMPTS"]:
            user.locked_until = utcnow() + timedelta(minutes=cfg["LOGIN_LOCKOUT_MINUTES"])
            user.failed_login_count = 0
            audit.record("auth.locked", target=user, actor=user, organization_id=user.organization_id)
            db.session.commit()
            raise AccountError(f"Too many failed attempts. Try again in {cfg['LOGIN_LOCKOUT_MINUTES']} minutes.")
        db.session.commit()
        raise AccountError(GENERIC_LOGIN_ERROR)

    if not user.is_active:
        raise AccountError("This account has been deactivated. Contact your administrator.")

    user.failed_login_count = 0
    user.locked_until = None
    user.last_login_at = utcnow()
    audit.record("auth.login", target=user, actor=user, organization_id=user.organization_id)
    db.session.commit()
    return user


# ------------------------------------------------------------------ onboarding
def _slugify(name):
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "org"
    return s


def unique_slug(name):
    base = _slugify(name)
    slug, n = base, 2
    while db.session.scalar(select(func.count(Organization.id)).where(Organization.slug == slug)):
        slug = f"{base}-{n}"
        n += 1
    return slug


def create_organization(user, *, name, org_type, country_code, currency, timezone, size_band=None,
                        industry=None, phone=None, email=None):
    if not user.needs_onboarding:
        raise AccountError("Your account already belongs to a workspace.")
    org = Organization(
        name=name.strip(), slug=unique_slug(name), org_type=org_type, country_code=country_code,
        currency=currency, timezone=timezone, size_band=size_band, industry=(industry or None),
        phone=(phone or None), email=(email or user.email),
    )
    org.start_trial(current_app.config["TRIAL_DAYS"])
    db.session.add(org)
    db.session.flush()

    set_tenant(org.id)  # from here on, the new workspace is the tenant context
    user.organization_id = org.id
    user.role = role_by_key(ORG_ADMIN_ROLE)
    audit.record("org.created", target=org, actor=user, organization_id=org.id,
                 details={"plan": org.plan, "trial_days": current_app.config["TRIAL_DAYS"]})
    notify(user, f"Welcome to HRMaster+, {user.first_name}!",
           "Your workspace is ready. Start by inviting your HR team.", link="/app/team", icon="sparkles")
    db.session.commit()
    return org


# ------------------------------------------------------------------ invitations
def invite_user(*, inviter, email, full_name, role, employee=None, link_for=None):
    email = normalize_email(email)
    if role is None or role.scope != "organization":
        raise AccountError("Choose a valid organization role.")
    if role.rank < inviter.role.rank:
        raise AccountError("You cannot invite someone to a more senior role than your own.")
    if find_user_by_email(email):
        raise AccountError("A user with this email already exists on HRMaster+.")
    pending = db.session.scalars(
        select(Invitation).where(Invitation.email == email, Invitation.accepted_at.is_(None),
                                 Invitation.revoked_at.is_(None))
    ).all()
    if any(i.is_usable for i in pending):
        raise AccountError("This person already has a pending invitation.")
    if employee is not None and employee.user_id is not None:
        raise AccountError("This employee already has an HRMaster+ login.")
    inv, token = Invitation.issue(
        current_app.config["INVITATION_TTL_DAYS"], organization_id=inviter.organization_id,
        email=email, full_name=(full_name or "").strip() or None, role_id=role.id, invited_by_id=inviter.id,
        employee_id=employee.id if employee is not None else None,
    )
    db.session.add(inv)
    db.session.flush()
    audit.record("user.invited", target_type="Invitation", target_id=inv.id, target_label=email,
                 details={"role": role.key})
    msg = None
    if link_for is not None:  # Stage 17: e-mail the invitation (the link can still be copied by hand)
        from app.services.notifications import send_direct_email
        org = db.session.get(Organization, inviter.organization_id)
        days = current_app.config["INVITATION_TTL_DAYS"]
        msg = send_direct_email(
            email, f"{inviter.full_name} invited you to {org.name} on HRMaster+",
            [f"Hello{(' ' + inv.full_name.split()[0]) if inv.full_name else ''}, {inviter.full_name} has invited "
             f"you to join {org.name} on HRMaster+ as {role.name}.",
             f"Accept the invitation to set your password. The link expires in {days} days."],
            link_for(token), org_id=inviter.organization_id, link_label="Accept invitation")
    db.session.commit()
    if msg is not None:
        from app.services.notifications import deliver_now
        deliver_now(msg)
    return inv, token


def find_invitation(token):
    if not token or len(token) > 200:
        return None
    return db.session.execute(
        select(Invitation).where(Invitation.token_hash == hash_token(token))
        .execution_options(skip_tenant_filter=True)
    ).scalar_one_or_none()


def accept_invitation(inv, *, full_name, password):
    if not inv or not inv.is_usable:
        raise AccountError("This invitation is no longer valid.")
    if inv.organization.is_suspended:
        raise AccountError("This organization's workspace is currently unavailable.")
    if find_user_by_email(inv.email):
        raise AccountError("An account with this email already exists.")
    set_tenant(inv.organization_id)
    user = User(organization_id=inv.organization_id, email=inv.email, full_name=full_name.strip(),
                role_id=inv.role_id, last_login_at=utcnow())
    user.set_password(password)
    db.session.add(user)
    inv.accepted_at = utcnow()
    db.session.flush()
    if inv.employee is not None and inv.employee.user_id is None:
        inv.employee.user_id = user.id  # links self-service login to the employee record
    audit.record("user.invitation_accepted", target=user, actor=user, details={"invitation_id": inv.id})
    if inv.invited_by is not None and inv.invited_by.is_active:
        notify(inv.invited_by, f"{user.full_name} joined your workspace",
               f"They accepted your invitation as {inv.role.name}.", link="/app/team", icon="user-check")
    db.session.commit()
    return user


# ------------------------------------------------------------------ password reset (Stage 17)
RESET_SALT = "hrmaster-password-reset"
RESET_MAX_PER_HOUR = 3


def _reset_serializer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=RESET_SALT)


def _pw_fingerprint(user):
    import hashlib
    return hashlib.sha256((user.password_hash or "").encode()).hexdigest()[:16]


def password_reset_token(user):
    """Signed, time-limited token that stops working as soon as the password changes (single use)."""
    return _reset_serializer().dumps({"u": user.id, "h": _pw_fingerprint(user)})


def user_from_reset_token(token):
    from itsdangerous import BadSignature, SignatureExpired
    if not token or len(token) > 300:
        return None
    try:
        data = _reset_serializer().loads(token, max_age=current_app.config["PASSWORD_RESET_MINUTES"] * 60)
    except (BadSignature, SignatureExpired):
        return None
    user = db.session.get(User, data.get("u"))
    if user is None or not user.active or data.get("h") != _pw_fingerprint(user):
        return None
    return user


def request_password_reset(email, link_for):
    """Queue a reset e-mail if the address belongs to an active user. Always silent about whether it does.

    ``link_for(token)`` builds the absolute reset URL. Returns the queued message (or None)."""
    from app.models import OutboundMessage
    from app.services.notifications import send_direct_email
    user = find_user_by_email(email)
    if user is None or not user.active:
        return None
    since = utcnow() - timedelta(hours=1)
    recent = db.session.scalar(select(func.count(OutboundMessage.id)).where(
        OutboundMessage.user_id == user.id, OutboundMessage.dedupe_key == "password-reset",
        OutboundMessage.created_at >= since).execution_options(skip_tenant_filter=True)) or 0
    if recent >= RESET_MAX_PER_HOUR:
        audit.record("auth.password_reset_throttled", target=user, actor=user, organization_id=user.organization_id)
        db.session.commit()
        return None
    minutes = current_app.config["PASSWORD_RESET_MINUTES"]
    msg = send_direct_email(
        user.email, "Reset your password",
        [f"Hello {user.first_name}, we received a request to reset your HRMaster+ password.",
         f"The link works once and expires in {minutes} minutes.",
         "If you did not ask for this, ignore this e-mail — your password stays the same."],
        link_for(password_reset_token(user)), user=user, org_id=user.organization_id, link_label="Choose a new password")
    msg.dedupe_key = "password-reset"
    audit.record("auth.password_reset_requested", target=user, actor=user, organization_id=user.organization_id)
    db.session.commit()
    return msg


def reset_password(user, new_password):
    problems = password_problems(new_password, user.email, user.full_name)
    if problems:
        raise AccountError(problems[0])
    from app.services.notifications import notify
    user.set_password(new_password)
    user.failed_login_count, user.locked_until = 0, None
    audit.record("auth.password_reset", target=user, actor=user, organization_id=user.organization_id)
    if user.organization_id is not None:
        notify(user, "Your password was changed",
               "If this wasn't you, contact your HR administrator straight away.", link="/account/",
               icon="lock", category="account")
    db.session.commit()
