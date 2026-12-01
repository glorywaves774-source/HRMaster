"""AI HR assistant (Stage 15).

* ``AISettings`` — one row per organization. The assistant is **off** until an administrator turns it on
  and acknowledges that questions and document excerpts are sent to an external AI provider.
* ``AIUsage`` — requests and tokens per organization per month, for plan limits.
* ``AIConversation`` / ``AIMessage`` — a user's own history (encrypted), purged after the retention period.
* ``DocumentChunk`` — searchable passages extracted from library document versions.
"""
from app.extensions import db
from app.models.base import TenantScopedMixin, TimestampMixin, utcnow
from app.security.crypto import EncryptedString

CONVERSATION_KINDS = [("qa", "Question"), ("draft", "Draft"), ("summary", "Summary")]
DRAFT_KINDS = [("announcement", "Announcement"), ("letter_template", "Letter template"),
               ("job_advert", "Job advert"), ("policy_outline", "Policy outline"), ("email", "E-mail to staff")]
TONES = [("formal", "Formal"), ("friendly", "Friendly but professional"), ("brief", "Short and direct")]


class AISettings(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "ai_settings"

    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    employees_enabled = db.Column(db.Boolean, nullable=False, default=True)
    monthly_limit = db.Column(db.Integer)  # optional cap below the plan's allowance
    history_days = db.Column(db.Integer, nullable=False, default=90)
    acknowledged_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    acknowledged_at = db.Column(db.DateTime(timezone=True))

    acknowledged_by = db.relationship("User")

    __table_args__ = (
        db.UniqueConstraint("organization_id", name="uq_ai_settings_org"),
        db.CheckConstraint("history_days BETWEEN 1 AND 365", name="history_days_range"),
        db.CheckConstraint("monthly_limit IS NULL OR monthly_limit >= 0", name="monthly_limit_positive"),
    )


class AIUsage(TenantScopedMixin, db.Model):
    __tablename__ = "ai_usage"

    id = db.Column(db.Integer, primary_key=True)
    period = db.Column(db.String(7), nullable=False)  # YYYY-MM
    requests = db.Column(db.Integer, nullable=False, default=0)
    input_tokens = db.Column(db.Integer, nullable=False, default=0)
    output_tokens = db.Column(db.Integer, nullable=False, default=0)

    __table_args__ = (db.UniqueConstraint("organization_id", "period", name="uq_ai_usage_org_period"),)


class AIConversation(TenantScopedMixin, TimestampMixin, db.Model):
    __tablename__ = "ai_conversations"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = db.Column(db.String(10), nullable=False, default="qa")
    title = db.Column(EncryptedString, nullable=False)

    messages = db.relationship("AIMessage", back_populates="conversation", order_by="AIMessage.id",
                               cascade="all, delete-orphan", lazy="dynamic")

    __table_args__ = (db.CheckConstraint("kind IN ('qa', 'draft', 'summary')", name="kind_valid"),)


class AIMessage(TenantScopedMixin, db.Model):
    __tablename__ = "ai_messages"

    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey("ai_conversations.id", ondelete="CASCADE"), nullable=False,
                                index=True)
    role = db.Column(db.String(10), nullable=False)
    content = db.Column(EncryptedString, nullable=False)
    citations = db.Column(db.JSON)  # [{"n": 1, "document_id": .., "version": .., "title": ..}]
    mode = db.Column(db.String(12))  # ai | passages | refused | error
    provider = db.Column(db.String(20))
    model = db.Column(db.String(60))
    input_tokens = db.Column(db.Integer)
    output_tokens = db.Column(db.Integer)
    feedback = db.Column(db.SmallInteger)  # 1 helpful, -1 not helpful
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    conversation = db.relationship("AIConversation", back_populates="messages")

    __table_args__ = (
        db.CheckConstraint("role IN ('user', 'assistant')", name="role_valid"),
        db.CheckConstraint("feedback IS NULL OR feedback IN (-1, 1)", name="feedback_valid"),
    )


class DocumentChunk(TenantScopedMixin, db.Model):
    """A searchable passage of a library document version."""
    __tablename__ = "document_chunks"

    id = db.Column(db.Integer, primary_key=True)
    version_id = db.Column(db.Integer, db.ForeignKey("document_versions.id", ondelete="CASCADE"), nullable=False,
                           index=True)
    ordinal = db.Column(db.Integer, nullable=False)
    heading = db.Column(db.String(200))
    text = db.Column(db.Text, nullable=False)

    __table_args__ = (db.UniqueConstraint("version_id", "ordinal", name="uq_document_chunks_version_ordinal"),)
