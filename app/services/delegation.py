"""Approval delegation (Stage 17): "I'm away — let a colleague approve for me".

A delegation lets the delegate decide, on the delegator's behalf and between two dates, on the requests that
are waiting for the delegator as **line manager** (leave and training requests). HR-level steps are not
delegated: HR approvals already go to everyone with HR permissions. Decisions record who actually decided and
on whose behalf; both people are notified when a delegation is set up.
"""
from datetime import date

from sqlalchemy import select

from app.extensions import db
from app.models import ApprovalDelegation, User, utcnow
from app.services import audit


class DelegationError(ValueError):
    pass


def active_for_delegator(user_id, on=None):
    on = on or date.today()
    return [d for d in db.session.scalars(select(ApprovalDelegation).where(
        ApprovalDelegation.user_id == user_id, ApprovalDelegation.cancelled_at.is_(None),
        ApprovalDelegation.start_date <= on, ApprovalDelegation.end_date >= on))]


def delegates_of(user_id, on=None):
    """Active users who may currently approve for ``user_id``."""
    return [d.delegate for d in active_for_delegator(user_id, on) if d.delegate and d.delegate.active]


def acting_for(delegate_id, on=None):
    """User ids the given user may currently approve for."""
    on = on or date.today()
    return {d.user_id for d in db.session.scalars(select(ApprovalDelegation).where(
        ApprovalDelegation.delegate_id == delegate_id, ApprovalDelegation.cancelled_at.is_(None),
        ApprovalDelegation.start_date <= on, ApprovalDelegation.end_date >= on))}


def candidates(user):
    """Colleagues who can approve (they hold ``leave.approve``)."""
    users = db.session.scalars(select(User).where(User.organization_id == user.organization_id,
                                                  User.active.is_(True), User.id != user.id)
                               .order_by(User.full_name))
    return [u for u in users if u.has_permission("leave.approve")]


def create(actor, delegator, delegate, start, end, note=None):
    from app.services.notifications import notify
    if delegate is None or delegate.id == delegator.id or delegate.organization_id != delegator.organization_id:
        raise DelegationError("Choose a colleague.")
    if not delegate.active or not delegate.has_permission("leave.approve"):
        raise DelegationError("Choose a colleague who can approve requests.")
    if start is None or end is None or end < start:
        raise DelegationError("The end date must be on or after the start date.")
    if end < date.today():
        raise DelegationError("The period has already ended.")
    if (end - start).days > 366:
        raise DelegationError("A delegation can last at most a year.")
    overlap = db.session.scalar(select(ApprovalDelegation).where(
        ApprovalDelegation.user_id == delegator.id, ApprovalDelegation.cancelled_at.is_(None),
        ApprovalDelegation.start_date <= end, ApprovalDelegation.end_date >= start))
    if overlap is not None:
        raise DelegationError("You already have a delegation for part of that period. Cancel it first.")
    d = ApprovalDelegation(organization_id=delegator.organization_id, user_id=delegator.id, delegate_id=delegate.id,
                           start_date=start, end_date=end, note=(note or "").strip()[:300] or None,
                           created_by_id=actor.id)
    db.session.add(d)
    db.session.flush()
    audit.record("approvals.delegated", target=d, target_label=f"{delegator.full_name} → {delegate.full_name}",
                 details={"from": start.isoformat(), "to": end.isoformat()})
    notify(delegate, f"{delegator.full_name} asked you to approve for them",
           f"From {start:%d %b} to {end:%d %b %Y} you can decide on leave and training requests waiting for "
           f"{delegator.first_name}.", link="/app/leave/approvals", icon="user-check", category="approvals")
    return d


def cancel(actor, d):
    if d.cancelled_at is None:
        d.cancelled_at = utcnow()
        audit.record("approvals.delegation_cancelled", target=d,
                     target_label=f"{d.user.full_name} → {d.delegate.full_name}")


def for_user(user):
    return list(db.session.scalars(select(ApprovalDelegation).where(
        (ApprovalDelegation.user_id == user.id) | (ApprovalDelegation.delegate_id == user.id))
        .order_by(ApprovalDelegation.start_date.desc())))
