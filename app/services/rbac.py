from sqlalchemy import select

from app.extensions import db
from app.models import Permission, Role
from app.security.permissions import PERMISSIONS, ROLES


def sync_rbac():
    """Idempotently upsert permissions, roles and role→permission mappings from the
    code matrix. Safe to run on every deploy."""
    existing_perms = {p.key: p for p in db.session.scalars(select(Permission))}
    for key, (module, desc) in PERMISSIONS.items():
        p = existing_perms.get(key)
        if p is None:
            p = Permission(key=key, module=module, description=desc)
            db.session.add(p)
            existing_perms[key] = p
        else:
            p.module, p.description = module, desc

    existing_roles = {r.key: r for r in db.session.scalars(select(Role))}
    for key, (name, scope, rank, desc, perms) in ROLES.items():
        r = existing_roles.get(key)
        if r is None:
            r = Role(key=key)
            db.session.add(r)
        r.name, r.scope, r.rank, r.description = name, scope, rank, desc
        r.permissions = sorted((existing_perms[k] for k in perms), key=lambda p: p.key)
    db.session.commit()


def role_by_key(key):
    return db.session.execute(select(Role).where(Role.key == key)).scalar_one_or_none()


def organization_roles():
    return list(db.session.scalars(select(Role).where(Role.scope == "organization").order_by(Role.rank)))
