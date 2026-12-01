from flask import Blueprint, current_app, flash, redirect, render_template, url_for
from flask_login import current_user, login_required

from app.forms import COUNTRIES, OrganizationForm
from app.models.organization import ORG_TYPES
from app.services.accounts import AccountError, create_organization

bp = Blueprint("onboarding", __name__, url_prefix="/onboarding")


@bp.route("/", methods=["GET", "POST"])
@login_required
def start():
    if not current_user.needs_onboarding:
        return redirect(url_for("dashboard.index") if current_user.organization_id else url_for("platform.index"))
    form = OrganizationForm()
    if form.validate_on_submit():
        try:
            org = create_organization(
                current_user._get_current_object(),
                name=form.name.data, org_type=form.org_type.data, country_code=form.country_code.data,
                currency=form.currency.data, timezone=form.timezone.data, size_band=form.size_band.data or None,
                industry=form.industry.data, phone=form.phone.data,
            )
        except AccountError as e:
            flash(str(e), "danger")
        else:
            flash(f"{org.name} is ready. Your {current_app.config['TRIAL_DAYS']}-day free trial has started.", "success")
            return redirect(url_for("dashboard.index"))
    return render_template("onboarding/start.html", form=form, org_types=ORG_TYPES, countries=COUNTRIES)
