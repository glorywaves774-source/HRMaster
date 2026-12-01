from functools import wraps

from flask import abort, redirect, url_for
from flask_login import current_user, login_required


def org_required(view):
    """Signed-in organization member of an active (non-suspended) workspace."""
    @wraps(view)
    @login_required
    def wrapper(*args, **kwargs):
        if current_user.needs_onboarding:
            return redirect(url_for("onboarding.start"))
        if current_user.organization_id is None:
            abort(403)
        if current_user.organization.is_suspended:
            return redirect(url_for("dashboard.suspended"))
        return view(*args, **kwargs)
    return wrapper


def permission_required(*keys):
    """Require ALL listed permissions (and org membership for tenant permissions)."""
    platform = all(k.startswith("platform.") for k in keys)

    def decorator(view):
        @wraps(view)
        @login_required
        def wrapper(*args, **kwargs):
            if platform:
                if not current_user.is_platform_user:
                    abort(403)
            else:
                if current_user.needs_onboarding:
                    return redirect(url_for("onboarding.start"))
                if current_user.organization_id is None:
                    abort(403)
                if current_user.organization.is_suspended:
                    return redirect(url_for("dashboard.suspended"))
            if not current_user.has_permission(*keys):
                abort(403)
            return view(*args, **kwargs)
        return wrapper
    return decorator
