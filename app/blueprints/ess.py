"""Employee self-service (Stage 9): /app/me."""
from datetime import date

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from werkzeug.datastructures import CombinedMultiDict

from app.extensions import db
from app.forms import EmployeeUploadForm, EmptyForm, HRRequestForm, ProfileChangeForm
from app.models import EmployeeDocument, HRRequest, ProfileChangeRequest
from app.models.employee import MARITAL_STATUSES
from app.models.ess import FIELD_LABELS, PROFILE_SECTIONS, REQUEST_KINDS
from app.models.payroll import MOMO_NETWORKS, PAYMENT_METHODS
from app.security.decorators import org_required, permission_required
from app.services import audit
from app.services import employees as emp_svc
from app.services import ess as svc
from app.storage import read_file
from app.tenancy import get_scoped_or_404

bp = Blueprint("ess", __name__, url_prefix="/app/me")

REQ_TONES = {"open": "warning", "completed": "success", "declined": "danger", "cancelled": "neutral",
             "pending": "warning", "approved": "success", "rejected": "danger"}
REQ_LABELS = {"open": "Open", "completed": "Completed", "declined": "Declined", "cancelled": "Cancelled",
              "pending": "Pending", "approved": "Approved", "rejected": "Not approved"}


MANAGER_PERMISSIONS = ("employees.view", "users.view", "audit.view", "payroll.view", "leave.approve", "leave.manage",
                       "attendance.team", "reports.view", "announcements.manage", "requests.manage", "org.settings")


def is_self_service_only(user):
    """Users whose role is pure self-service get the employee home instead of the HR dashboard."""
    return (user.is_authenticated and not user.is_platform_user and user.organization_id is not None
            and not user.has_any_permission(*MANAGER_PERMISSIONS))


@bp.app_context_processor
def _ctx():
    return {"self_service_only": lambda: is_self_service_only(current_user),"req_tones": REQ_TONES, "req_labels": REQ_LABELS, "field_labels": FIELD_LABELS,
            "profile_sections": PROFILE_SECTIONS, "request_kinds": REQUEST_KINDS,
            "ess_display": svc.display_value, "ess_mask": svc.mask}


def send_stored(f, inline=False):
    inline = inline and f.content_type in ("application/pdf", "image/png", "image/jpeg", "image/webp")
    resp = Response(read_file(f), mimetype=f.content_type)
    resp.headers["Content-Disposition"] = f'{"inline" if inline else "attachment"}; filename="{f.filename}"'
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _me():
    return emp_svc.current_employee_for(current_user)


def _me_or_page():
    emp = _me()
    if emp is None:
        return None, render_template("ess/not_linked.html")
    return emp, None


def _err(form, e):
    f = getattr(form, e.field, None) if e.field else None
    if f is not None:
        f.errors = list(f.errors) + [str(e)]
    else:
        flash(str(e), "danger")


def _csrf():
    if not EmptyForm().validate_on_submit():
        abort(400)


# ---------------------------------------------------------------- home
def home_context():
    """Data for the self-service home (also rendered as the dashboard for self-service-only users)."""
    org = current_user.organization
    emp = _me()
    ctx = {"employee": emp, "announcements": svc.visible_announcements(current_user)[:4],
           "unread": len(svc.unread_announcements(current_user))}
    if emp is None:
        return ctx
    if current_user.has_permission("attendance.self"):
        from sqlalchemy import select

        from app.models import AttendanceRecord
        from app.services import attendance as att
        now = att.local_now(org)
        ctx["now"] = now
        ctx["open_record"] = att.open_record(emp)
        ctx["today_record"] = db.session.scalar(select(AttendanceRecord).where(
            AttendanceRecord.employee_id == emp.id, AttendanceRecord.work_date == now.date()))
    if current_user.has_permission("leave.apply"):
        from app.services import leave as leave_svc
        bals = leave_svc.balances(emp, date.today().year)
        ctx["balances"] = [b for b in bals if b.leave_type.code in ("ANNUAL", "SICK")][:2] or bals[:2]
    from app.services import payroll as pay_svc
    if pay_svc.plan_allows_payroll(org) and current_user.has_permission("payroll.self"):
        slips = pay_svc.payslips_for(emp)
        ctx["payslip"] = slips[0] if slips else None
    ctx["open_requests"] = [r for r in svc.requests_for(emp) if r.status == "open"][:3]
    ctx["pending_changes"] = [r for r in svc.profile_requests_for(emp) if r.status == "pending"]
    return ctx


@bp.get("/")
@org_required
def home():
    return render_template("ess/home.html", **home_context())


# ---------------------------------------------------------------- profile
@bp.get("/profile")
@permission_required("profile.self")
def profile():
    emp, page = _me_or_page()
    if page:
        return page
    pending = {r.section: r for r in svc.profile_requests_for(emp) if r.status == "pending"}
    return render_template("ess/profile.html", employee=emp, pending=pending,
                           history=[r for r in svc.profile_requests_for(emp) if r.status != "pending"][:10],
                           cancel_form=EmptyForm())


@bp.route("/profile/<section>", methods=["GET", "POST"])
@permission_required("profile.self")
def change(section):
    if section not in PROFILE_SECTIONS:
        abort(404)
    emp, page = _me_or_page()
    if page:
        return page
    form = ProfileChangeForm(CombinedMultiDict((request.files, request.form)) if request.method == "POST" else None)
    current = svc.current_values(emp, section)
    values = dict(current)
    field_errors = {}
    if request.method == "POST":
        values = {f: request.form.get(f, "") for f in PROFILE_SECTIONS[section][2]}
        if form.validate_on_submit():
            try:
                svc.request_profile_change(current_user, emp, current_user.organization, section, values,
                                           form.note.data, form.attachment.data)
                flash("Change sent to HR for approval. Your record will update once it is approved.", "success")
                return redirect(url_for("ess.profile"))
            except svc.ESSError as e:
                db.session.rollback()
                if e.field == "attachment":
                    form.attachment.errors = list(form.attachment.errors) + [str(e)]
                elif e.field:
                    field_errors[e.field] = str(e)
                else:
                    flash(str(e), "danger")
    if section == "bank" and request.method == "GET":
        values["bank_account_number"] = ""  # never prefill the full number
        values["mobile_money_number"] = ""
    return render_template("ess/change.html", employee=emp, section=section, form=form, values=values,
                           current=current, field_errors=field_errors, pending=svc.pending_change(emp, section),
                           titles=svc.TITLES, marital=MARITAL_STATUSES, methods=PAYMENT_METHODS,
                           networks=MOMO_NETWORKS)


@bp.post("/profile/changes/<int:req_id>/cancel")
@permission_required("profile.self")
def cancel_change(req_id):
    _csrf()
    req = get_scoped_or_404(ProfileChangeRequest, req_id)
    try:
        svc.cancel_profile_change(current_user, req)
        flash("Change request cancelled.", "success")
    except svc.ESSError as e:
        flash(str(e), "danger")
    return redirect(url_for("ess.profile"))


# ---------------------------------------------------------------- HR requests
@bp.route("/requests", methods=["GET", "POST"])
@permission_required("requests.self")
def requests():
    emp, page = _me_or_page()
    if page:
        return page
    form = HRRequestForm()
    if request.method == "GET" and request.args.get("kind") in REQUEST_KINDS:
        form.kind.data = request.args["kind"]
    if form.validate_on_submit():
        try:
            req = svc.submit_request(current_user, emp, current_user.organization, form.kind.data,
                                     subject=form.subject.data, addressee=form.addressee.data,
                                     purpose=form.purpose.data, details=form.details.data)
            flash("Request sent to HR. You'll be notified when it is ready.", "success")
            return redirect(url_for("ess.request_detail", req_id=req.id))
        except svc.ESSError as e:
            db.session.rollback()
            _err(form, e)
    return render_template("ess/requests.html", employee=emp, form=form, items=svc.requests_for(emp),
                           open_form=request.method == "POST" or bool(request.args.get("kind")))


def _own_request(req_id):
    req = get_scoped_or_404(HRRequest, req_id)
    if req.employee.user_id != current_user.id:
        abort(404)
    return req


@bp.get("/requests/<int:req_id>")
@permission_required("requests.self")
def request_detail(req_id):
    return render_template("ess/request.html", req=_own_request(req_id), cancel_form=EmptyForm())


@bp.post("/requests/<int:req_id>/cancel")
@permission_required("requests.self")
def cancel_request(req_id):
    _csrf()
    req = _own_request(req_id)
    try:
        svc.cancel_request(current_user, req)
        flash("Request cancelled.", "success")
    except svc.ESSError as e:
        flash(str(e), "danger")
    return redirect(url_for("ess.request_detail", req_id=req.id))


@bp.get("/requests/<int:req_id>/letter")
@org_required
def letter(req_id):
    req = get_scoped_or_404(HRRequest, req_id)
    if not svc.can_view_request(current_user, req) or not req.letter:
        abort(404)
    audit.record("ess.letter_viewed", target=req.employee, target_label=req.employee.full_name,
                 details={"reference": req.reference}, commit=True)
    return render_template("ess/letter.html", data=req.letter, req=req, org=current_user.organization, draft=False)


@bp.get("/requests/<int:req_id>/attachment")
@org_required
def request_attachment(req_id):
    req = get_scoped_or_404(HRRequest, req_id)
    if not svc.can_view_request(current_user, req) or req.response_file is None:
        abort(404)
    return send_stored(req.response_file, request.args.get("inline") == "1")


# ---------------------------------------------------------------- documents
@bp.route("/documents", methods=["GET", "POST"])
@permission_required("documents.self")
def documents():
    emp, page = _me_or_page()
    if page:
        return page
    form = EmployeeUploadForm()
    if form.validate_on_submit():
        try:
            svc.upload_own_document(current_user, emp, current_user.organization, form.file.data,
                                    category=form.category.data, title=form.title.data)
            flash("Document uploaded. HR will review it.", "success")
            return redirect(url_for("ess.documents"))
        except svc.ESSError as e:
            db.session.rollback()
            if e.field == "attachment":
                form.file.errors = list(form.file.errors) + [str(e)]
            else:
                _err(form, e)
    return render_template("ess/documents.html", employee=emp, docs=svc.my_documents(emp), form=form)


@bp.get("/documents/<int:doc_id>")
@permission_required("documents.self")
def document(doc_id):
    emp = _me()
    doc = get_scoped_or_404(EmployeeDocument, doc_id)
    if emp is None or doc.employee_id != emp.id or not doc.visible_to_employee:
        abort(404)
    audit.record("ess.document_downloaded", target=emp, target_label=emp.full_name,
                 details={"document_id": doc.id}, commit=True)
    return send_stored(doc.file, request.args.get("inline") == "1")
