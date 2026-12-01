from flask import Blueprint, render_template

from app.models.organization import PLANS

bp = Blueprint("public", __name__)


@bp.get("/")
def index():
    return render_template("public/index.html", plans=PLANS)
