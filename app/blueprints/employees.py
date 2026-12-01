"""Employee management routes (Stage 4). Business rules live in app.services.employees."""
from datetime import date

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import func, or_, select

from app.blueprints.utils import page_arg
from app.extensions import db
from app.forms import (BulkAllocationForm, ContractForm, DocumentForm, EmployeeForm, EmployeeInviteForm, EmptyForm, PhotoForm,
                       PromotionForm, StatusForm, TransferForm, _opt, opts)
from app.models import Department, Employee, EmployeeDocument, EmploymentContract, StoredFile
from app.models.employee import EMPLOYMENT_STATUSES, EMPLOYMENT_TYPES, LABELS
from app.security.decorators import permission_required
from app.services import audit
from app.services import employees as svc
from app.services.accounts import AccountError, invite_user
from app.services.rbac import organization_roles
from app.storage import UploadError, read_file

bp = Blueprint("employees", __name__, url_prefix="/app/employees")

SORTS = {
    "name": (Employee.first_name, Employee.last_name),
    "number": (Employee.employee_number,),
    "hired": (Employee.hire_date.desc(), Employee.id.desc()),
    "department": (Department.name, Employee.first_name),
}


def _sensitive():
    return current_user.has_permission("employees.sensitive")


def _employee_form(emp=None, formdata=None):
    form = EmployeeForm(formdata=formdata, obj=emp) if formdata is not None else EmployeeForm(obj=emp)
    form.set_choices(svc.active_departments(), svc.active_positions(),
                     svc.supervisor_candidates(exclude_id=emp.id if emp else None))
    # Keep a closed department/archived position visible when editing an old record
    if emp is not None:
        if emp.department and not emp.department.is_active:
            form.department_id.choices += opts([(emp.department.id, f"{emp.department.name} (closed)")])
        if emp.position and emp.position.status != "active":
            form.position_id.choices += opts([(emp.position.id, f"{emp.position.title} (archived)")])
        if emp.supervisor and not emp.supervisor.is_current:
            form.supervisor_id.choices += opts([(emp.supervisor.id, f"{emp.supervisor.full_name} (left)")])
    if not _sensitive():
        form.strip_sensitive()
    if request.method == "GET":
        if emp is None:
            form.hire_date.data = form.hire_date.data or date.today()
            if _sensitive():
                form.salary_currency.data = current_user.organization.currency
        else:
            for f in ("department_id", "position_id", "supervisor_id"):
                getattr(form, f).data = str(getattr(emp, f) or "")
            if _sensitive() and emp.basic_salary:
                from decimal import Decimal
                form.basic_salary.data = Decimal(emp.basic_salary)
    return form


def _values(form):
    from app.services.employees import EMPLOYMENT_FIELDS, PERSONAL_FIELDS
    values = {f: getattr(form, f).data for f in PERSONAL_FIELDS + EMPLOYMENT_FIELDS}
    sensitive = None
    if _sensitive():
        sensitive = {f: getattr(form, f).data for f in EmployeeForm.SENSITIVE}
        if sensitive.get("basic_salary") is not None:
            sensitive["basic_salary"] = str(sensitive["basic_salary"])
    return values, sensitive


def _apply_error(form, e):
    field = getattr(form, e.field, None) if e.field else None
    if field is not None:
        field.errors = list(field.errors) + [str(e)]
    else:
        flash(str(e), "danger")


# ---------------------------------------------------------------- list
@bp.get("/")
@permission_required("employees.view")
def index():
    q = (request.args.get("q") or "").strip()[:100]
    dept = request.args.get("department") or ""
    status = request.args.get("status") or "current"
    etype = request.args.get("type") or ""
    sort = request.args.get("sort") if request.args.get("sort") in SORTS else "name"
    stmt = svc.scoped_employees(current_user).outerjoin(Department, Employee.department_id == Department.id)
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(or_(
            func.lower(Employee.first_name).like(like), func.lower(Employee.last_name).like(like),
            func.lower(func.coalesce(Employee.middle_name, "")).like(like),
            func.lower(Employee.employee_number).like(like), func.lower(func.coalesce(Employee.email, "")).like(like),
            func.coalesce(Employee.phone, "").like(f"%{q}%"),
            func.lower(func.concat(Employee.first_name, " ", Employee.last_name)).like(like)))
    if dept == "none":
        stmt = stmt.where(Employee.department_id.is_(None))
    elif dept.isdigit():
        stmt = stmt.where(Employee.department_id == int(dept))
    if status == "current":
        stmt = stmt.where(Employee.employment_status.in_(("probation", "active", "suspended")))
    elif status == "former":
        stmt = stmt.where(Employee.employment_status.in_(("resigned", "terminated", "retired", "deceased")))
    elif status in dict(EMPLOYMENT_STATUSES):
        stmt = stmt.where(Employee.employment_status == status)
    if etype in dict(EMPLOYMENT_TYPES):
        stmt = stmt.where(Employee.employment_type == etype)
    stmt = stmt.order_by(*SORTS[sort])
    if request.args.get("format") == "csv":
        if not current_user.has_permission("employees.export"):
            abort(403)
        data = svc.export_csv(current_user, stmt)
        return Response(data, mimetype="text/csv", headers={
            "Content-Disposition": f'attachment; filename="employees-{date.today().isoformat()}.csv"'})
    page = db.paginate(stmt, page=page_arg(), per_page=25, error_out=False)
    departments = db.session.scalars(select(Department).order_by(Department.name)).all()
    bulk_form = _bulk_form() if current_user.has_permission("employees.manage") else None
    return render_template("employees/index.html", page=page, q=q, dept=dept, status=status, etype=etype,
                           sort=sort, departments=departments, statuses=EMPLOYMENT_STATUSES, types=EMPLOYMENT_TYPES,
                           bulk_form=bulk_form)


def _bulk_form(formdata=None):
    f = BulkAllocationForm(formdata=formdata) if formdata is not None else BulkAllocationForm(effective_date=date.today())
    f.department_id.choices = _opt(((d.id, d.name) for d in svc.active_departments()), "Keep department")
    f.supervisor_id.choices = _opt([("none", "Remove supervisor")] + [(e.id, f"{e.full_name} ({e.employee_number})")
                                                                      for e in svc.supervisor_candidates()],
                                   "Keep supervisor")
    return f


@bp.post("/allocate")
@permission_required("employees.manage")
def allocate():
    from app.services.structure import AllocationError, bulk_allocate
    form = _bulk_form(request.form)
    ids = [int(i) for i in request.form.getlist("employee_ids") if i.isdigit()][:500]
    back = request.form.get("next") or url_for("employees.index")
    from app.blueprints.utils import is_safe_redirect
    back = back if is_safe_redirect(back) else url_for("employees.index")
    if not form.validate_on_submit():
        flash(_first_error(form), "danger")
        return redirect(back)
    sup = form.supervisor_id.data
    try:
        n = bulk_allocate(current_user, ids,
                          department_id=int(form.department_id.data) if form.department_id.data else None,
                          supervisor_id=int(sup) if sup and sup.isdigit() else None, clear_supervisor=(sup == "none"),
                          effective_date=form.effective_date.data, notes=form.notes.data)
    except (AllocationError, svc.EmployeeError) as e:
        db.session.rollback()
        flash(str(e), "danger")
    else:
        flash(f"{n} employee(s) reassigned. Each change is recorded in their employment history." if n
              else "No changes were needed.", "success" if n else "info")
    return redirect(back)


# ---------------------------------------------------------------- create / edit
@bp.route("/new", methods=["GET", "POST"])
@permission_required("employees.manage")
def create():
    form = _employee_form()
    if form.validate_on_submit():
        values, sensitive = _values(form)
        try:
            emp = svc.create_employee(current_user, values, sensitive=sensitive,
                                      employee_number=form.employee_number.data)
        except svc.EmployeeError as e:
            db.session.rollback()
            _apply_error(form, e)
        else:
            flash(f"{emp.full_name} registered as {emp.employee_number}.", "success")
            return redirect(url_for("employees.show", employee_id=emp.id))
    org = current_user.organization
    next_number = f"{org.number_prefix}-{(org.employee_number_seq or 0) + 1:04d}"
    return render_template("employees/form.html", form=form, employee=None, next_number=next_number)


@bp.route("/<int:employee_id>/edit", methods=["GET", "POST"])
@permission_required("employees.manage")
def edit(employee_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    form = _employee_form(emp)
    if form.validate_on_submit():
        values, sensitive = _values(form)
        try:
            changed = svc.update_employee(current_user, emp, values, sensitive=sensitive)
        except svc.EmployeeError as e:
            db.session.rollback()
            _apply_error(form, e)
        else:
            flash("Employee record updated." if changed else "No changes to save.", "success" if changed else "info")
            return redirect(url_for("employees.show", employee_id=emp.id))
    return render_template("employees/form.html", form=form, employee=emp)


# ---------------------------------------------------------------- profile
TABS = ("overview", "employment", "history", "contracts", "documents")


@bp.get("/<int:employee_id>")
@permission_required("employees.view")
def show(employee_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    tab = request.args.get("tab") if request.args.get("tab") in TABS else "overview"
    ctx = {"employee": emp, "tab": tab, "sensitive": _sensitive(), "mask": svc.mask, "labels": LABELS,
           "can_manage": current_user.has_permission("employees.manage"),
           "can_docs": current_user.has_permission("employees.documents")}
    if tab == "overview":
        ctx["reports"] = db.session.scalars(select(Employee).where(
            Employee.supervisor_id == emp.id, Employee.employment_status.in_(("probation", "active", "suspended")))
            .order_by(Employee.first_name)).all()
        ctx["photo_form"] = PhotoForm()
        ctx["active_contract"] = emp.contracts.filter(EmploymentContract.status == "active").first()
    elif tab == "employment":
        ctx["promotion_form"] = _promotion_form(emp)
        ctx["transfer_form"] = _transfer_form(emp)
        ctx["status_form"] = StatusForm(effective_date=date.today())
        ctx["invite_form"] = _invite_form(emp)
    elif tab == "history":
        ctx["movements"] = emp.movements.all()
        from app.services import performance as perf_svc
        if perf_svc.plan_allows(current_user.organization) and current_user.has_permission("performance.manage"):
            ctx["appraisals"] = perf_svc.history(emp)
        from app.services import relations as er_svc
        if er_svc.plan_allows(current_user.organization):
            er_rows = db.session.scalars(er_svc.visible_cases_stmt(current_user)
                                         .where(er_svc.ERCase.employee_id == emp.id)
                                         .order_by(er_svc.ERCase.created_at.desc())).all()
            if er_rows or current_user.has_permission("relations.manage"):
                ctx["relations_cases"] = er_rows
        from app.services import training as tr_svc
        if tr_svc.plan_allows(current_user.organization) and current_user.has_permission("training.manage"):
            ctx["training_history"] = tr_svc.history(emp)
    elif tab == "contracts":
        ctx["contracts"] = emp.contracts.all()
        ctx["contract_form"] = _contract_form(emp)
    elif tab == "documents":
        docs = emp.documents.all() if ctx["can_docs"] else []
        ctx["documents"] = [d for d in docs if svc.can_access_document(current_user, emp, d)]
        ctx["hidden_confidential"] = len(docs) - len(ctx["documents"])
        ctx["document_form"] = DocumentForm()
        from app.services import documents as doc_svc
        if doc_svc.plan_allows(current_user.organization) and current_user.has_permission("documents.manage"):
            from app.models import GeneratedLetter, SignatureRequest
            reqs = db.session.scalars(select(SignatureRequest).where(SignatureRequest.employee_id == emp.id)
                                      .order_by(SignatureRequest.requested_at)).all()
            ctx["sig_by_doc"] = {r.employee_document_id: r for r in reqs if r.employee_document_id}
            ctx["emp_letters"] = db.session.scalars(select(GeneratedLetter).where(GeneratedLetter.employee_id == emp.id)
                                                    .order_by(GeneratedLetter.issued_at.desc())).all()
    return render_template("employees/show.html", **ctx)


def _promotion_form(emp, formdata=None):
    f = PromotionForm(formdata=formdata) if formdata is not None else PromotionForm(effective_date=date.today())
    f.position_id.choices = _opt((p.id, p.label) for p in svc.active_positions())
    f.department_id.choices = _opt(((d.id, d.name) for d in svc.active_departments()), "Keep current department")
    if not _sensitive():
        del f.new_salary
    return f


def _transfer_form(emp, formdata=None):
    f = TransferForm(formdata=formdata) if formdata is not None else TransferForm(effective_date=date.today())
    f.department_id.choices = _opt((d.id, d.name) for d in svc.active_departments())
    f.position_id.choices = _opt(((p.id, p.label) for p in svc.active_positions()), "Keep current position")
    f.supervisor_id.choices = _opt(((e.id, e.full_name) for e in svc.supervisor_candidates(emp.id)), "No supervisor")
    if formdata is None:
        f.supervisor_id.data = str(emp.supervisor_id or "")
    return f


def _contract_form(emp, formdata=None):
    f = ContractForm(formdata=formdata) if formdata is not None else ContractForm(start_date=date.today())
    docs = emp.documents.all() if current_user.has_permission("employees.documents") else []
    f.document_id.choices = _opt(((d.id, d.title) for d in docs if svc.can_access_document(current_user, emp, d)), "None")
    return f


def _invite_form(emp, formdata=None):
    f = EmployeeInviteForm(formdata=formdata) if formdata is not None else EmployeeInviteForm(email=emp.email)
    rank = current_user.role.rank
    f.role.choices = opts((r.key, r.name) for r in organization_roles() if r.rank >= rank)
    if formdata is None:
        f.role.data = "employee"
    return f


def _back(emp, tab):
    return redirect(url_for("employees.show", employee_id=emp.id, tab=tab))


# ---------------------------------------------------------------- movements
@bp.post("/<int:employee_id>/promote")
@permission_required("employees.manage")
def promote(employee_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    form = _promotion_form(emp, request.form)
    if form.validate_on_submit():
        try:
            svc.promote(current_user, emp, position_id=int(form.position_id.data),
                        department_id=int(form.department_id.data) if form.department_id.data else None,
                        effective_date=form.effective_date.data,
                        new_salary=str(form.new_salary.data) if _sensitive() and form.new_salary.data is not None else None,
                        notes=form.notes.data)
            flash(f"Promotion recorded for {emp.full_name}.", "success")
        except svc.EmployeeError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        flash(_first_error(form), "danger")
    return _back(emp, "employment")


@bp.post("/<int:employee_id>/transfer")
@permission_required("employees.manage")
def transfer(employee_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    form = _transfer_form(emp, request.form)
    if form.validate_on_submit():
        try:
            svc.transfer(current_user, emp, department_id=int(form.department_id.data),
                         position_id=int(form.position_id.data) if form.position_id.data else None,
                         supervisor_id=int(form.supervisor_id.data) if form.supervisor_id.data else None,
                         effective_date=form.effective_date.data, notes=form.notes.data)
            flash(f"Transfer recorded for {emp.full_name}.", "success")
        except svc.EmployeeError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        flash(_first_error(form), "danger")
    return _back(emp, "employment")


@bp.post("/<int:employee_id>/status")
@permission_required("employees.manage")
def change_status(employee_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    form = StatusForm()
    if form.validate_on_submit():
        try:
            svc.change_status(current_user, emp, form.action.data, effective_date=form.effective_date.data,
                              reason=form.reason.data)
            flash(f"{emp.full_name}: {dict(STATUS_LABELS)[form.action.data].lower()} recorded.", "success")
        except svc.EmployeeError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        flash(_first_error(form), "danger")
    return _back(emp, "employment")


STATUS_LABELS = [("confirmation", "Confirmation"), ("suspension", "Suspension"), ("reinstatement", "Reinstatement"),
                 ("resignation", "Resignation"), ("termination", "Termination"), ("retirement", "Retirement"),
                 ("deceased", "Death")]


def _first_error(form):
    for name, errs in form.errors.items():
        if errs:
            label = getattr(form, name).label.text if hasattr(form, name) else name
            return f"{label}: {errs[0]}"
    return "Please check the form and try again."


@bp.post("/<int:employee_id>/invite")
@permission_required("employees.manage", "users.invite")
def invite(employee_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    form = _invite_form(emp, request.form)
    if not form.validate_on_submit():
        flash(_first_error(form), "danger")
        return _back(emp, "employment")
    role = next((r for r in organization_roles() if r.key == form.role.data), None)
    try:
        inv, token = invite_user(inviter=current_user._get_current_object(), email=form.email.data,
                                 full_name=emp.full_name, role=role, employee=emp,
                                 link_for=lambda t: url_for("auth.accept_invite", token=t, _external=True))
    except AccountError as e:
        flash(str(e), "danger")
        return _back(emp, "employment")
    link = url_for("auth.accept_invite", token=token, _external=True)
    return render_template("team/invite_created.html", invitation=inv, link=link,
                                   email_status=_invite_email_status(inv))


# ---------------------------------------------------------------- contracts
@bp.post("/<int:employee_id>/contracts")
@permission_required("employees.manage")
def add_contract(employee_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    form = _contract_form(emp, request.form)
    if form.validate_on_submit():
        try:
            svc.add_contract(current_user, emp, contract_type=form.contract_type.data, start_date=form.start_date.data,
                             end_date=form.end_date.data, reference=form.reference.data, notes=form.notes.data,
                             document_id=int(form.document_id.data) if form.document_id.data else None)
            flash("Contract added.", "success")
        except svc.EmployeeError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        flash(_first_error(form), "danger")
    return _back(emp, "contracts")


@bp.post("/<int:employee_id>/contracts/<int:contract_id>/end")
@permission_required("employees.manage")
def end_contract(employee_id, contract_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    contract = db.session.get(EmploymentContract, contract_id)
    if contract is None or contract.employee_id != emp.id or not EmptyForm().validate_on_submit():
        abort(404)
    svc.end_contract(current_user, emp, contract, date.today())
    flash("Contract ended.", "success")
    return _back(emp, "contracts")


# ---------------------------------------------------------------- photo
@bp.post("/<int:employee_id>/photo")
@permission_required("employees.manage")
def upload_photo(employee_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    form = PhotoForm()
    if form.validate_on_submit():
        try:
            svc.set_photo(current_user, emp, form.photo.data)
            flash("Photo updated.", "success")
        except UploadError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        flash(_first_error(form), "danger")
    return _back(emp, "overview")


@bp.get("/<int:employee_id>/photo")
@permission_required("employees.view")
def photo(employee_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    if not emp.photo_file_id:
        abort(404)
    f = db.session.get(StoredFile, emp.photo_file_id)
    if f is None or f.organization_id != emp.organization_id:
        abort(404)
    resp = Response(read_file(f), mimetype=f.content_type)
    resp.headers["Cache-Control"] = "private, max-age=300"
    resp.set_etag(f.sha256)
    return resp.make_conditional(request)


# ---------------------------------------------------------------- documents
@bp.post("/<int:employee_id>/documents")
@permission_required("employees.documents")
def upload_document(employee_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    form = DocumentForm()
    if form.validate_on_submit():
        confidential = form.confidential.data and _sensitive()
        try:
            svc.add_document(current_user, emp, form.file.data, category=form.category.data, title=form.title.data,
                             expiry_date=form.expiry_date.data, confidential=confidential,
                             shared=form.shared_with_employee.data)
            flash("Document uploaded.", "success")
        except UploadError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        flash(_first_error(form), "danger")
    return _back(emp, "documents")


def _document_or_404(emp, document_id):
    doc = db.session.get(EmployeeDocument, document_id)
    if doc is None or doc.employee_id != emp.id or not svc.can_access_document(current_user, emp, doc):
        abort(404)
    return doc


@bp.get("/<int:employee_id>/documents/<int:document_id>")
@permission_required("employees.documents")
def download_document(employee_id, document_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    doc = _document_or_404(emp, document_id)
    audit.record("employee.document_downloaded", target=emp, target_label=emp.full_name,
                 details={"document_id": doc.id, "title": doc.title})
    db.session.commit()
    f = doc.file
    inline = request.args.get("inline") == "1" and f.content_type in ("application/pdf", "image/png", "image/jpeg", "image/webp")
    resp = Response(read_file(f), mimetype=f.content_type)
    disp = "inline" if inline else "attachment"
    resp.headers["Content-Disposition"] = f'{disp}; filename="{f.filename}"'
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.post("/<int:employee_id>/documents/<int:document_id>/delete")
@permission_required("employees.documents")
def delete_document(employee_id, document_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    doc = _document_or_404(emp, document_id)
    if not EmptyForm().validate_on_submit():
        abort(400)
    from app.models import SignatureRequest
    if db.session.scalar(select(SignatureRequest.id).where(SignatureRequest.employee_document_id == doc.id,
                                                           SignatureRequest.status == "signed")):
        flash("This document has been signed electronically, so it can't be deleted — the signature record "
              "depends on it.", "danger")
        return _back(emp, "documents")
    svc.delete_document(current_user, emp, doc)
    flash("Document deleted.", "success")
    return _back(emp, "documents")


# ---------------------------------------------------------------- ID card
@bp.get("/<int:employee_id>/id-card")
@permission_required("employees.manage")
def id_card(employee_id):
    emp = svc.get_visible_or_404(current_user, employee_id)
    audit.record("employee.id_card_generated", target=emp, target_label=emp.full_name)
    db.session.commit()
    return render_template("employees/id_card.html", employee=emp, org=current_user.organization,
                           issued=date.today())


def _invite_email_status(inv):
    """'sent', 'queued' or 'failed' for the invitation e-mail just queued (Stage 17)."""
    from sqlalchemy import select as _select

    from app.models import OutboundMessage
    m = db.session.scalar(_select(OutboundMessage).where(OutboundMessage.category == "account",
                                                         OutboundMessage.channel == "email")
                          .order_by(OutboundMessage.id.desc()))
    if m is None or m.to_address != inv.email:
        return "failed"
    return "sent" if m.status == "sent" else "queued" if m.status == "queued" else "failed"
