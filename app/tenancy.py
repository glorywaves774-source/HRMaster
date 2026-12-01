"""Tenant isolation — defense in depth.

Context modes (stored on ``flask.g`` for the current request / app context):

* ``tenant``   – an organization user is signed in. Every ORM SELECT/UPDATE/DELETE on a
                 ``TenantScopedMixin`` model is filtered to ``organization_id = <tenant>``
                 and every flush is checked so rows of another tenant cannot be written.
* ``platform`` – platform staff are signed in. Tenant-scoped rows are filtered to
                 ``organization_id IS NULL`` (i.e. platform rows only). Platform staff
                 therefore see *no* tenant data unless code explicitly opens a
                 ``tenant_bypass()`` block, which is always audited.
* ``none``     – anonymous requests, CLI and background code. No automatic filter;
                 such code must filter explicitly (e.g. login looks a user up by email).

These hooks complement — not replace — explicit scoping in services
(``get_scoped_or_404``), permission checks and the automated isolation tests.
"""
from contextlib import contextmanager

from flask import abort, g, has_app_context
from sqlalchemy import event, select
from sqlalchemy.orm import Session, with_loader_criteria

from app.extensions import db
from app.models.base import TenantScopedMixin

MODE_NONE = "none"
MODE_TENANT = "tenant"
MODE_PLATFORM = "platform"


class TenantViolation(RuntimeError):
    """Raised when code attempts to write data belonging to another tenant."""


# ---------------------------------------------------------------- context API
def set_tenant(organization_id: int):
    g._tenant_mode = MODE_TENANT
    g._tenant_id = organization_id


def set_platform_context():
    g._tenant_mode = MODE_PLATFORM
    g._tenant_id = None


def clear_tenant():
    g._tenant_mode = MODE_NONE
    g._tenant_id = None


def tenant_mode() -> str:
    if not has_app_context():
        return MODE_NONE
    return g.get("_tenant_mode", MODE_NONE)


def current_tenant_id():
    if not has_app_context():
        return None
    return g.get("_tenant_id")


def _bypassed() -> bool:
    return has_app_context() and g.get("_tenant_bypass", 0) > 0


@contextmanager
def tenant_bypass(reason: str):
    """Temporarily disable automatic tenant filtering. Use only in platform-admin code
    paths and background jobs; the reason is recorded on ``g`` for audit purposes."""
    if not reason:
        raise ValueError("tenant_bypass requires a reason")
    g._tenant_bypass = g.get("_tenant_bypass", 0) + 1
    reasons = g.setdefault("_tenant_bypass_reasons", [])
    reasons.append(reason)
    try:
        yield
    finally:
        g._tenant_bypass -= 1


# ---------------------------------------------------------------- helpers
def scoped_select(model):
    """``select(model)`` with an explicit tenant predicate (in addition to the hook)."""
    stmt = select(model)
    if tenant_mode() == MODE_TENANT and issubclass(model, TenantScopedMixin):
        stmt = stmt.where(model.organization_id == current_tenant_id())
    return stmt


def get_scoped_or_404(model, object_id):
    """Fetch a tenant-owned row by primary key, or 404 if it belongs to another tenant."""
    try:
        object_id = int(object_id)
    except (TypeError, ValueError):
        abort(404)
    obj = db.session.execute(scoped_select(model).where(model.id == object_id)).scalar_one_or_none()
    if obj is None:
        abort(404)
    if tenant_mode() == MODE_TENANT and obj.organization_id != current_tenant_id():  # belt and braces
        abort(404)
    return obj


# ---------------------------------------------------------------- ORM hooks
def init_tenancy():
    @event.listens_for(Session, "do_orm_execute")
    def _add_tenant_criteria(state):
        if not (state.is_select or state.is_update or state.is_delete):
            return
        if state.execution_options.get("skip_tenant_filter") or _bypassed():
            return
        mode = tenant_mode()
        if mode == MODE_TENANT:
            tid = current_tenant_id()
            state.statement = state.statement.options(
                with_loader_criteria(
                    TenantScopedMixin,
                    lambda cls: cls.organization_id == tid,
                    include_aliases=True,
                )
            )
        elif mode == MODE_PLATFORM:
            state.statement = state.statement.options(
                with_loader_criteria(
                    TenantScopedMixin,
                    lambda cls: cls.organization_id.is_(None),
                    include_aliases=True,
                )
            )

    @event.listens_for(Session, "before_flush")
    def _guard_tenant_writes(session, flush_context, instances):
        if _bypassed():
            return
        mode = tenant_mode()
        if mode == MODE_NONE:
            return
        tid = current_tenant_id() if mode == MODE_TENANT else None
        for obj in list(session.new) + list(session.dirty) + list(session.deleted):
            if not isinstance(obj, TenantScopedMixin):
                continue
            if obj in session.new and obj.organization_id is None and mode == MODE_TENANT:
                obj.organization_id = tid  # auto-assign to the current tenant
            if obj.organization_id != tid:
                raise TenantViolation(
                    f"Blocked write of {type(obj).__name__}(organization_id={obj.organization_id}) "
                    f"in {mode} context (tenant={tid})."
                )
