"""Documents & contracts (Stage 14): HR at /app/documents, self-service at /app/me/{library,letters,sign}."""

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import select
from werkzeug.datastructures import CombinedMultiDict

from app.blueprints.ess import send_stored
from app.extensions import db
from app.forms import (CategoryForm, DocumentVersionForm, EmptyForm, LetterTemplateForm, LibraryDocumentForm,
                       SignatureRequestForm, SignForm, _opt, opts)
from app.models import (Department, Document, Employee, EmployeeDocument, GeneratedLetter, LetterTemplate,
                        SignatureRequest)
from app.models.employee import CURRENT_STATUSES
from app.security.decorators import org_required, permission_required
from app.services import documents as svc
from app.services import esign
from app.tenancy import get_scoped_or_404

bp = Blueprint("documents", __name__, url_prefix="/app")

SIG_TONES = {"pending": "warning", "signed": "success", "declined": "danger", "cancelled": "neutral",
             "expired": "neutral"}
_GATED = ("/app/documents", "/app/me/library", "/app/me/letters", "/app/me/sign")


@bp.app_context_processor
def _ctx():
    def documents_enabled():
        org = current_user.organization if current_user.is_authenticated else None
        return svc.plan_allows(org)

    def documents_todo():
        """Signatures and acknowledgements waiting for the signed-in employee."""
        if not current_user.is_authenticated or current_user.organization_id is None:
            return 0
        if not svc.plan_allows(current_user.organization):
            return 0
        emp = svc.employee_of(current_user)
        if emp is None:
            return 0
        sigs = [r for r in svc.my_signature_requests(emp) if r.effective_status == "pending"]
        return len(sigs) + len(svc.pending_acknowledgements(emp))
    return {"documents_enabled": documents_enabled, "documents_todo": documents_todo, "sig_tones": SIG_TONES}


@bp.before_request
def _plan_gate():
    if not request.path.startswith(_GATED):
        return None
    if not current_user.is_authenticated or current_user.organization_id is None:
        return None
    if not svc.plan_allows(current_user.organization):
        return render_template("documents/upgrade.html"), 402
    return None


def _org():
    return current_user.organization


def _csrf():
    if not EmptyForm().validate_on_submit():
        abort(400)


def _err(form, e):
    f = getattr(form, e.field, None) if (form is not None and e.field) else None
    if f is not None:
        f.errors = list(f.errors) + [str(e)]
    else:
        flash(str(e), "danger")


def _form_errors(form):
    for f in form:
        for e in f.errors:
            flash(f"{f.label.text}: {e}", "danger")
            return


def _employees():
    return db.session.scalars(select(Employee).where(Employee.employment_status.in_(CURRENT_STATUSES))
                              .order_by(Employee.first_name, Employee.last_name)).all()


# ================================================================ overview & expiry
@bp.get("/documents/")
@permission_required("documents.manage")
def index():
    return render_template("documents/index.html", o=svc.overview())


@bp.get("/documents/expiring")
@permission_required("documents.manage")
def expiring():
    try:
        days = max(7, min(365, int(request.args.get("days", svc.EXPIRY_WINDOW_DAYS))))
    except ValueError:
        days = svc.EXPIRY_WINDOW_DAYS
    return render_template("documents/expiring.html", items=svc.expiring(days), days=days)


@bp.post("/documents/expiring/remind")
@permission_required("documents.manage")
def send_reminders():
    _csrf()
    r = svc.send_reminders(_org(), actor=current_user)
    if r["items"]:
        flash(f"Reminders sent for {r['items']} item{'s' if r['items'] != 1 else ''}"
              + (f", including {r['employees']} to employees" if r["employees"] else "") + ".", "success")
    else:
        flash("Nothing new to remind about — items are reminded at most once a week.", "info")
    return redirect(url_for("documents.expiring"))


# ================================================================ library (HR)
@bp.get("/documents/library")
@permission_required("documents.manage")
def library():
    svc.ensure_categories(_org())
    cat = request.args.get("category", type=int)
    show = request.args.get("show", "active")
    stmt = select(Document).order_by(Document.title)
    stmt = stmt.where(Document.status == ("archived" if show == "archived" else "active"))
    if cat:
        stmt = stmt.where(Document.category_id == cat)
    docs = db.session.scalars(stmt).all()
    return render_template("documents/library.html", docs=docs, cats=svc.categories(), cat=cat, show=show,
                           cat_form=CategoryForm(), stats={d.id: svc.ack_stats(d) for d in docs})


@bp.post("/documents/library/categories")
@permission_required("documents.manage")
def add_category():
    form = CategoryForm()
    if form.validate_on_submit():
        try:
            svc.add_category(current_user, _org(), form.name.data)
            flash("Category added.", "success")
        except svc.DocumentsError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        _form_errors(form)
    return redirect(url_for("documents.library"))


def _library_form(doc=None):
    svc.ensure_categories(_org())
    form = LibraryDocumentForm(CombinedMultiDict((request.files, request.form)) if request.method == "POST" else None,
                               obj=doc)
    form.category_id.choices = _opt(((c.id, c.name) for c in svc.categories()), "Choose…")
    depts = db.session.scalars(select(Department).order_by(Department.name)).all()
    form.department_ids.choices = opts((d.id, d.name) for d in depts)
    if request.method == "GET" and doc is not None:
        form.category_id.data = str(doc.category_id)
        form.department_ids.data = [str(i) for i in (doc.department_ids or [])]
    return form


def _library_values(form):
    return {"title": form.title.data, "category_id": form.category_id.data, "description": form.description.data,
            "audience": form.audience.data, "department_ids": form.department_ids.data,
            "requires_acknowledgement": form.requires_acknowledgement.data, "review_date": form.review_date.data,
            "effective_date": form.effective_date.data, "notes": form.notes.data}


@bp.route("/documents/library/new", methods=["GET", "POST"])
@permission_required("documents.manage")
def new_document():
    form = _library_form()
    if form.validate_on_submit():
        try:
            doc = svc.create_document(current_user, _org(), _library_values(form), form.file.data)
            flash("Document published.", "success")
            return redirect(url_for("documents.library_document", did=doc.id))
        except svc.DocumentsError as e:
            db.session.rollback()
            _err(form, e)
    return render_template("documents/library_form.html", form=form, doc=None)


@bp.route("/documents/library/<int:did>/edit", methods=["GET", "POST"])
@permission_required("documents.manage")
def edit_document(did):
    doc = get_scoped_or_404(Document, did)
    form = _library_form(doc)
    del form.file, form.notes, form.effective_date
    if form.validate_on_submit():
        try:
            svc.update_document(current_user, doc, _library_values_edit(form))
            flash("Document updated.", "success")
            return redirect(url_for("documents.library_document", did=doc.id))
        except svc.DocumentsError as e:
            db.session.rollback()
            _err(form, e)
    return render_template("documents/library_form.html", form=form, doc=doc)


def _library_values_edit(form):
    return {"title": form.title.data, "category_id": form.category_id.data, "description": form.description.data,
            "audience": form.audience.data, "department_ids": form.department_ids.data,
            "requires_acknowledgement": form.requires_acknowledgement.data, "review_date": form.review_date.data}


@bp.get("/documents/library/<int:did>")
@permission_required("documents.manage")
def library_document(did):
    doc = get_scoped_or_404(Document, did)
    depts = {d.id: d.name for d in db.session.scalars(select(Department))}
    return render_template("documents/library_document.html", doc=doc, versions=doc.versions.all(),
                           stats=svc.ack_stats(doc), version_form=DocumentVersionForm(), depts=depts)


@bp.post("/documents/library/<int:did>/version")
@permission_required("documents.manage")
def add_version(did):
    doc = get_scoped_or_404(Document, did)
    form = DocumentVersionForm(CombinedMultiDict((request.files, request.form)))
    if form.validate_on_submit():
        try:
            v = svc.add_version(current_user, doc, form.file.data, form.notes.data, form.effective_date.data)
            flash(f"Version {v.number} published." + (" Everyone in the audience must acknowledge it again."
                                                       if doc.requires_acknowledgement else ""), "success")
        except svc.DocumentsError as e:
            db.session.rollback()
            flash(str(e), "danger")
    else:
        _form_errors(form)
    return redirect(url_for("documents.library_document", did=doc.id))


@bp.post("/documents/library/<int:did>/<any(archive, restore):op>")
@permission_required("documents.manage")
def document_status(did, op):
    _csrf()
    doc = get_scoped_or_404(Document, did)
    svc.set_status(current_user, doc, "archived" if op == "archive" else "active")
    flash("Document archived — employees no longer see it." if op == "archive" else "Document restored.", "success")
    return redirect(url_for("documents.library_document", did=doc.id))


@bp.post("/documents/library/<int:did>/remind")
@permission_required("documents.manage")
def remind_acknowledgements(did):
    _csrf()
    doc = get_scoped_or_404(Document, did)
    try:
        n = svc.remind_acknowledgements(current_user, doc)
        flash(f"Reminder sent to {n} employee{'s' if n != 1 else ''}." if n else
              "Everyone still pending was already reminded today.", "success" if n else "info")
    except svc.DocumentsError as e:
        flash(str(e), "danger")
    return redirect(url_for("documents.library_document", did=doc.id))


@bp.get("/documents/library/<int:did>/versions/<int:vid>/file")
@org_required
def version_file(did, vid):
    doc = get_scoped_or_404(Document, did)
    v = next((x for x in doc.versions if x.id == vid), None)
    if v is None:
        abort(404)
    if not current_user.has_permission("documents.manage"):
        # employees: only the current version of a document shown to them
        if v.id != doc.current_version_id or not svc.visible_to(svc.employee_of(current_user), doc):
            abort(404)
    return send_stored(v.file, request.args.get("inline") == "1")


# ================================================================ letter templates
@bp.get("/documents/templates")
@permission_required("documents.manage")
def templates():
    items = db.session.scalars(select(LetterTemplate).order_by(LetterTemplate.active.desc(),
                                                               LetterTemplate.name)).all()
    return render_template("documents/templates.html", items=items, standard=svc.STANDARD_TEMPLATES)


@bp.post("/documents/templates/standard")
@permission_required("documents.manage")
def install_templates():
    _csrf()
    n = svc.install_standard_templates(current_user, _org())
    flash(f"{n} standard template{'s' if n != 1 else ''} added." if n else "The standard templates are already "
                                                                           "installed.", "success" if n else "info")
    return redirect(url_for("documents.templates"))


def _template_form(t=None):
    form = LetterTemplateForm(obj=t)
    if form.validate_on_submit():
        new = t is None
        try:
            t = svc.save_template(current_user, t or LetterTemplate(organization_id=_org().id), {
                f: getattr(form, f).data for f in ("name", "kind", "subject", "body", "signatory_name",
                                                   "signatory_title", "requires_signature", "share_with_employee")},
                new=new)
            flash("Template saved.", "success")
            return redirect(url_for("documents.templates"))
        except svc.DocumentsError as e:
            db.session.rollback()
            _err(form, e)
    return render_template("documents/template_form.html", form=form, t=t, fields=svc.FIELDS)


@bp.route("/documents/templates/new", methods=["GET", "POST"])
@permission_required("documents.manage")
def new_template():
    return _template_form()


@bp.route("/documents/templates/<int:tid>/edit", methods=["GET", "POST"])
@permission_required("documents.manage")
def edit_template(tid):
    return _template_form(get_scoped_or_404(LetterTemplate, tid))


@bp.post("/documents/templates/<int:tid>/<any(archive, restore):op>")
@permission_required("documents.manage")
def template_status(tid, op):
    _csrf()
    t = get_scoped_or_404(LetterTemplate, tid)
    t.active = op == "restore"
    db.session.commit()
    flash("Template archived." if op == "archive" else "Template restored.", "success")
    return redirect(url_for("documents.templates"))


# ================================================================ letters
@bp.get("/documents/letters")
@permission_required("documents.manage")
def letters():
    q = (request.args.get("q") or "").strip().lower()
    rows = db.session.scalars(select(GeneratedLetter).order_by(GeneratedLetter.issued_at.desc()).limit(500)).all()
    if q:
        rows = [r for r in rows if q in r.reference.lower() or q in r.employee.full_name.lower()
                or q in r.subject.lower()]
    return render_template("documents/letters.html", rows=rows, q=q)


@bp.route("/documents/letters/new", methods=["GET", "POST"])
@permission_required("documents.manage")
def new_letter():
    tpls = db.session.scalars(select(LetterTemplate).where(LetterTemplate.active.is_(True))
                              .order_by(LetterTemplate.name)).all()
    emps = _employees()
    tid = request.values.get("template_id", type=int)
    eid = request.values.get("employee_id", type=int)
    t = next((x for x in tpls if x.id == tid), None)
    e = next((x for x in emps if x.id == eid), None)
    ctx = {"tpls": tpls, "emps": emps, "t": t, "e": e, "preview": None, "warnings": [], "custom_names": [],
           "fields": svc.FIELDS}
    if t is None or e is None:
        return render_template("documents/letter_new.html", **ctx)
    subject = request.form.get("subject", t.subject)
    body = request.form.get("body", t.body).replace("\r\n", "\n")
    _, custom_names, _ = svc.template_fields(body, subject)
    custom = {k: request.form.get(f"custom-{k}", "") for k in custom_names}
    ctx.update(subject=subject, body=body, custom_names=custom_names, custom=custom,
               signatory_name=request.form.get("signatory_name", t.signatory_name or current_user.full_name),
               signatory_title=request.form.get("signatory_title", t.signatory_title or "Human Resources"),
               share=(request.form.get("share") == "y") if request.method == "POST" else t.share_with_employee,
               ask_sign=(request.form.get("ask_sign") == "y") if request.method == "POST" else t.requires_signature)
    if request.method == "POST":
        _csrf()
        try:
            if request.form.get("action") == "issue":
                letter = svc.issue_letter(current_user, _org(), t, e, custom, subject=subject, body=body,
                                          signatory_name=ctx["signatory_name"], signatory_title=ctx["signatory_title"],
                                          share=ctx["share"])
                flash(f"Letter {letter.reference} issued.", "success")
                if ctx["ask_sign"]:
                    try:
                        svc.request_signature(current_user, _org(), employee=e, letter=letter)
                        flash(f"{e.full_name} has been asked to sign it.", "success")
                    except svc.DocumentsError as ex:
                        db.session.rollback()
                        flash(f"The letter was issued, but no signature request was sent: {ex}", "warning")
                return redirect(url_for("documents.letter", lid=letter.id))
            ctx["preview_subject"], ctx["preview"], ctx["warnings"] = svc.preview(
                current_user, _org(), t, e, custom, subject=subject, body=body)
        except svc.DocumentsError as ex:
            db.session.rollback()
            flash(str(ex), "danger")
    else:
        try:
            ctx["preview_subject"], ctx["preview"], ctx["warnings"] = svc.preview(current_user, _org(), t, e, custom)
        except svc.DocumentsError as ex:
            flash(str(ex), "danger")
    return render_template("documents/letter_new.html", **ctx)


def _letter_ctx(letter, own=False):
    sig = svc.signature_for_letter(letter)
    reqs = letter.signature_requests.order_by(SignatureRequest.requested_at.desc()).all()
    return {"l": letter, "d": letter.content, "sig": sig, "reqs": reqs, "own": own,
            "intact": svc.verify_letter(letter)}


@bp.get("/documents/letters/<int:lid>")
@permission_required("documents.manage")
def letter(lid):
    letter = get_scoped_or_404(GeneratedLetter, lid)
    form = SignatureRequestForm()
    form.provider.choices = [(p.key, p.label + ("" if p.available() else " — not connected"))
                             for p in esign.providers()]
    return render_template("documents/letter.html", form=form, providers=esign.providers(), **_letter_ctx(letter))


@bp.post("/documents/letters/<int:lid>/void")
@permission_required("documents.manage")
def void_letter(lid):
    _csrf()
    letter = get_scoped_or_404(GeneratedLetter, lid)
    try:
        svc.void_letter(current_user, letter, request.form.get("reason"))
        flash("Letter voided.", "success")
    except svc.DocumentsError as e:
        flash(str(e), "danger")
    return redirect(url_for("documents.letter", lid=letter.id))


def _signature_request_post(employee, *, letter=None, employee_document=None):
    form = SignatureRequestForm()
    form.provider.choices = [(p.key, p.label) for p in esign.providers()]
    if not form.validate_on_submit():
        _form_errors(form)
        return None
    try:
        req = svc.request_signature(current_user, _org(), employee=employee, letter=letter,
                                    employee_document=employee_document, message=form.message.data,
                                    days=form.days.data or svc.SIGN_DAYS_DEFAULT, provider=form.provider.data)
        flash(f"Signature requested from {employee.full_name}.", "success")
        return req
    except svc.DocumentsError as e:
        db.session.rollback()
        flash(str(e), "danger")
        return None


@bp.post("/documents/letters/<int:lid>/request-signature")
@permission_required("documents.manage")
def letter_request_signature(lid):
    letter = get_scoped_or_404(GeneratedLetter, lid)
    _signature_request_post(letter.employee, letter=letter)
    return redirect(url_for("documents.letter", lid=letter.id))


@bp.post("/documents/employee-documents/<int:doc_id>/request-signature")
@permission_required("documents.manage")
def employee_document_request_signature(doc_id):
    d = get_scoped_or_404(EmployeeDocument, doc_id)
    req = _signature_request_post(d.employee, employee_document=d)
    if req is not None:
        return redirect(url_for("documents.signature", sid=req.id))
    return redirect(url_for("employees.show", employee_id=d.employee_id, tab="documents"))


# ================================================================ signatures (HR)
@bp.get("/documents/signatures")
@permission_required("documents.manage")
def signatures():
    status = request.args.get("status", "pending")
    rows = db.session.scalars(select(SignatureRequest).order_by(SignatureRequest.requested_at.desc())
                              .limit(500)).all()
    if status != "all":
        rows = [r for r in rows if r.effective_status == status]
    return render_template("documents/signatures.html", rows=rows, status=status)


@bp.get("/documents/signatures/<int:sid>")
@permission_required("documents.manage")
def signature(sid):
    req = get_scoped_or_404(SignatureRequest, sid)
    check = svc.verify_request(req) if request.args.get("verify") else None
    return render_template("documents/signature.html", r=req, check=check, provider=esign.get(req.provider))


@bp.post("/documents/signatures/<int:sid>/cancel")
@permission_required("documents.manage")
def cancel_signature(sid):
    _csrf()
    req = get_scoped_or_404(SignatureRequest, sid)
    try:
        svc.cancel_request(current_user, req, request.form.get("reason"))
        flash("Request cancelled.", "success")
    except svc.DocumentsError as e:
        flash(str(e), "danger")
    return redirect(url_for("documents.signature", sid=req.id))


# ================================================================ self-service
def _me():
    emp = svc.employee_of(current_user)
    if emp is None:
        abort(404)
    return emp


@bp.get("/me/library")
@permission_required("documents.self")
def my_library():
    emp = svc.employee_of(current_user)
    if emp is None:
        return render_template("ess/not_linked.html")
    docs = svc.library_for(emp)
    acks = {d.id: svc.acknowledged(emp, d.current_version) for d in docs}
    todo = sum(1 for d in docs if d.requires_acknowledgement and acks[d.id] is None)
    return render_template("documents/my_library.html", docs=docs, acks=acks, todo=todo)


@bp.get("/me/library/<int:did>")
@permission_required("documents.self")
def my_document(did):
    emp = _me()
    doc = get_scoped_or_404(Document, did)
    if not svc.visible_to(emp, doc):
        abort(404)
    return render_template("documents/my_document.html", doc=doc, ack=svc.acknowledged(emp, doc.current_version))


@bp.post("/me/library/<int:did>/acknowledge")
@permission_required("documents.self")
def my_acknowledge(did):
    _csrf()
    doc = get_scoped_or_404(Document, did)
    try:
        svc.acknowledge(current_user, doc)
        flash("Thank you — your acknowledgement has been recorded.", "success")
    except svc.DocumentsError as e:
        flash(str(e), "danger")
    return redirect(url_for("documents.my_document", did=doc.id))


@bp.get("/me/letters")
@permission_required("documents.self")
def my_letters():
    emp = svc.employee_of(current_user)
    if emp is None:
        return render_template("ess/not_linked.html")
    rows = db.session.scalars(select(GeneratedLetter).where(GeneratedLetter.employee_id == emp.id,
                                                            GeneratedLetter.shared_with_employee.is_(True))
                              .order_by(GeneratedLetter.issued_at.desc())).all()
    reqs = [r for r in svc.my_signature_requests(emp)]
    return render_template("documents/my_letters.html", rows=rows, reqs=reqs)


@bp.get("/me/letters/<int:lid>")
@permission_required("documents.self")
def my_letter(lid):
    emp = _me()
    letter = get_scoped_or_404(GeneratedLetter, lid)
    pending = next((r for r in letter.signature_requests if r.effective_status == "pending"), None)
    if letter.employee_id != emp.id or not (letter.shared_with_employee or pending):
        abort(404)
    return render_template("documents/letter.html", form=None, providers=[], pending=pending,
                           **_letter_ctx(letter, own=True))


def _my_request(sid):
    req = get_scoped_or_404(SignatureRequest, sid)
    if req.employee.user_id != current_user.id:
        abort(404)
    return req


@bp.get("/me/sign/<int:sid>")
@permission_required("documents.self")
def my_sign(sid):
    req = _my_request(sid)
    svc.mark_viewed(current_user, req)
    form = SignForm()
    return render_template("documents/sign.html", r=req, form=form)


@bp.post("/me/sign/<int:sid>")
@permission_required("documents.self")
def my_sign_post(sid):
    req = _my_request(sid)
    form = SignForm()
    if form.validate_on_submit():
        try:
            svc.sign(current_user, req, typed_name=form.typed_name.data, password=form.password.data,
                     agree=form.agree.data, ip=request.remote_addr, user_agent=request.headers.get("User-Agent"))
            flash("Signed. A certificate of completion has been recorded.", "success")
            return redirect(url_for("documents.my_sign", sid=req.id))
        except svc.DocumentsError as e:
            db.session.rollback()
            _err(form, e)
    form.password.data = ""
    return render_template("documents/sign.html", r=req, form=form), 200


@bp.post("/me/sign/<int:sid>/decline")
@permission_required("documents.self")
def my_decline(sid):
    _csrf()
    req = _my_request(sid)
    try:
        svc.decline(current_user, req, request.form.get("reason"))
        flash("You have declined to sign. HR has been told.", "success")
    except svc.DocumentsError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(url_for("documents.my_sign", sid=req.id))


@bp.get("/me/sign/<int:sid>/document")
@permission_required("documents.self")
def my_sign_document(sid):
    req = _my_request(sid)
    if req.employee_document is None:
        abort(404)
    return send_stored(req.employee_document.file, True)


# ================================================================ CLI: daily reminders
@bp.cli.command("send-reminders")
def send_reminders_cli():
    """Send expiry and signature reminders for every active organization (run daily, e.g. Render cron)."""
    from app.models import Organization
    from app.tenancy import clear_tenant, set_tenant
    orgs = db.session.scalars(select(Organization).execution_options(skip_tenant_filter=True)).all()
    total = 0
    for org in orgs:
        if org.is_suspended or not svc.plan_allows(org):
            continue
        set_tenant(org.id)
        try:
            r = svc.send_reminders(org)
            total += r["items"]
            print(f"{org.slug}: {r['items']} item(s) reminded, {r['employees']} employee notice(s)")
        finally:
            clear_tenant()
    print(f"Done. {total} item(s) reminded.")
