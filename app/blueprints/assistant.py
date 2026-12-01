"""AI HR assistant (Stage 15) at /app/assistant."""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import select

from app.extensions import db
from app.forms import AISettingsForm, AskForm, DraftForm, EmptyForm
from app.models import AIConversation, AIMessage, Document
from app.security.decorators import org_required, permission_required
from app.services import assistant as svc
from app.services.ai_provider import AIUnavailable, get_provider
from app.tenancy import get_scoped_or_404

bp = Blueprint("assistant", __name__, url_prefix="/app/assistant")


@bp.app_context_processor
def _ctx():
    def assistant_available():
        if not current_user.is_authenticated or current_user.organization_id is None:
            return False
        return svc.can_use(current_user)

    def assistant_can_draft():
        if not current_user.is_authenticated or current_user.organization_id is None:
            return False
        return svc.can_draft(current_user)
    return {"assistant_available": assistant_available, "assistant_can_draft": assistant_can_draft}


@bp.before_request
def _gate():
    if not current_user.is_authenticated or current_user.organization_id is None:
        return None
    if not svc.plan_allows(current_user.organization):
        return render_template("assistant/upgrade.html"), 402
    if request.endpoint in ("assistant.settings", "assistant.reindex"):
        return None
    if not svc.enabled(current_user.organization):
        return render_template("assistant/off.html"), 403
    return None


def _csrf():
    if not EmptyForm().validate_on_submit():
        abort(400)


def _my_conversation(cid, kind=None):
    conv = get_scoped_or_404(AIConversation, cid)
    if conv.user_id != current_user.id or (kind and conv.kind != kind):
        abort(404)
    return conv


def _usage_ctx():
    org = current_user.organization
    return {"used": svc.used_this_month(), "allowance": svc.allowance(org), "generates": svc.provider_generates()}


@bp.get("/")
@org_required
def index():
    if not svc.can_use(current_user):
        abort(403)
    return render_template("assistant/chat.html", conv=None, messages=[], form=AskForm(),
                           history=svc.conversations(current_user, "qa"), **_usage_ctx())


@bp.get("/c/<int:cid>")
@org_required
def conversation(cid):
    if not svc.can_use(current_user):
        abort(403)
    conv = _my_conversation(cid, "qa")
    return render_template("assistant/chat.html", conv=conv, messages=conv.messages.all(), form=AskForm(),
                           history=svc.conversations(current_user, "qa"), **_usage_ctx())


@bp.post("/ask")
@org_required
def ask():
    if not svc.can_use(current_user):
        abort(403)
    form = AskForm()
    conv = None
    if request.form.get("conversation_id"):
        conv = _my_conversation(int(request.form["conversation_id"]), "qa")
    if not form.validate_on_submit():
        flash("Type a question (up to 1,000 characters).", "danger")
        return redirect(url_for("assistant.conversation", cid=conv.id) if conv else url_for("assistant.index"))
    try:
        conv, reply = svc.ask(current_user, form.question.data, conv)
    except svc.AssistantError as e:
        db.session.rollback()
        flash(str(e), "danger")
        return redirect(url_for("assistant.conversation", cid=conv.id) if conv else url_for("assistant.index"))
    return redirect(url_for("assistant.conversation", cid=conv.id) + f"#m{reply.id}")


@bp.post("/messages/<int:mid>/feedback/<any(up, down):value>")
@org_required
def feedback(mid, value):
    _csrf()
    msg = get_scoped_or_404(AIMessage, mid)
    try:
        svc.feedback(current_user, msg, 1 if value == "up" else -1)
    except svc.AssistantError:
        abort(404)
    return redirect(url_for("assistant.conversation", cid=msg.conversation_id) + f"#m{msg.id}")


@bp.post("/c/<int:cid>/delete")
@org_required
def delete(cid):
    _csrf()
    conv = _my_conversation(cid)
    kind = conv.kind
    svc.delete_conversation(current_user, conv)
    flash("Conversation deleted.", "success")
    return redirect(url_for("assistant.draft") if kind == "draft" else url_for("assistant.index"))


@bp.route("/draft", methods=["GET", "POST"])
@org_required
def draft():
    if not svc.can_draft(current_user):
        abort(403)
    form = DraftForm()
    if request.method == "GET" and request.args.get("kind"):
        form.kind.data = request.args["kind"]
    result = warnings = None
    if form.validate_on_submit():
        try:
            _, result, warnings = svc.draft(current_user, form.kind.data, form.brief.data, form.tone.data)
        except (svc.AssistantError, AIUnavailable) as e:
            db.session.rollback()
            flash(str(e), "danger")
    elif request.args.get("c"):
        conv = _my_conversation(int(request.args["c"]), "draft")
        msgs = conv.messages.all()
        if len(msgs) >= 2:
            result = msgs[1]
            form.brief.data = msgs[0].content
            if isinstance(result.citations, dict):
                form.kind.data = result.citations.get("kind", form.kind.data)
                form.tone.data = result.citations.get("tone", form.tone.data)
    return render_template("assistant/draft.html", form=form, result=result, warnings=warnings or [],
                           history=svc.conversations(current_user, "draft", limit=12), **_usage_ctx())


@bp.post("/documents/<int:did>/summary")
@org_required
def summarize(did):
    _csrf()
    doc = get_scoped_or_404(Document, did)
    try:
        _, cached = svc.summarize(current_user, doc)
        flash("Summary ready." if not cached else "Here's the summary.", "success")
    except (svc.AssistantError, AIUnavailable) as e:
        db.session.rollback()
        flash(str(e), "danger")
    if current_user.has_permission("documents.manage") and request.form.get("from") == "hr":
        return redirect(url_for("documents.library_document", did=doc.id) + "#summary")
    return redirect(url_for("documents.my_document", did=doc.id) + "#summary")


@bp.route("/settings", methods=["GET", "POST"])
@permission_required("ai.manage")
def settings():
    org = current_user.organization
    s = svc.get_settings(org)
    form = AISettingsForm(obj=s if request.method == "GET" else None)
    if request.method == "GET":
        form.monthly_limit.data = "" if s.monthly_limit is None else str(s.monthly_limit)
        form.history_days.data = str(s.history_days)
    if form.validate_on_submit():
        try:
            svc.save_settings(current_user, org, enabled_flag=form.enabled.data,
                              employees_enabled=form.employees_enabled.data, monthly_limit=form.monthly_limit.data,
                              history_days=form.history_days.data, acknowledge=form.acknowledge.data)
            flash("Assistant settings saved.", "success")
            return redirect(url_for("assistant.settings"))
        except svc.AssistantError as e:
            db.session.rollback()
            f = getattr(form, e.field, None) if e.field else None
            if f is not None:
                f.errors = list(f.errors) + [str(e)]
            else:
                flash(str(e), "danger")
    provider = get_provider()
    return render_template("assistant/settings.html", form=form, s=s, provider=provider,
                           model=provider.model if hasattr(provider, "model") else None,
                           report=svc.usage_report(), index=svc.index_status(),
                           plan_allowance=svc.PLAN_ALLOWANCE.get(org.plan, 0), daily=svc.USER_DAILY_LIMIT,
                           **_usage_ctx())


@bp.post("/settings/reindex")
@permission_required("ai.manage")
def reindex():
    _csrf()
    counts = svc.reindex_all()
    flash(f"Re-read {sum(counts.values())} document(s): {counts.get('ok', 0)} searchable"
          + (f", {sum(v for k, v in counts.items() if k != 'ok')} not readable" if len(counts) > 1 or 'ok' not in counts
             else "") + ".", "success")
    return redirect(url_for("assistant.settings") + "#index")


# ================================================================ CLI
@bp.cli.command("purge-history")
def purge_history_cli():
    """Delete assistant conversations older than each organization's retention period (run daily)."""
    from app.models import Organization
    from app.tenancy import clear_tenant, set_tenant
    total = 0
    for org in db.session.scalars(select(Organization).execution_options(skip_tenant_filter=True)).all():
        set_tenant(org.id)
        try:
            n = svc.purge_history(org)
            total += n
            if n:
                print(f"{org.slug}: {n} conversation(s) deleted")
        finally:
            clear_tenant()
    print(f"Done. {total} conversation(s) deleted.")


@bp.cli.command("reindex")
def reindex_cli():
    """Re-extract searchable text from every current library document (e.g. after an upgrade)."""
    from app.models import Organization
    from app.tenancy import clear_tenant, set_tenant
    for org in db.session.scalars(select(Organization).execution_options(skip_tenant_filter=True)).all():
        set_tenant(org.id)
        try:
            counts = svc.reindex_all()
            print(f"{org.slug}: {dict(counts)}")
        finally:
            clear_tenant()
