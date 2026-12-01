"""HRMaster+ application factory."""
import logging
import os

import click
from flask import Flask, flash, redirect, render_template, request, url_for
from flask_login import current_user
from flask_wtf.csrf import CSRFError

from app.config import CONFIGS, ProductionConfig
from app.extensions import csrf, db, login_manager, migrate


def create_app(config_name=None, **overrides):
    config_name = config_name or os.environ.get("APP_ENV", "development")
    config_cls = CONFIGS[config_name]
    if config_cls is ProductionConfig:
        ProductionConfig.validate()

    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(config_cls)
    app.config.update(overrides)

    if app.config.get("TRUST_PROXY"):
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    # Extensions
    db.init_app(app)
    migrate.init_app(app, db, compare_type=True, render_as_batch=True)
    csrf.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = "auth.login"
    login_manager.login_message = "Please sign in to continue."
    login_manager.login_message_category = "info"
    login_manager.session_protection = "strong"

    from app import models  # noqa: F401  (register models)
    init_tenancy_once()

    @login_manager.user_loader
    def load_user(user_id):
        from app.models import User
        try:
            return db.session.get(User, int(user_id), execution_options={"skip_tenant_filter": True})
        except (TypeError, ValueError):
            return None

    _register_blueprints(app)
    _register_request_hooks(app)
    _register_error_handlers(app)
    _register_template_helpers(app)
    _register_cli(app)
    return app


_tenancy_initialized = False


def init_tenancy_once():
    """SQLAlchemy session events are global; register them once per process."""
    global _tenancy_initialized
    if not _tenancy_initialized:
        from app.tenancy import init_tenancy
        init_tenancy()
        _tenancy_initialized = True


def _register_blueprints(app):
    from app.blueprints.account import bp as account_bp
    from app.blueprints.attendance import bp as attendance_bp
    from app.blueprints.devices_api import bp as devices_api_bp
    from app.blueprints.auth import bp as auth_bp
    from app.blueprints.dashboard import bp as dashboard_bp
    from app.blueprints.employees import bp as employees_bp
    from app.blueprints.leave import bp as leave_bp
    from app.blueprints.payroll import bp as payroll_bp
    from app.blueprints.ess import bp as ess_bp
    from app.blueprints.hrdesk import bp as hrdesk_bp
    from app.blueprints.announcements import bp as announcements_bp
    from app.blueprints.recruitment import bp as recruitment_bp
    from app.blueprints.careers import bp as careers_bp
    from app.blueprints.performance import bp as performance_bp
    from app.blueprints.training import bp as training_bp
    from app.blueprints.relations import bp as relations_bp
    from app.blueprints.documents import bp as documents_bp
    from app.blueprints.assistant import bp as assistant_bp
    from app.blueprints.reports import bp as reports_bp
    from app.blueprints.messaging import bp as messaging_bp
    from app.blueprints.billing import bp as billing_bp
    from app.blueprints.pwa import bp as pwa_bp
    from app.blueprints.api_v1 import bp as api_v1_bp
    from app.blueprints.integrations import bp as integrations_bp
    from app.blueprints.structure import bp as structure_bp
    from app.blueprints.onboarding import bp as onboarding_bp
    from app.blueprints.organization import bp as organization_bp
    from app.blueprints.platform import bp as platform_bp
    from app.blueprints.public import bp as public_bp
    from app.blueprints.team import bp as team_bp

    for bp in (public_bp, auth_bp, onboarding_bp, dashboard_bp, organization_bp, team_bp, account_bp, platform_bp,
               employees_bp, structure_bp, attendance_bp, devices_api_bp, leave_bp, payroll_bp, ess_bp, hrdesk_bp, announcements_bp,
               recruitment_bp, careers_bp, performance_bp, training_bp, relations_bp, documents_bp, assistant_bp,
               reports_bp, messaging_bp, billing_bp, pwa_bp, api_v1_bp, integrations_bp):
        app.register_blueprint(bp)


def _register_request_hooks(app):
    from app.tenancy import clear_tenant, set_platform_context, set_tenant

    @app.before_request
    def establish_tenant_context():
        clear_tenant()
        if current_user.is_authenticated:
            if current_user.organization_id is not None:
                set_tenant(current_user.organization_id)
            else:
                # Platform staff and users still onboarding: no tenant rows visible.
                set_platform_context()

    @app.after_request
    def security_headers(resp):
        if not app.config.get("SECURITY_HEADERS"):
            return resp
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; font-src 'self'; connect-src 'self'; object-src 'none'; "
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if app.config.get("HSTS"):
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if current_user.is_authenticated:
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    @app.get("/healthz")
    def healthz():
        from sqlalchemy import text
        try:
            db.session.execute(text("SELECT 1"))
            return {"status": "ok"}
        except Exception:  # pragma: no cover
            return {"status": "db-unavailable"}, 503


def _register_error_handlers(app):
    def render_error(code, title, message):
        return render_template("errors/error.html", code=code, title=title, message=message), code

    @app.errorhandler(400)
    def bad_request(e):
        return render_error(400, "Bad request", "The request could not be understood.")

    @app.errorhandler(403)
    def forbidden(e):
        return render_error(403, "Access denied", "You do not have permission to view this page.")

    def wants_json():
        return request.path.startswith("/api/")

    @app.errorhandler(404)
    def not_found(e):
        if wants_json():
            return {"error": {"code": "not_found", "message": "No such API endpoint."}}, 404
        return render_error(404, "Page not found", "The page you are looking for does not exist or was moved.")

    @app.errorhandler(413)
    def too_large(e):
        if wants_json():
            return {"error": {"code": "payload_too_large", "message": "The request body is too large."}}, 413
        flash("The uploaded file is too large.", "danger")
        return redirect(request.referrer or url_for("dashboard.index"))

    @app.errorhandler(CSRFError)
    def csrf_error(e):
        flash("Your session expired or the form was invalid. Please try again.", "warning")
        return redirect(request.referrer or url_for("public.index"))

    @app.errorhandler(500)
    def server_error(e):
        db.session.rollback()
        if wants_json():
            return {"error": {"code": "server_error", "message": "Something went wrong on our side."}}, 500
        return render_error(500, "Something went wrong", "An unexpected error occurred. Our team has been notified.")


def _register_template_helpers(app):
    from app.forms import EmptyForm
    from app.services.audit import label_for

    @app.context_processor
    def inject_globals():
        ctx = {"app_name": app.config["APP_NAME"], "post_form": EmptyForm(), "audit_label": label_for}
        if current_user.is_authenticated and not current_user.needs_onboarding:
            from app.services.notifications import recent, unread_count
            if current_user.organization_id is not None:
                ctx["unread_notifications"] = unread_count(current_user)
                ctx["recent_notifications"] = recent(current_user, 6)
        return ctx

    @app.template_filter("dt")
    def format_dt(value, fmt="%d %b %Y, %H:%M"):
        if not value:
            return "—"
        tzname = None
        if current_user.is_authenticated and current_user.organization is not None:
            tzname = current_user.organization.timezone
        try:
            from datetime import timezone as _tz
            from zoneinfo import ZoneInfo
            if value.tzinfo is None:
                value = value.replace(tzinfo=_tz.utc)
            if tzname:
                value = value.astimezone(ZoneInfo(tzname))
        except Exception:
            pass
        return value.strftime(fmt)

    @app.template_filter("date")
    def format_date(value):
        return format_dt(value, "%d %b %Y")

    @app.template_filter("number")
    def format_number(value):
        return f"{value:,}" if value is not None else "—"


def _register_cli(app):
    from app.services.rbac import sync_rbac

    @app.cli.group("rbac")
    def rbac():
        """Roles & permissions."""

    @rbac.command("sync")
    def rbac_sync():
        """Upsert roles and permissions from app/security/permissions.py."""
        sync_rbac()
        click.echo("Roles and permissions synchronized.")

    @app.cli.group("crypto")
    def crypto_cli():
        """Field-encryption key management."""

    @crypto_cli.command("generate-key")
    def crypto_generate():
        """Print a new Fernet key for FIELD_ENCRYPTION_KEYS."""
        from app.security.crypto import generate_key
        click.echo(generate_key())

    @crypto_cli.command("rotate")
    def crypto_rotate():
        """Re-encrypt all protected fields with the newest key (first in FIELD_ENCRYPTION_KEYS)."""
        from app.models import Employee, EmployeeMovement
        from app.security.crypto import rotate
        from sqlalchemy import Text, cast, text
        n = 0
        for model, cols in ((Employee, ("ghana_card_number", "ssnit_number", "tin", "bank_account_number", "basic_salary")),
                            (EmployeeMovement, ("from_salary", "to_salary"))):
            table = model.__table__
            with db.engine.begin() as conn:
                # cast(..., Text) reads raw ciphertext (bypasses the EncryptedString decrypting type)
                rows = conn.execute(db.select(table.c.id, *[cast(table.c[c], Text) for c in cols])).all()
                for row in rows:
                    vals = {c: rotate(v) for c, v in zip(cols, row[1:]) if v}
                    if vals:
                        sets = ", ".join(f"{c} = :{c}" for c in vals)  # column names are fixed above
                        conn.execute(text(f"UPDATE {table.name} SET {sets} WHERE id = :id"), {**vals, "id": row[0]})
                        n += 1
        click.echo(f"Re-encrypted {n} rows.")

    @app.cli.command("create-superadmin")
    @click.option("--email", prompt=True)
    @click.option("--name", "full_name", prompt="Full name")
    @click.password_option()
    def create_superadmin(email, full_name, password):
        """Create a platform Super Administrator account."""
        from app.models import User
        from app.services import audit
        from app.services.accounts import find_user_by_email, normalize_email, password_problems
        from app.services.rbac import role_by_key

        sync_rbac()
        if find_user_by_email(email):
            raise click.ClickException("A user with that email already exists.")
        problems = password_problems(password, email)
        if problems:
            raise click.ClickException(" ".join(problems))
        user = User(email=normalize_email(email), full_name=full_name, role=role_by_key("super_admin"))
        user.set_password(password)
        db.session.add(user)
        db.session.flush()
        audit.record("platform.admin_created", target=user, actor=None, organization_id=None)
        db.session.commit()
        click.echo(f"Super Administrator {user.email} created.")
