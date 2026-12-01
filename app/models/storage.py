from app.extensions import db
from app.models.base import TenantScopedMixin, utcnow


class StoredFile(TenantScopedMixin, db.Model):
    """Metadata for every uploaded file. Content lives either in this row (``backend =
    "database"``, persisted in PostgreSQL) or in S3-compatible object storage
    (``backend = "s3"``, ``storage_key``). See app/storage.py."""

    __tablename__ = "stored_files"

    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(40), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    content_type = db.Column(db.String(100), nullable=False)
    size_bytes = db.Column(db.Integer, nullable=False)
    sha256 = db.Column(db.String(64), nullable=False)
    backend = db.Column(db.String(20), nullable=False, default="database", server_default="database")
    storage_key = db.Column(db.String(255))
    data = db.Column(db.LargeBinary)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
