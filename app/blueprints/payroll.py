"""Payroll routes (Stage 8). Calculation lives in app.payroll.engine, workflow in app.services.payroll."""
from datetime import date

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.forms import (EmptyForm, EndPayItemForm, PayComponentForm, PayItemForm, PayrollImportForm,
                       PayrollInputForm, PayrollNoteForm, PayrollRunForm, PayrollSettingsForm, TaxSettingsForm, _opt)
from app.models import Employee, EmployeePayItem, PayComponent, PayrollInput, PayrollLine, PayrollRun
from app.payroll.rules import NoRuleSet, rule_set_for, rule_sets_for
from app.security.decorators import org_required, permission_required
from app.services import audit
from app.services import employees as emp_svc
from app.services import payroll as svc
from app.services.attendance import local_now
from app.tenancy import get_scoped_or_404

bp = Blueprint("payroll", __name__, url_prefix="/app/payroll")

RUN_TONES = {"draft": "neutral", "submitted": "warning", "approved": "success", "reversed": "danger"}
RUN_LABELS = {"draft": "Draft", "submitted": "Awaiting approval", "approved": "Approved", "reversed": "Reversed"}
LINE_TONES = {"ok": "success", "warning": "warning", "error": "danger"}


@bp.app_context_processor
def _ctx():
    def payroll_enabled():
        org = current_user.organization if current_user.is_authenticated else None
        return bool(org) and svc.plan_allows_payroll(org)
    return {"run_tones": RUN_TONES, "run_labels": RUN_LABELS, "line_tones": LINE_TONES, "money": svc.fmt,
            "payroll_enabled": payroll_enabled}


@bp.before_request
def _plan_gate():
    if not current_user.is_authenticated or current_user.organization_id is None:
        return None
    org = current_user.organization
    if org is not None and not svc.plan_allows_payroll(org):
        return render_template("payroll/upgrade.html"), 402
    return None


def _org():
    return current_user.organization


def _today():
    return local_now(_org()).date()


def _err(form, e):
    f = getattr(form, e.field, None) if (form is not None and e.field) else None
    if f is not None:
        f.errors = list(f.errors) + [str(e)]
    else:
        flash(str(e), "danger")


def _csrf():
    if not EmptyForm().validate_on_submit():
        abort(400)


def _run(run_id):
    return get_scoped_or_404(PayrollRun, run_id)


# ---------------------------------------------------------------- overview & runs
@bp.route("/", methods=["GET", "POST"])
@permission_required("payroll.view")
def index():
    org, today = _org(), _today()
    form = PayrollRunForm()
    if request.method == "GET":
        form.month.data, form.year.data = str(today.month), today.year
    if request.method == "POST":
        if not current_user.has_permission("payroll.process"):
            abort(403)
        if form.validate_on_submit():
            try:
                run = svc.create_run(current_user, org, form.year.data, int(form.month.data), form.pay_date.data,
                                     form.notes.data)
                flash(f"Payroll run for {run.label} created. Review inputs, then calculate.", "success")
                return redirect(url_for("payroll.run", run_id=run.id))
            except svc.PayrollError as e:
                _err(form, e)
    try:
        current_rules = rule_set_for(org.country_code, today)
    except NoRuleSet:
        current_rules = None
    emps = db.session.scalars(select(Employee).where(Employee.employment_status.in_(("active", "probation",
                                                                                     "suspended")))).all()
    setup = {
        "components": bool(svc.components()),
        "no_salary": sum(1 for e in emps if not e.basic_salary),
        "no_account": sum(1 for e in emps if (e.payment_method == "bank" and not e.bank_account_number) or
                          (e.payment_method == "mobile_money" and not e.mobile_money_number)),
        "employees": len(emps),
    }
    return render_template("payroll/index.html", runs=svc.runs(), form=form, rules=current_rules, setup=setup)


@bp.get("/runs/<int:run_id>")
@permission_required("payroll.view")
def run(run_id):
    r = _run(run_id)
    org = _org()
    can_approve, why = svc.can_approve(current_user, r, org)
    q = (request.args.get("q") or "").strip().lower()
    show = request.args.get("show") or ""
    lines = r.lines
    if q:
        lines = [l for l in lines if q in l.employee_name.lower() or q in l.employee_number.lower()]
    if show in ("warning", "error"):
        lines = [l for l in lines if l.status == show]
    counts = {k: sum(1 for l in r.lines if l.status == k) for k in ("ok", "warning", "error")}
    return render_template("payroll/run.html", run=r, lines=lines, counts=counts, q=q, show=show,
                           can_approve=can_approve, approve_blocked=why, note_form=PayrollNoteForm(),
                           reports=svc.REPORTS)


def _run_action(run_id, fn, ok_message, perm="payroll.process"):
    if not current_user.has_permission(perm):
        abort(403)
    _csrf()
    r = _run(run_id)
    try:
        fn(r)
        if ok_message:
            flash(ok_message(r) if callable(ok_message) else ok_message, "success")
    except (svc.PayrollError, NoRuleSet) as e:
        flash(str(e), "danger")
    return redirect(url_for("payroll.run", run_id=run_id))


@bp.post("/runs/<int:run_id>/calculate")
@org_required
def calculate(run_id):
    return _run_action(run_id, lambda r: svc.calculate(current_user, r, _org()),
                       lambda r: f"Calculated {r.employee_count} payslip(s) with rule set {r.rule_set_code}.")


@bp.post("/runs/<int:run_id>/import-overtime")
@org_required
def import_overtime(run_id):
    def go(r):
        n, skipped = svc.import_overtime(current_user, r, _org())
        flash(f"Imported overtime for {n} employee(s) from attendance." if n else
              "No overtime was recorded in attendance for this month.", "success" if n else "info")
        if skipped:
            flash("No basic salary, so overtime could not be priced: " + ", ".join(skipped[:5]), "warning")
    return _run_action(run_id, go, None)


@bp.post("/runs/<int:run_id>/submit")
@org_required
def submit(run_id):
    return _run_action(run_id, lambda r: svc.submit(current_user, r, _org()), "Submitted for approval.")


@bp.post("/runs/<int:run_id>/approve")
@org_required
def approve(run_id):
    return _run_action(run_id, lambda r: svc.approve(current_user, r, _org()),
                       "Payroll approved and locked. Payslips are now available to employees.", "payroll.approve")


@bp.post("/runs/<int:run_id>/return")
@permission_required("payroll.approve")
def return_run(run_id):
    r = _run(run_id)
    form = PayrollNoteForm()
    if not form.validate_on_submit():
        flash("Say what needs to change.", "danger")
    else:
        try:
            svc.return_to_draft(current_user, r, form.note.data)
            flash("Returned to draft.", "success")
        except svc.PayrollError as e:
            flash(str(e), "danger")
    return redirect(url_for("payroll.run", run_id=run_id))


@bp.post("/runs/<int:run_id>/reverse")
@permission_required("payroll.approve")
def reverse(run_id):
    r = _run(run_id)
    form = PayrollNoteForm()
    if not form.validate_on_submit():
        flash("Give a reason for the reversal.", "danger")
    else:
        try:
            svc.reverse(current_user, r, form.note.data)
            flash(f"{r.label} reversed. Payslips are withdrawn; you can now create a new run for the month.",
                  "success")
        except svc.PayrollError as e:
            flash(str(e), "danger")
    return redirect(url_for("payroll.run", run_id=run_id))


@bp.post("/runs/<int:run_id>/delete")
@permission_required("payroll.process")
def delete_run(run_id):
    _csrf()
    r = _run(run_id)
    try:
        label = r.label
        svc.delete_run(current_user, r)
        flash(f"Draft payroll for {label} deleted.", "success")
        return redirect(url_for("payroll.index"))
    except svc.PayrollError as e:
        flash(str(e), "danger")
        return redirect(url_for("payroll.run", run_id=run_id))


# ---------------------------------------------------------------- inputs
@bp.route("/runs/<int:run_id>/inputs", methods=["GET", "POST"])
@permission_required("payroll.process")
def inputs(run_id):
    r = _run(run_id)
    emps = svc.employees_for_run(r)
    comps = [c for c in svc.components() if c.calc == "fixed" or c.special]
    form = PayrollInputForm()
    form.employee_id.choices = _opt(((e.id, f"{e.full_name} · {e.employee_number}") for e in emps))
    form.component_id.choices = _opt(((c.id, f"{c.name} ({c.kind_label.split(' (')[0].split(' —')[0]})")
                                      for c in comps))
    if form.validate_on_submit():
        e = next((x for x in emps if str(x.id) == form.employee_id.data), None)
        c = next((x for x in comps if str(x.id) == form.component_id.data), None)
        if e is None or c is None:
            abort(404)
        try:
            svc.add_input(current_user, r, e, c, form.amount.data, form.note.data)
            db.session.commit()
            flash(f"{c.name} added for {e.full_name}. Recalculate to update payslips.", "success")
            return redirect(url_for("payroll.inputs", run_id=run_id))
        except svc.PayrollError as ex:
            db.session.rollback()
            _err(form, ex)
    return render_template("payroll/inputs.html", run=r, form=form, import_form=PayrollImportForm(),
                           has_components=bool(comps))


@bp.post("/runs/<int:run_id>/inputs/<int:input_id>/delete")
@permission_required("payroll.process")
def delete_input(run_id, input_id):
    _csrf()
    r = _run(run_id)
    item = get_scoped_or_404(PayrollInput, input_id)
    if item.run_id != r.id:
        abort(404)
    try:
        svc.delete_input(current_user, r, item)
        flash("Input removed.", "success")
    except svc.PayrollError as e:
        flash(str(e), "danger")
    return redirect(url_for("payroll.inputs", run_id=run_id))


@bp.post("/runs/<int:run_id>/inputs/import")
@permission_required("payroll.process")
def import_inputs(run_id):
    r = _run(run_id)
    form = PayrollImportForm()
    if not form.validate_on_submit():
        flash(next(iter(form.file.errors), "Choose a CSV file."), "danger")
        return redirect(url_for("payroll.inputs", run_id=run_id))
    raw = form.file.data.read(2_000_001)
    if len(raw) > 2_000_000:
        flash("The file is too large (2 MB maximum).", "danger")
        return redirect(url_for("payroll.inputs", run_id=run_id))
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    try:
        n = svc.import_inputs_csv(current_user, r, text)
        flash(f"Imported {n} input(s). Recalculate to update payslips.", "success")
    except svc.PayrollError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(url_for("payroll.inputs", run_id=run_id))


@bp.get("/inputs-template.csv")
@permission_required("payroll.process")
def inputs_template():
    body = "employee_number,component_code,amount,note\nEMP-0001,BONUS,500.00,Q4 bonus\nEMP-0002,LOAN,250.00,\n"
    return Response(body, mimetype="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="payroll-inputs-template.csv"'})


# ---------------------------------------------------------------- reports & payslips
@bp.get("/runs/<int:run_id>/reports/<kind>.csv")
@permission_required("reports.payroll")
def report(run_id, kind):
    r = _run(run_id)
    if kind not in svc.REPORTS:
        abort(404)
    if not r.is_calculated:
        abort(404)
    body = svc.report_csv(r, kind)
    slug = _org().slug
    return Response(body, mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{slug}-{kind}-{r.year}-{r.month:02d}.csv"',
        "Cache-Control": "no-store"})


@bp.get("/payslips/<int:line_id>")
@org_required
def payslip(line_id):
    line = get_scoped_or_404(PayrollLine, line_id)
    if not svc.can_view_line(current_user, line):
        abort(404)
    if line.employee.user_id == current_user.id or request.args.get("print"):
        audit.record("payroll.payslip_viewed", target=line.run, target_label=line.run.label,
                     details={"employee": line.employee_number}, commit=True)
    return render_template("payroll/payslip.html", line=line, run=line.run, ytd=svc.ytd(line),
                           settings=svc.settings_for(_org()), printing=bool(request.args.get("print")))


@bp.get("/payslips/<int:line_id>.pdf")
@org_required
def payslip_pdf(line_id):
    """Stage 19: the payslip as a PDF, password-protected by the organization's rule."""
    line = get_scoped_or_404(PayrollLine, line_id)
    if not svc.can_view_line(current_user, line) or line.status == "error":
        abort(404)
    data, name = svc.payslip_file(line, _org())
    audit.record("payroll.payslip_downloaded", target=line.run, target_label=line.run.label,
                 details={"employee": line.employee_number}, commit=True)
    return Response(data, mimetype="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@bp.get("/me")
@permission_required("payroll.self")
def me():
    emp = emp_svc.current_employee_for(current_user)
    return render_template("payroll/me.html", employee=emp, slips=svc.payslips_for(emp) if emp else [])


# ---------------------------------------------------------------- components
@bp.get("/components")
@permission_required("payroll.process")
def components():
    return render_template("payroll/components.html", components=svc.components(active_only=False))


@bp.post("/components/load-defaults")
@permission_required("payroll.process")
def load_components():
    _csrf()
    n = svc.load_default_components(current_user)
    flash(f"{n} pay component(s) added. Rename or archive any you don't use." if n else
          "The default components are already set up.", "success" if n else "info")
    return redirect(url_for("payroll.components"))


def _component_form(c=None):
    form = PayComponentForm(obj=c)
    if request.method == "GET" and c is not None:
        form.special.data = c.special or ""
    if form.validate_on_submit():
        new = c is None
        c = c or PayComponent()
        form.populate_obj(c)
        c.code = c.code.upper()
        c.special = form.special.data or None
        try:
            svc.validate_component(c)
            if new:
                db.session.add(c)
            db.session.flush()
            audit.record("payroll.component_saved", target=c, target_label=c.name, details={"new": new})
            db.session.commit()
            flash(f"{c.name} saved.", "success")
            return redirect(url_for("payroll.components"))
        except svc.PayrollError as e:
            db.session.rollback()
            _err(form, e)
        except IntegrityError:
            db.session.rollback()
            form.code.errors = list(form.code.errors) + ["That code is already used."]
    return render_template("payroll/component_form.html", form=form, component=c)


@bp.route("/components/new", methods=["GET", "POST"])
@permission_required("payroll.process")
def new_component():
    return _component_form()


@bp.route("/components/<int:cid>/edit", methods=["GET", "POST"])
@permission_required("payroll.process")
def edit_component(cid):
    return _component_form(get_scoped_or_404(PayComponent, cid))


@bp.post("/components/<int:cid>/<any(archive, restore):action>")
@permission_required("payroll.process")
def archive_component(cid, action):
    _csrf()
    c = get_scoped_or_404(PayComponent, cid)
    c.status = "archived" if action == "archive" else "active"
    audit.record(f"payroll.component_{action}d", target=c, target_label=c.name)
    db.session.commit()
    flash(f"{c.name} {'archived' if action == 'archive' else 'restored'}.", "success")
    return redirect(url_for("payroll.components"))


# ---------------------------------------------------------------- people & pay setup
@bp.get("/people")
@permission_required("payroll.process")
def people():
    today = _today()
    emps = db.session.scalars(select(Employee).where(Employee.employment_status.in_(
        ("active", "probation", "suspended"))).order_by(Employee.first_name, Employee.last_name)).all()
    items = {}
    for it in db.session.scalars(select(EmployeePayItem).where(EmployeePayItem.effective_from <= today)):
        if it.effective_to is None or it.effective_to >= today:
            items.setdefault(it.employee_id, []).append(it)
    q = (request.args.get("q") or "").strip().lower()
    if q:
        emps = [e for e in emps if q in e.full_name.lower() or q in e.employee_number.lower()]
    return render_template("payroll/people.html", employees=emps, items=items, q=q)


@bp.route("/people/<int:employee_id>", methods=["GET", "POST"])
@permission_required("payroll.process")
def pay_setup(employee_id):
    emp = get_scoped_or_404(Employee, employee_id)
    org, today = _org(), _today()
    comps = [c for c in svc.components() if not c.special]
    form = PayItemForm(prefix="item")
    form.component_id.choices = _opt(((c.id, c.name + (" (%)" if c.calc == "percent_basic" else ""))
                                      for c in comps))
    tax = TaxSettingsForm(prefix="tax", obj=emp)
    if request.method == "GET":
        form.effective_from.data = today.replace(day=1)
        tax.annual_tax_relief.data = str(emp.annual_tax_relief) if emp.annual_tax_relief is not None else ""
        tax.mobile_money_network.data = emp.mobile_money_network or ""
    if request.method == "POST" and request.form.get("which") == "item" and form.validate_on_submit():
        c = next((x for x in comps if str(x.id) == form.component_id.data), None)
        if c is None:
            abort(404)
        try:
            svc.add_pay_item(current_user, emp, c, form.value.data, form.effective_from.data, form.note.data)
            flash(f"{c.name} added for {emp.full_name}.", "success")
            return redirect(url_for("payroll.pay_setup", employee_id=emp.id))
        except svc.PayrollError as e:
            db.session.rollback()
            _err(form, e)
    if request.method == "POST" and request.form.get("which") == "tax" and tax.validate_on_submit():
        try:
            svc.update_tax_settings(current_user, emp, tax_resident=tax.tax_resident.data,
                                    ssnit_exempt=tax.ssnit_exempt.data,
                                    annual_tax_relief=tax.annual_tax_relief.data,
                                    payment_method=tax.payment_method.data,
                                    mobile_money_network=tax.mobile_money_network.data,
                                    mobile_money_number=tax.mobile_money_number.data)
            flash("Tax and payment settings saved.", "success")
            return redirect(url_for("payroll.pay_setup", employee_id=emp.id))
        except svc.PayrollError as e:
            db.session.rollback()
            _err(tax, e)
    try:
        estimate = svc.preview(emp, org, today) if emp.basic_salary else None
        rules_error = None
    except NoRuleSet as e:
        estimate, rules_error = None, str(e)
    return render_template("payroll/pay_setup.html", employee=emp, form=form, tax=tax,
                           items=svc.pay_items(emp), end_form=EndPayItemForm(), estimate=estimate,
                           rules_error=rules_error, today=today, has_components=bool(comps))


@bp.post("/people/<int:employee_id>/items/<int:item_id>/<any(end, delete):action>")
@permission_required("payroll.process")
def pay_item_action(employee_id, item_id, action):
    emp = get_scoped_or_404(Employee, employee_id)
    item = get_scoped_or_404(EmployeePayItem, item_id)
    if item.employee_id != emp.id:
        abort(404)
    if action == "end":
        form = EndPayItemForm()
        if not form.validate_on_submit():
            flash("Choose an end date.", "danger")
        else:
            try:
                svc.end_pay_item(current_user, item, form.end_date.data)
                flash(f"{item.component.name} ends on {form.end_date.data:%d %b %Y}.", "success")
            except svc.PayrollError as e:
                flash(str(e), "danger")
    else:
        _csrf()
        svc.delete_pay_item(current_user, item)
        flash("Pay item removed.", "success")
    return redirect(url_for("payroll.pay_setup", employee_id=emp.id))


# ---------------------------------------------------------------- settings & rules
@bp.route("/settings", methods=["GET", "POST"])
@permission_required("payroll.process")
def settings():
    s = svc.settings_for(_org())
    form = PayrollSettingsForm(obj=s)
    if form.validate_on_submit():
        form.populate_obj(s)
        audit.record("payroll.settings_updated", details={
            "proration": s.proration_basis, "overtime_multiplier": str(s.overtime_multiplier),
            "deduct_absence": s.deduct_absence, "email_payslips": s.email_payslips,
            "payslip_password": s.payslip_password})
        for r in svc.runs():
            if r.status == "draft":
                r.needs_recalc = True
        db.session.commit()
        flash("Payroll settings saved.", "success")
        return redirect(url_for("payroll.settings"))
    db.session.commit()  # persists a newly created settings row
    return render_template("payroll/settings.html", form=form)


@bp.get("/rules")
@org_required
def rules():
    if not current_user.has_any_permission("payroll.view", "reports.payroll", "payroll.process"):
        abort(403)
    org, today = _org(), _today()
    sets = rule_sets_for(org.country_code)
    try:
        current = rule_set_for(org.country_code, today)
    except NoRuleSet:
        current = None
    return render_template("payroll/rules.html", sets=list(reversed(sets)), current=current, today=today)


@bp.get("/me/tax/<int:year>")
@permission_required("payroll.self")
def tax_summary(year):
    emp = emp_svc.current_employee_for(current_user)
    if emp is None:
        abort(404)
    years = svc.payslip_years(emp)
    lines, totals = svc.annual_summary(emp, year)
    if not lines and year not in years:
        abort(404)
    audit.record("payroll.tax_summary_viewed", details={"year": year}, commit=True)
    return render_template("payroll/tax_summary.html", employee=emp, year=year, years=years, lines=lines,
                           totals=totals, org=_org())
