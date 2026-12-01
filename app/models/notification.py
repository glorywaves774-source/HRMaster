from app.extensions import db
from app.models.base import TenantScopedMixin, utcnow


class Notification(TenantScopedMixin, db.Model):
    """In-app notification for one user. Email/SMS/push delivery arrives in Stage 17."""

    __tablename__ = "notifications"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title = db.Column(db.String(160), nullable=False)
    body = db.Column(db.String(500))
    link = db.Column(db.String(255))
    icon = db.Column(db.String(40), default="bell")
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    read_at = db.Column(db.DateTime(timezone=True))
