"""Stage 15: AI HR assistant — permission-filtered retrieval, Q&A, drafting, summaries, limits, retention."""
import html
import io
from datetime import timedelta

import pytest
from sqlalchemy import func

from app.extensions import db
from app.models import (AIConversation, AIMessage, AISettings, AIUsage, AuditLog, Department, Document,
                        DocumentCategory, DocumentChunk, DocumentVersion, Employee, Organization, utcnow)
from app.services import ai_provider
from app.services import assistant as svc
from tests.conftest import add_employee, add_member, member_client


def make_pdf(lines):
    """Minimal valid PDF with a real text layer (Helvetica), one line per entry."""
    esc = lambda s: s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")  # noqa: E731
    ops = ["BT", "/F1 11 Tf", "14 TL", "50 790 Td"] + [f"({esc(ln)}) Tj T*" for ln in lines] + ["ET"]
    stream = "\n".join(ops).encode("latin-1")
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offs)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, x)
    return bytes(out)


LEAVE_POLICY = ["Leave Policy", "1. Annual leave", "Every employee is entitled to 15 working days of annual leave each "
                "year.", "Unused annual leave may be carried over up to 5 days into the next year.", "2. Sick leave",
                "Report sickness to your supervisor before 9 am. A medical certificate is required after two days."]
HR_ONLY = ["Disciplinary sanctions matrix", "Gross misconduct such as theft leads to summary dismissal.",
           "Confidential guidance for HR investigators only."]
FIN_ONLY = ["Petty cash procedure", "Petty cash claims above GHS 500 need the finance manager's approval."]
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


def _main(resp):
    return html.unescape(resp.get_data(as_text=True).split('id="main"', 1)[1])


def _page(resp):
    return html.unescape(resp.get_data(as_text=True))


def _set(app, model, id_, **fields):
    with app.app_context():
        o = db.session.get(model, id_)
        for k, v in fields.items():
            setattr(o, k, v)
        db.session.commit()


def _get(app, model, *where):
    with app.app_context():
        o = db.session.scalar(db.select(model).where(*where).execution_options(skip_tenant_filter=True))
        if o is not None:
            db.session.expunge(o)
        return o


def _count(app, model, *where):
    with app.app_context():
        return len(db.session.scalars(db.select(model).where(*where).execution_options(skip_tenant_filter=True)).all())


def publish(app, client, title, data, filename="policy.pdf", audience="all", departments=()):
    client.get("/app/documents/library")
    with app.app_context():
        cat = db.session.scalar(db.select(DocumentCategory.id).where(DocumentCategory.name == "Policies")
                                .execution_options(skip_tenant_filter=True))
    r = client.post("/app/documents/library/new", data={
        "title": title, "category_id": str(cat), "audience": audience, "department_ids": [str(d) for d in departments],
        "file": (io.BytesIO(data), filename)}, content_type="multipart/form-data")
    assert r.status_code == 302, _main(r)[:1500]
    return int(r.headers["Location"].rstrip("/").split("/")[-1])


class Recorder:
    """Wraps the fake provider and records what would have been sent to the AI service."""
    def __init__(self, monkeypatch):
        self.calls = []
        real = ai_provider.FakeProvider.complete
        rec = self

        def complete(this, system, messages, *, max_tokens, user_ref):
            rec.calls.append({"system": system, "messages": messages, "user_ref": user_ref})
            return real(this, system, messages, max_tokens=max_tokens, user_ref=user_ref)
        monkeypatch.setattr(ai_provider.FakeProvider, "complete", complete)

    @property
    def last_prompt(self):
        return "\n".join(m["content"] for m in self.calls[-1]["messages"])


@pytest.fixture
def ai(app, two_tenants):
    ca, org = two_tenants["client_a"], two_tenants["org_a"]
    _set(app, Organization, org, plan="professional")
    ca.post("/app/departments/new", data={"name": "Operations", "code": "OPS"})
    ca.post("/app/departments/new", data={"name": "Finance", "code": "FIN"})
    with app.app_context():
        ops = db.session.scalar(db.select(Department.id).where(Department.code == "OPS"))
        fin = db.session.scalar(db.select(Department.id).where(Department.code == "FIN"))
    efua = add_employee(app, ca, first_name="Efua", last_name="Mensah", hire_date="2021-03-01", department_id=ops)
    yaw = add_employee(app, ca, first_name="Yaw", last_name="Boateng", hire_date="2022-03-01", department_id=fin)
    _set(app, Employee, efua, user_id=two_tenants["emp_a"], ghana_card="GHA-123456789-0")
    u_yaw = add_member(app, org, "yaw@alpha.example.com", "employee")
    _set(app, Employee, yaw, user_id=u_yaw)
    add_member(app, org, "officer@alpha.example.com", "hr_officer")
    leave_id = publish(app, ca, "Leave policy", make_pdf(LEAVE_POLICY))
    hr_id = publish(app, ca, "Disciplinary sanctions matrix", make_pdf(HR_ONLY), audience="hr")
    fin_id = publish(app, ca, "Petty cash procedure", make_pdf(FIN_ONLY), audience="departments", departments=[fin])
    return {**two_tenants, "efua": efua, "yaw": yaw, "ops": ops, "fin": fin, "leave_doc": leave_id, "hr_doc": hr_id,
            "fin_doc": fin_id, "c_efua": member_client(app, "efua@alpha.example.com"),
            "c_yaw": member_client(app, "yaw@alpha.example.com"),
            "c_officer": member_client(app, "officer@alpha.example.com")}


def enable(client, **over):
    data = {"enabled": "y", "employees_enabled": "y", "history_days": "90", "monthly_limit": "", "acknowledge": "y"}
    data.update(over)
    return client.post("/app/assistant/settings", data=data, follow_redirects=True)


# ---------------------------------------------------------------- gates & settings
def test_plan_gate_and_off_by_default(app, ai):
    ca, c_efua = ai["client_a"], ai["c_efua"]
    assert ca.get("/app/assistant/").status_code == 403 and "turned off" in _main(ca.get("/app/assistant/"))
    assert 'href="/app/assistant/"' not in ca.get("/app/").get_data(as_text=True)
    assert c_efua.get("/app/assistant/settings").status_code == 403
    _set(app, Organization, ai["org_a"], plan="starter")
    assert ca.get("/app/assistant/").status_code == 402


def test_enabling_requires_acknowledgement(app, ai):
    ca = ai["client_a"]
    r = ca.post("/app/assistant/settings", data={"enabled": "y", "employees_enabled": "y", "history_days": "90"})
    assert r.status_code == 200 and "Confirm that you understand" in _main(r)
    assert not _get(app, AISettings, AISettings.organization_id == ai["org_a"])
    r = enable(ca)
    assert "Assistant settings saved" in _page(r)
    s = _get(app, AISettings, AISettings.organization_id == ai["org_a"])
    assert s.enabled and s.acknowledged_at is not None
    assert _get(app, AuditLog, AuditLog.action == "ai.settings_changed") is not None
    page = ca.get("/app/").get_data(as_text=True)
    assert 'href="/app/assistant/"' in page and 'href="/app/assistant/draft"' in page
    r = ca.post("/app/assistant/settings", data={"enabled": "y", "history_days": "400"})
    assert r.status_code == 200 and "between 1 and 365" in _main(r)


# ---------------------------------------------------------------- indexing
def test_indexing_on_publish(app, ai):
    ca = ai["client_a"]
    leave = _get(app, Document, Document.id == ai["leave_doc"])
    v = _get(app, DocumentVersion, DocumentVersion.id == leave.current_version_id)
    assert v.text_status == "ok" and v.text_chars > 100
    assert _count(app, DocumentChunk, DocumentChunk.version_id == v.id) >= 1
    # images aren't readable; a damaged PDF doesn't break publishing
    img = publish(app, ca, "Org chart", PNG, filename="chart.png")
    bad = publish(app, ca, "Broken file", b"%PDF-1.4\nthis is not really a pdf\n%%EOF", filename="broken.pdf")
    for did, expected in ((img, "unsupported"), (bad, ("error", "empty"))):
        d = _get(app, Document, Document.id == did)
        status = _get(app, DocumentVersion, DocumentVersion.id == d.current_version_id).text_status
        assert status == expected or status in expected
    # Word documents are read too
    import docx
    buf = io.BytesIO()
    w = docx.Document()
    w.add_heading("Dress code", 1)
    w.add_paragraph("Staff wear African print on Fridays. Safety boots are required in the warehouse.")
    w.save(buf)
    did = publish(app, ca, "Dress code", buf.getvalue(), filename="dress.docx")
    d = _get(app, Document, Document.id == did)
    assert _get(app, DocumentVersion, DocumentVersion.id == d.current_version_id).text_status == "ok"
    enable(ca)
    page = _main(ca.get("/app/assistant/settings"))
    assert "Not readable (image or old Word format)" in page and "Dress code" in page


# ---------------------------------------------------------------- Q&A and permission filtering
def test_question_answered_from_visible_documents_only(app, ai, monkeypatch):
    rec = Recorder(monkeypatch)
    enable(ai["client_a"])
    c_efua = ai["c_efua"]
    page = _main(c_efua.get("/app/assistant/"))
    assert "What would you like to know?" in page
    r = c_efua.post("/app/assistant/ask", data={"question": "How many days of annual leave do I get?"})
    assert r.status_code == 302
    conv = _get(app, AIConversation, AIConversation.user_id == ai["emp_a"])
    page = _main(c_efua.get(f"/app/assistant/c/{conv.id}"))
    assert "AI answer" in page and "15 working days" in page and "Leave policy" in page
    prompt = rec.last_prompt
    # permission filtering: HR-only and Finance-only documents are never sent for Efua
    assert "Every employee is entitled to 15 working days" in prompt
    assert "summary dismissal" not in prompt.lower() and "Petty cash" not in prompt
    # data minimisation: own first name only; no other people, no Ghana Card, no e-mail
    assert "First name: Efua" in prompt and "Yaw" not in prompt and "GHA-123456789" not in prompt
    assert "efua@alpha" not in prompt and "@" not in rec.calls[-1]["user_ref"] and len(rec.calls[-1]["user_ref"]) == 32
    assert "Never make, recommend or predict a decision" in rec.calls[-1]["system"]
    # stored encrypted; usage and audit recorded without content
    with app.app_context():
        raw = db.session.execute(db.text("SELECT content FROM ai_messages WHERE role='user'")).scalar()
        assert "annual leave" not in raw
    assert _get(app, AIUsage, AIUsage.organization_id == ai["org_a"]).requests == 1
    a = _get(app, AuditLog, AuditLog.action == "ai.question")
    assert a is not None and "annual" not in str(a.details)
    msg = _get(app, AIMessage, AIMessage.role == "assistant")
    assert msg.mode == "ai" and msg.citations[0]["document_id"] == ai["leave_doc"]
    # HR sees HR-only documents; Yaw (Finance) gets the finance procedure
    ai["client_a"].post("/app/assistant/ask", data={"question": "What is the sanction for theft?"})
    assert "summary dismissal" in rec.last_prompt.lower()
    ai["c_yaw"].post("/app/assistant/ask", data={"question": "Who approves petty cash claims?"})
    assert "Petty cash claims above GHS 500" in rec.last_prompt and "summary dismissal" not in rec.last_prompt.lower()


def test_follow_up_history_alternates_and_privacy(app, ai, monkeypatch):
    rec = Recorder(monkeypatch)
    enable(ai["client_a"])
    c_efua, c_yaw = ai["c_efua"], ai["c_yaw"]
    c_efua.post("/app/assistant/ask", data={"question": "What is the sick leave procedure?"})
    conv = _get(app, AIConversation, AIConversation.user_id == ai["emp_a"])
    c_efua.post("/app/assistant/ask", data={"question": "And after two days?", "conversation_id": str(conv.id)})
    roles = [m["role"] for m in rec.calls[-1]["messages"]]
    assert roles == ["user", "assistant", "user"]
    assert _count(app, AIMessage, AIMessage.conversation_id == conv.id) == 4
    # other people can't open, continue, rate or delete it
    assert c_yaw.get(f"/app/assistant/c/{conv.id}").status_code == 404
    assert c_yaw.post("/app/assistant/ask", data={"question": "x?", "conversation_id": str(conv.id)}).status_code == 404
    reply = _get(app, AIMessage, AIMessage.conversation_id == conv.id, AIMessage.role == "assistant")
    assert c_yaw.post(f"/app/assistant/messages/{reply.id}/feedback/up").status_code == 404
    assert c_yaw.post(f"/app/assistant/c/{conv.id}/delete").status_code == 404
    c_efua.post(f"/app/assistant/messages/{reply.id}/feedback/up")
    assert _get(app, AIMessage, AIMessage.id == reply.id).feedback == 1
    c_efua.post(f"/app/assistant/c/{conv.id}/delete")
    assert _count(app, AIConversation, AIConversation.id == conv.id) == 0


def test_passages_mode_without_provider_and_on_failure(app, ai):
    enable(ai["client_a"])
    c_efua = ai["c_efua"]
    app.config["AI_PROVIDER"] = "none"
    try:
        c_efua.post("/app/assistant/ask", data={"question": "Can I carry over unused annual leave?"})
        msg = _get(app, AIMessage, AIMessage.role == "assistant")
        assert msg.mode == "passages" and msg.citations and "carried over" in msg.citations[0]["excerpt"]
        assert _get(app, AIUsage, AIUsage.organization_id == ai["org_a"]) is None
        conv = _get(app, AIConversation, AIConversation.user_id == ai["emp_a"])
        page = _main(c_efua.get(f"/app/assistant/c/{conv.id}"))
        assert "Matching passages" in page and "Search mode" in page
        assert ai["client_a"].get("/app/assistant/draft").status_code == 200
        r = ai["client_a"].post("/app/assistant/draft", data={"kind": "announcement", "tone": "formal",
                                                              "brief": "Office closes early on Friday for a staff party."})
        assert "needs an AI provider" in _page(r)
    finally:
        app.config["AI_PROVIDER"] = "fake"
    app.config["AI_FAKE_FAIL"] = True
    try:
        c_efua.post("/app/assistant/ask", data={"question": "When must I report sickness?"})
        msg = _get(app, AIMessage, AIMessage.role == "assistant", AIMessage.content.is_not(None),
                   AIMessage.id > msg.id)
        assert msg.mode == "passages" and "Couldn't reach the AI service" in msg.content
        assert _get(app, AIUsage, AIUsage.organization_id == ai["org_a"]) is None
    finally:
        app.config["AI_FAKE_FAIL"] = False


def test_nothing_found_and_validation(app, ai):
    enable(ai["client_a"])
    c_efua = ai["c_efua"]
    r = c_efua.post("/app/assistant/ask", data={"question": "?"}, follow_redirects=True)
    assert "Type a question" in _page(r)
    c_efua.post("/app/assistant/ask", data={"question": "What is the company football team schedule?"})
    msg = _get(app, AIMessage, AIMessage.role == "assistant")
    assert "couldn't find" in msg.content.lower() and not msg.citations


# ---------------------------------------------------------------- limits & access
def test_monthly_and_daily_limits(app, ai, monkeypatch):
    enable(ai["client_a"], monthly_limit="1")
    c_efua = ai["c_efua"]
    c_efua.post("/app/assistant/ask", data={"question": "How much annual leave do I get?"})
    c_efua.post("/app/assistant/ask", data={"question": "What about sick leave?"})
    with app.app_context():
        msgs = db.session.scalars(db.select(AIMessage).where(AIMessage.role == "assistant").order_by(AIMessage.id)
                                  .execution_options(skip_tenant_filter=True)).all()
        assert [m.mode for m in msgs] == ["ai", "passages"] and "this month's AI allowance" in msgs[1].content
    assert _get(app, AIUsage, AIUsage.organization_id == ai["org_a"]).requests == 1
    enable(ai["client_a"], monthly_limit="")
    monkeypatch.setattr(svc, "USER_DAILY_LIMIT", 1)
    ai["c_yaw"].post("/app/assistant/ask", data={"question": "Who approves petty cash?"})
    ai["c_yaw"].post("/app/assistant/ask", data={"question": "And above GHS 500?"})
    with app.app_context():
        last = db.session.scalars(db.select(AIMessage).where(AIMessage.role == "assistant")
                                  .order_by(AIMessage.id.desc()).execution_options(skip_tenant_filter=True)).first()
        assert last.mode == "passages" and "today's limit" in last.content


def test_employee_access_can_be_limited_to_hr(app, ai):
    enable(ai["client_a"], employees_enabled="")
    assert ai["c_efua"].get("/app/assistant/").status_code == 403
    assert 'href="/app/assistant/"' not in ai["c_efua"].get("/app/").get_data(as_text=True)
    assert ai["client_a"].get("/app/assistant/").status_code == 200
    assert ai["c_officer"].get("/app/assistant/").status_code == 200


# ---------------------------------------------------------------- drafting & summaries
def test_drafting(app, ai, monkeypatch):
    rec = Recorder(monkeypatch)
    enable(ai["client_a"])
    c_officer = ai["c_officer"]
    assert ai["c_efua"].get("/app/assistant/draft").status_code == 403
    r = c_officer.post("/app/assistant/draft", data={"kind": "announcement", "tone": "friendly",
                                                     "brief": "Office closes at 1 pm on 24 December for the party."})
    assert "AI draft — review before use" in _main(r)
    assert "Don't invent facts" in rec.calls[-1]["system"] and "Office closes at 1 pm" in rec.last_prompt
    app.config["AI_FAKE_RESPONSE"] = "Dear {{ employee.salutation }},\n\nWelcome on {{ custom.start_date }} [DATE]. {{ employee.nickname }}"
    try:
        r = c_officer.post("/app/assistant/draft", data={"kind": "letter_template", "tone": "formal",
                                                         "brief": "A welcome letter for new joiners with start date."})
    finally:
        app.config.pop("AI_FAKE_RESPONSE")
    page = _main(r)
    assert "employee.nickname" in page and "Unknown merge fields" in page and "PLACEHOLDERS" in page
    assert "employee.basic_salary" not in rec.calls[-1]["messages"][0]["content"]  # salary field never offered
    with app.app_context():
        conv_id = db.session.scalar(db.select(func.max(AIConversation.id)).where(AIConversation.kind == "draft")
                                    .execution_options(skip_tenant_filter=True))
    conv = _get(app, AIConversation, AIConversation.id == conv_id)
    assert "Welcome on" in _main(c_officer.get(f"/app/assistant/draft?c={conv.id}"))
    assert _get(app, AIUsage, AIUsage.organization_id == ai["org_a"]).requests == 2
    r = c_officer.post("/app/assistant/draft", data={"kind": "announcement", "tone": "formal", "brief": "short"})
    assert r.status_code == 200 and _get(app, AIUsage, AIUsage.organization_id == ai["org_a"]).requests == 2


def test_summaries_cached_and_permission_checked(app, ai):
    enable(ai["client_a"])
    c_efua, c_yaw = ai["c_efua"], ai["c_yaw"]
    did = ai["leave_doc"]
    assert "Summarise with AI" in _main(c_efua.get(f"/app/me/library/{did}"))
    r = c_efua.post(f"/app/assistant/documents/{did}/summary", follow_redirects=True)
    assert "Summary ready" in _page(r)
    doc = _get(app, Document, Document.id == did)
    v = _get(app, DocumentVersion, DocumentVersion.id == doc.current_version_id)
    assert v.ai_summary and _get(app, AIUsage, AIUsage.organization_id == ai["org_a"]).requests == 1
    c_yaw.post(f"/app/assistant/documents/{did}/summary")
    assert _get(app, AIUsage, AIUsage.organization_id == ai["org_a"]).requests == 1  # cached
    # Efua can't summarise the HR-only or Finance-only documents
    for other in (ai["hr_doc"], ai["fin_doc"]):
        r = c_efua.post(f"/app/assistant/documents/{other}/summary", follow_redirects=True)
        assert "Document not found" in _page(r)
    # a new version clears the cached summary
    ai["client_a"].post(f"/app/documents/library/{did}/version", data={
        "notes": "Carry-over now 10 days", "file": (io.BytesIO(make_pdf(LEAVE_POLICY + ["Updated."])), "v2.pdf")},
        content_type="multipart/form-data")
    doc = _get(app, Document, Document.id == did)
    assert _get(app, DocumentVersion, DocumentVersion.id == doc.current_version_id).ai_summary is None


# ---------------------------------------------------------------- retention & isolation
def test_history_purge_cli(app, ai):
    enable(ai["client_a"], history_days="30")
    ai["c_efua"].post("/app/assistant/ask", data={"question": "How much annual leave?"})
    ai["c_yaw"].post("/app/assistant/ask", data={"question": "Petty cash approval?"})
    old = _get(app, AIConversation, AIConversation.user_id == ai["emp_a"])
    _set(app, AIConversation, old.id, updated_at=utcnow() - timedelta(days=31))
    result = app.test_cli_runner().invoke(args=["assistant", "purge-history"])
    assert result.exit_code == 0 and "1 conversation(s) deleted" in result.output
    assert _count(app, AIConversation) == 1 and _count(app, AIMessage) == 2


def test_tenant_isolation(app, ai, monkeypatch):
    rec = Recorder(monkeypatch)
    enable(ai["client_a"])
    ai["c_efua"].post("/app/assistant/ask", data={"question": "How much annual leave?"})
    conv = _get(app, AIConversation, AIConversation.user_id == ai["emp_a"])
    cb = ai["client_b"]
    _set(app, Organization, ai["org_b"], plan="business")
    enable(cb)
    assert cb.get(f"/app/assistant/c/{conv.id}").status_code == 404
    cb.post("/app/assistant/ask", data={"question": "How many days of annual leave?"})
    assert "15 working days" not in rec.last_prompt and "(no matching documents)" in rec.last_prompt
    assert cb.post(f"/app/assistant/documents/{ai['leave_doc']}/summary").status_code == 404


# ---------------------------------------------------------------- unit
def test_chunking_tokens_and_anthropic_adapter(app, monkeypatch):
    chunks = svc.chunk_text("Leave Policy\n1. Annual leave\nFifteen days each year for everyone here.\n"
                            "2. Sick leave\n" + "Report before nine. " * 80)
    assert chunks[0][0] == "Leave Policy" and all(len(t) <= svc.CHUNK_CHARS + 250 for _, t in chunks)
    assert svc.tokens("How many annual leave days do I get?") == ["annual", "leave", "days"]

    import anthropic
    import httpx2

    class FakeMsg:
        content = [type("B", (), {"type": "text", "text": "Fifteen days [1]"})()]
        usage = type("U", (), {"input_tokens": 120, "output_tokens": 8})()
        model, stop_reason = "claude-haiku-5-5", "end_turn"

    seen = {}

    class FakeClient:
        def __init__(self, **kw):
            seen["init"] = kw
            self.messages = self

        def create(self, **kw):
            seen["create"] = kw
            if kw["messages"][0]["content"] == "boom":
                raise anthropic.APIConnectionError(request=httpx2.Request("POST", "https://example.invalid"))
            return FakeMsg()

    monkeypatch.setattr(anthropic, "Anthropic", FakeClient)
    with app.app_context():
        p = ai_provider.AnthropicProvider("sk-test", "claude-haiku-5-5", 30)
        c = p.complete("sys", [{"role": "user", "content": "q"}], max_tokens=100, user_ref="abc123")
        assert c.text == "Fifteen days [1]" and c.input_tokens == 120 and c.output_tokens == 8
        assert seen["create"]["metadata"] == {"user_id": "abc123"} and seen["init"]["max_retries"] == 2
        with pytest.raises(ai_provider.AIUnavailable, match="Couldn't reach"):
            p.complete("sys", [{"role": "user", "content": "boom"}], max_tokens=100, user_ref="abc123")
        with pytest.raises(ai_provider.AIUnavailable, match="ANTHROPIC_API_KEY"):
            ai_provider.AnthropicProvider(None, "m", 30).complete("s", [], max_tokens=1, user_ref="x")


def test_no_shadowed_classes():
    import collections
    import re
    from pathlib import Path
    for mod in ("app/forms.py", "app/services/assistant.py", "app/models/assistant.py", "app/services/ai_provider.py"):
        names = re.findall(r"^class (\w+)", (Path(__file__).parent.parent / mod).read_text(), re.M)
        assert [n for n, c in collections.Counter(names).items() if c > 1] == [], mod
