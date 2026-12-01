"""Announcements (Stage 9): HR publishes; everyone in the audience reads and acknowledges."""
from datetime import date

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from markupsafe import Markup, escape
from sqlalchemy import select

from app.extensions import db
from app.forms import AnnouncementForm, EmptyForm, _opt
from app.models import Announcement, Department
from app.models.ess import ANNOUNCEMENT_CATEGORIES, CATEGORY_TONES
from app.security.decorators import org_required, permission_required
from app.services import ess as svc
from app.tenancy import get_scoped_or_404

bp = Blueprint("announcements", __name__, url_prefix="/app/announcements")


@bp.app_template_filter("paragraphs")
def paragraphs(text):
    """Plain text → escaped paragraphs with line breaks (no HTML from authors)."""
    blocks = [b.strip() for b in (text or "").replace("\r\n", "\n").split("\n\n") if b.strip()]
    return Markup("".join(f"<p>{escape(b)}</p>".replace("\n", Markup("<br>")) for b in blocks))


@bp.app_context_processor
def _ctx():
    def unread_announcement_count():
        if not current_user.is_authenticated or current_user.organization_id is None:
            return 0
        return len(svc.unread_announcements(current_user))
    return {"category_tones": CATEGORY_TONES, "category_labels": dict(ANNOUNCEMENT_CATEGORIES),
            "unread_announcement_count": unread_announcement_count}


@bp.get("/")
@org_required
def index():
    manage = current_user.has_permission("announcements.manage")
    items = svc.visible_announcements(current_user)
    reads = svc.reads_for(current_user, [a.id for a in items])
    ctx = {"items": items, "reads": reads, "manage": manage}
    if manage:
        ctx["drafts"] = db.session.scalars(select(Announcement).where(Announcement.status == "draft")
                                           .order_by(Announcement.updated_at.desc())).all()
        ctx["past"] = db.session.scalars(select(Announcement).where(
            (Announcement.status == "archived") |
            ((Announcement.status == "published") & (Announcement.expires_on < date.today())))
            .order_by(Announcement.updated_at.desc()).limit(20)).all()
    return render_template("announcements/index.html", **ctx)


def _form(ann=None):
    form = AnnouncementForm(obj=ann)
    depts = db.session.scalars(select(Department).where(Department.status == "active").order_by(Department.name))
    form.department_id.choices = _opt(((d.id, d.name) for d in depts), blank="Everyone in the organization")
    if request.method == "GET" and ann is not None:
        form.department_id.data = str(ann.department_id) if ann.department_id else ""
    if form.validate_on_submit():
        new = ann is None
        ann = ann or Announcement(status="draft")
        form.populate_obj(ann)
        ann.department_id = int(form.department_id.data) if form.department_id.data else None
        svc.save_announcement(current_user, ann, new=new)
        if request.form.get("publish") and ann.status != "published":
            try:
                svc.publish(current_user, ann)
                flash("Announcement published.", "success")
            except svc.ESSError as e:
                flash(str(e), "danger")
        else:
            flash("Announcement saved." if ann.status == "published" else "Draft saved.", "success")
        return redirect(url_for("announcements.show", ann_id=ann.id))
    return render_template("announcements/form.html", form=form, ann=ann)


@bp.route("/new", methods=["GET", "POST"])
@permission_required("announcements.manage")
def new():
    return _form()


@bp.route("/<int:ann_id>/edit", methods=["GET", "POST"])
@permission_required("announcements.manage")
def edit(ann_id):
    return _form(get_scoped_or_404(Announcement, ann_id))


@bp.get("/<int:ann_id>")
@org_required
def show(ann_id):
    ann = get_scoped_or_404(Announcement, ann_id)
    if not svc.can_see(current_user, ann):
        abort(404)
    read = svc.mark_read(current_user, ann) if ann.status == "published" else None
    stats = svc.announcement_stats(ann) if current_user.has_permission("announcements.manage") else None
    return render_template("announcements/show.html", ann=ann, read=read, stats=stats, post=EmptyForm())


@bp.post("/<int:ann_id>/acknowledge")
@org_required
def acknowledge(ann_id):
    if not EmptyForm().validate_on_submit():
        abort(400)
    ann = get_scoped_or_404(Announcement, ann_id)
    if not svc.can_see(current_user, ann) or ann.status != "published":
        abort(404)
    svc.mark_read(current_user, ann, acknowledge=True)
    flash("Thank you — your acknowledgement is recorded.", "success")
    return redirect(url_for("announcements.show", ann_id=ann.id))


@bp.post("/<int:ann_id>/<any(publish, archive):action>")
@permission_required("announcements.manage")
def change_status(ann_id, action):
    if not EmptyForm().validate_on_submit():
        abort(400)
    ann = get_scoped_or_404(Announcement, ann_id)
    try:
        if action == "publish":
            svc.publish(current_user, ann)
            flash("Announcement published and the audience notified.", "success")
        else:
            svc.archive(current_user, ann)
            flash("Announcement archived.", "success")
    except svc.ESSError as e:
        flash(str(e), "danger")
    return redirect(url_for("announcements.show", ann_id=ann.id))
