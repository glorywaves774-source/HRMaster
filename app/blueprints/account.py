from flask import Blueprint, flash, redirect, render_template, url_for
from flask_login import current_user, login_required

from app.extensions import db
from app.forms import PasswordChangeForm, ProfileForm
from app.services import audit

bp = Blueprint("account", __name__, url_prefix="/account")


@bp.route("/", methods=["GET", "POST"])
@login_required
def profile():
    if current_user.needs_onboarding:
        return redirect(url_for("onboarding.start"))
    form = ProfileForm(obj=current_user)
    pw_form = PasswordChangeForm(prefix="pw")
    if form.validate_on_submit():
        current_user.full_name = form.full_name.data.strip()
        current_user.job_title = form.job_title.data or None
        current_user.phone = form.phone.data or None
        audit.record("user.profile_updated", target=current_user._get_current_object(),
                     organization_id=current_user.organization_id)
        db.session.commit()
        flash("Profile updated.", "success")
        return redirect(url_for("account.profile"))
    return render_template("account/profile.html", form=form, pw_form=pw_form)


@bp.post("/password")
@login_required
def change_password():
    form = ProfileForm(obj=current_user)
    pw_form = PasswordChangeForm(prefix="pw")
    if pw_form.validate_on_submit():
        if not current_user.check_password(pw_form.current_password.data):
            pw_form.current_password.errors.append("Your current password is incorrect.")
        else:
            current_user.set_password(pw_form.password.data)
            audit.record("auth.password_changed", target=current_user._get_current_object(),
                         organization_id=current_user.organization_id)
            db.session.commit()
            flash("Password changed.", "success")
            return redirect(url_for("account.profile"))
    return render_template("account/profile.html", form=form, pw_form=pw_form), 400
