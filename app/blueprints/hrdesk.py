"""HR desk (Stage 9): process employee requests, profile changes and uploaded documents."""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import select
from werkzeug.datastructures import CombinedMultiDict

from app.extensions import db
from app.forms import DecisionNoteForm, IssueLetterForm, RequestResponseForm
from app.models import EmployeeDocument, HRRequest, ProfileChangeRequest
from app.blueprints.ess import send_stored
from app.security.decorators import permission_required
from app.services import ess as svc
from app.tenancy import get_scoped_or_404

bp = Blueprint("hrdesk", __name__, url_prefix="/app/requests")


@bp.app_context_processor
def _ctx():
    def desk_count():
        if not current_user.is_authenticated or current_user.organization_id is None:
            return 0
        if not current_user.has_permission("requests.manage"):
            return 0
        return svc.desk_counts(current_user)["total"]
    return {"desk_count": desk_count}


@bp.get("/")
@permission_required("requests.manage")
def index():
    tab = request.args.get("tab", "requests")
    if tab not in ("requests", "profile", "documents", "history"):
        tab = "requests"
    sens = current_user.has_permission("employees.sensitive")
    counts = svc.desk_counts(current_user)
    ctx = {"tab": tab, "counts": counts}
    if tab == "requests":
        ctx["items"] = [r for r in db.session.scalars(select(HRRequest).where(HRRequest.status == "open")
                                                      .order_by(HRRequest.created_at))
                        if r.employee.user_id != current_user.id and (sens or not r.needs_sensitive)]
    elif tab == "profile":
        ctx["items"] = [r for r in db.session.scalars(select(ProfileChangeRequest).where(
            ProfileChangeRequest.status == "pending").order_by(ProfileChangeRequest.created_at))
            if svc.can_decide_profile(current_user, r)]
    elif tab == "documents":
        ctx["items"] = [d for d in svc.pending_documents() if d.employee.user_id != current_user.id]
        ctx["note_form"] = DecisionNoteForm()
    else:
        reqs = db.session.scalars(select(HRRequest).where(HRRequest.status != "open")
                                  .order_by(HRRequest.updated_at.desc()).limit(50)).all()
        profs = db.session.scalars(select(ProfileChangeRequest).where(ProfileChangeRequest.status != "pending")
                                   .order_by(ProfileChangeRequest.updated_at.desc()).limit(50)).all()
        ctx["reqs"] = [r for r in reqs if sens or not r.needs_sensitive]
        ctx["profs"] = [r for r in profs if sens or not r.needs_sensitive]
    return render_template("hrdesk/index.html", **ctx)


# ---------------------------------------------------------------- profile changes
@bp.route("/profile/<int:req_id>", methods=["GET", "POST"])
@permission_required("requests.manage")
def profile_change(req_id):
    req = get_scoped_or_404(ProfileChangeRequest, req_id)
    if req.needs_sensitive and not current_user.has_permission("employees.sensitive"):
        abort(404)
    form = DecisionNoteForm()
    if request.method == "POST":
        action = request.form.get("action")
        if not form.validate_on_submit() or action not in ("approve", "reject"):
            abort(400)
        try:
            conflicts = svc.decide_profile(current_user, req, action == "approve", form.note.data)
            flash("Change approved and applied to the employee record." if action == "approve"
                  else "Change not approved; the employee has been told why.", "success")
            if conflicts:
                flash("Note: HR had changed " + ", ".join(svc.FIELD_LABELS[f] for f in conflicts) +
                      " since the request was made; the employee's new value was applied.", "warning")
            return redirect(url_for("hrdesk.index", tab="profile"))
        except svc.ESSError as e:
            db.session.rollback()
            if e.field == "note":
                form.note.errors = list(form.note.errors) + [str(e)]
            else:
                flash(str(e), "danger")
    return render_template("hrdesk/profile_change.html", req=req, form=form,
                           can_decide=svc.can_decide_profile(current_user, req))


@bp.get("/profile/<int:req_id>/attachment")
@permission_required("requests.manage")
def profile_attachment(req_id):
    req = get_scoped_or_404(ProfileChangeRequest, req_id)
    if req.attachment is None or (req.needs_sensitive and not current_user.has_permission("employees.sensitive")):
        abort(404)
    return send_stored(req.attachment, request.args.get("inline") == "1")


# ---------------------------------------------------------------- HR requests
def _req(req_id):
    req = get_scoped_or_404(HRRequest, req_id)
    if not svc.can_view_request(current_user, req):
        abort(404)
    return req


@bp.route("/hr/<int:req_id>", methods=["GET", "POST"])
@permission_required("requests.manage")
def hr_request(req_id):
    req = _req(req_id)
    org = current_user.organization
    letter_form = IssueLetterForm()
    resp_form = RequestResponseForm(CombinedMultiDict((request.files, request.form))
                                    if request.method == "POST" else None)
    if request.method == "GET":
        letter_form.signatory_name.data = current_user.full_name
        letter_form.signatory_title.data = "Human Resource Manager"
    action = request.form.get("action")
    if request.method == "POST":
        try:
            if action == "issue":
                if letter_form.validate_on_submit():
                    svc.issue_letter(current_user, req, org, signatory_name=letter_form.signatory_name.data,
                                     signatory_title=letter_form.signatory_title.data, extra=letter_form.extra.data)
                    flash(f"Letter {req.reference} issued. The employee can now view and print it.", "success")
                    return redirect(url_for("hrdesk.hr_request", req_id=req.id))
            elif action in ("respond", "decline"):
                if resp_form.validate_on_submit():
                    if action == "respond":
                        svc.respond(current_user, req, resp_form.response.data, resp_form.attachment.data)
                        flash("Response sent and request completed.", "success")
                    else:
                        svc.decline(current_user, req, resp_form.response.data)
                        flash("Request declined.", "success")
                    return redirect(url_for("hrdesk.hr_request", req_id=req.id))
            else:
                abort(400)
        except svc.ESSError as e:
            db.session.rollback()
            target = resp_form if action in ("respond", "decline") else letter_form
            f = getattr(target, e.field, None) if e.field else None
            if e.field == "attachment":
                f = resp_form.attachment
            if f is not None:
                f.errors = list(f.errors) + [str(e)]
            else:
                flash(str(e), "danger")
    preview = None
    if req.is_letter and req.status == "open":
        try:
            preview = svc.letter_data(req, org, signatory_name=letter_form.signatory_name.data or "",
                                      signatory_title=letter_form.signatory_title.data or "")
        except svc.ESSError as e:
            flash(str(e), "warning")
    return render_template("hrdesk/hr_request.html", req=req, letter_form=letter_form, resp_form=resp_form,
                           can_handle=svc.can_handle(current_user, req), preview=preview)


@bp.get("/hr/<int:req_id>/preview")
@permission_required("requests.manage")
def letter_preview(req_id):
    req = _req(req_id)
    if not req.is_letter or req.status != "open":
        abort(404)
    try:
        data = svc.letter_data(req, current_user.organization, signatory_name=current_user.full_name,
                               signatory_title="Human Resource Manager")
    except svc.ESSError as e:
        flash(str(e), "danger")
        return redirect(url_for("hrdesk.hr_request", req_id=req.id))
    return render_template("ess/letter.html", data=data, req=req, org=current_user.organization, draft=True)


# ---------------------------------------------------------------- documents
@bp.post("/documents/<int:doc_id>/<any(approve, reject):action>")
@permission_required("requests.manage")
def review_document(doc_id, action):
    doc = get_scoped_or_404(EmployeeDocument, doc_id)
    form = DecisionNoteForm()
    if not form.validate_on_submit():
        abort(400)
    try:
        svc.review_document(current_user, doc, action == "approve", form.note.data)
        flash("Document accepted and filed." if action == "approve" else "Document returned to the employee.",
              "success")
    except svc.ESSError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(url_for("hrdesk.index", tab="documents"))


@bp.get("/documents/<int:doc_id>")
@permission_required("requests.manage")
def document(doc_id):
    doc = get_scoped_or_404(EmployeeDocument, doc_id)
    if not doc.submitted_by_employee:
        abort(404)
    return send_stored(doc.file, request.args.get("inline") == "1")
