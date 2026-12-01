from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required, login_user, logout_user

from app.blueprints.utils import is_safe_redirect
from app.forms import AcceptInviteForm, ForgotPasswordForm, LoginForm, RegisterForm, ResetPasswordForm
from app.services import audit
from app.services.accounts import (AccountError, accept_invitation, authenticate, find_invitation, register_user,
                                   request_password_reset, reset_password, user_from_reset_token)
from app.extensions import db

bp = Blueprint("auth", __name__)


def _home_for(user):
    if user.is_platform_user:
        return url_for("platform.index")
    if user.needs_onboarding:
        return url_for("onboarding.start")
    return url_for("dashboard.index")


@bp.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(_home_for(current_user))
    if not current_app.config["ALLOW_SELF_SIGNUP"]:
        abort(404)
    form = RegisterForm()
    if form.validate_on_submit():
        try:
            user = register_user(form.full_name.data, form.email.data, form.password.data)
        except AccountError as e:
            form.email.errors.append(str(e))
        else:
            login_user(user)
            flash("Account created. Now let's set up your organization.", "success")
            return redirect(url_for("onboarding.start"))
    return render_template("auth/register.html", form=form)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(_home_for(current_user))
    form = LoginForm()
    error = None
    if form.validate_on_submit():
        try:
            user = authenticate(form.email.data, form.password.data)
        except AccountError as e:
            error = str(e)
        else:
            login_user(user, remember=form.remember.data)
            nxt = request.args.get("next")
            return redirect(nxt if is_safe_redirect(nxt) else _home_for(user))
    return render_template("auth/login.html", form=form, error=error)


@bp.post("/logout")
@login_required
def logout():
    audit.record("auth.logout", target=current_user._get_current_object(),
                 organization_id=current_user.organization_id)
    db.session.commit()
    logout_user()
    flash("You have been signed out.", "info")
    return redirect(url_for("auth.login"))


@bp.route("/invite/<token>", methods=["GET", "POST"])
def accept_invite(token):
    if current_user.is_authenticated:
        flash("Sign out first to accept an invitation for another account.", "warning")
        return redirect(_home_for(current_user))
    inv = find_invitation(token)
    if inv is None or not inv.is_usable:
        return render_template("auth/invite_invalid.html", invitation=inv), 410 if inv else 404
    form = AcceptInviteForm()
    if request.method == "GET" and inv.full_name:
        form.full_name.data = inv.full_name
    if form.validate_on_submit():
        try:
            user = accept_invitation(inv, full_name=form.full_name.data, password=form.password.data)
        except AccountError as e:
            flash(str(e), "danger")
        else:
            login_user(user)
            flash(f"Welcome to {user.organization.name}!", "success")
            return redirect(url_for("dashboard.index"))
    return render_template("auth/accept_invite.html", form=form, invitation=inv)


# ---------------------------------------------------------------- password reset (Stage 17)
@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if current_user.is_authenticated:
        return redirect(url_for("account.profile"))
    form = ForgotPasswordForm()
    if form.validate_on_submit():
        msg = request_password_reset(form.email.data,
                                     lambda t: url_for("auth.reset_password_view", token=t, _external=True))
        if msg is not None:
            from app.services.notifications import deliver_now
            deliver_now(msg)
        # Same answer whether or not the address has an account.
        return render_template("auth/forgot_sent.html", email=form.email.data)
    return render_template("auth/forgot.html", form=form)


@bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password_view(token):
    user = user_from_reset_token(token)
    if user is None:
        return render_template("auth/reset_invalid.html"), 400
    form = ResetPasswordForm()
    error = None
    if form.validate_on_submit():
        try:
            reset_password(user, form.password.data)
        except AccountError as e:
            error = str(e)
        else:
            if current_user.is_authenticated:
                logout_user()
            flash("Your password has been changed. Sign in with your new password.", "success")
            return redirect(url_for("auth.login"))
    return render_template("auth/reset.html", form=form, error=error, user=user)

