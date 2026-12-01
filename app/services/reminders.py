"""Scheduled reminders (Stage 17): a daily "waiting for you" digest for approvers.

Run by ``flask notifications remind`` from the daily cron job. Each approver gets **at most one** digest a day,
listing what has been waiting for more than a day: leave requests, training requests, payroll runs to
approve, open HR requests and profile changes. Delegates receive the digest for the requests they can decide.
Weekends and public holidays are not skipped deliberately: the digest is cheap and approvals do not wait.
"""
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import select

from app.extensions import db
from app.models import HRRequest, Notification, Organization, PayrollRun, ProfileChangeRequest, User


def _aware(dt):
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _old(created, cutoff):
    return created is not None and _aware(created) <= cutoff


def digest_for(user, cutoff):
    """[(label, count, link)] of items waiting for ``user`` since before ``cutoff``."""
    from app.services import leave as leave_svc
    from app.services import training as training_svc
    out = []
    if user.has_any_permission("leave.approve", "leave.manage"):
        n = sum(1 for r in leave_svc.pending_for(user) if _old(r.created_at, cutoff))
        if n:
            out.append(("leave request", n, "/app/leave/approvals"))
    if user.has_any_permission("leave.approve", "training.manage", "training.self"):
        try:
            n = sum(1 for x in training_svc.pending_for(user) if _old(x.created_at, cutoff))
        except Exception:  # noqa: BLE001 - training module not set up for this organization
            n = 0
        if n:
            out.append(("training request", n, "/app/training/approvals"))
    if user.has_permission("payroll.approve"):
        n = sum(1 for r in db.session.scalars(select(PayrollRun).where(PayrollRun.status == "submitted"))
                if r.submitted_by_id != user.id and _old(r.submitted_at, cutoff))
        if n:
            out.append(("payroll run", n, "/app/payroll/"))
    if user.has_permission("requests.manage"):
        n = sum(1 for r in db.session.scalars(select(HRRequest).where(HRRequest.status == "open"))
                if _old(r.created_at, cutoff))
        n += sum(1 for r in db.session.scalars(select(ProfileChangeRequest).where(
            ProfileChangeRequest.status == "pending")) if _old(r.created_at, cutoff))
        if n:
            out.append(("HR request", n, "/app/requests/"))
    return out


def send_digests(today=None):
    """Queue one digest per approver per day across every active organization. Returns how many."""
    from app.services.notifications import notify
    from app.tenancy import clear_tenant, set_tenant
    today = today or date.today()
    cutoff = datetime.combine(today, time.min, tzinfo=timezone.utc) - timedelta(days=1)
    day_start = datetime.combine(today, time.min, tzinfo=timezone.utc)
    sent = 0
    orgs = list(db.session.scalars(select(Organization).execution_options(skip_tenant_filter=True)))
    for org in orgs:
        if org.is_suspended:
            continue
        set_tenant(org.id)
        try:
            users = db.session.scalars(select(User).where(User.organization_id == org.id, User.active.is_(True)))
            for u in users:
                items = digest_for(u, cutoff)
                if not items:
                    continue
                already = db.session.scalar(select(Notification.id).where(
                    Notification.user_id == u.id, Notification.title.like("Waiting for your approval%"),
                    Notification.created_at >= day_start))
                if already:
                    continue
                total = sum(c for _, c, _ in items)
                body = ", ".join(f"{c} {label}{'' if c == 1 else 's'}" for label, c, _ in items)
                notify(u, f"Waiting for your approval: {total} item{'' if total == 1 else 's'}",
                       f"{body} waiting for more than a day.", link=items[0][2], icon="list-checks",
                       category="approvals")
                sent += 1
            db.session.commit()
        finally:
            clear_tenant()
    return sent
