"""File storage.

Two interchangeable backends, chosen with ``STORAGE_BACKEND``:

* ``database`` (default) – bytes stored in PostgreSQL (``stored_files.data``). Persistent
  on Render with zero extra services; suitable for logos, photos and modest document
  volumes.
* ``s3`` – any S3-compatible object store (AWS S3, Cloudflare R2, Backblaze B2, Wasabi).
  Recommended for production document volumes. Objects are private; downloads are
  streamed through HRMaster+ so every access is authorized and audited.

Files are always validated by *content* (magic bytes / Pillow), never by the filename
or the browser-supplied MIME type. Existing rows keep working when the backend changes:
each row records the backend it was written with.
"""
import hashlib
import io
import re
import uuid
import zipfile

from flask import current_app
from PIL import Image, UnidentifiedImageError

from app.extensions import db
from app.models import StoredFile

ALLOWED_IMAGE_FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
DOCUMENT_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
}
DOCUMENT_EXTENSIONS = sorted(set(DOCUMENT_TYPES) | {"jpeg"})


class UploadError(ValueError):
    pass


# ---------------------------------------------------------------- validation
def validate_image(data: bytes, max_bytes: int, max_px: int = 6000, resize_to=(512, 512)):
    """Return (content_type, normalized_bytes). Re-encodes the image, which strips
    EXIF/GPS metadata and any appended payload."""
    if not data:
        raise UploadError("The file is empty.")
    if len(data) > max_bytes:
        raise UploadError(f"The file is larger than {max_bytes // 1024 // 1024 or 1} MB." if max_bytes >= 1024 * 1024
                          else f"The file is larger than {max_bytes // 1024} KB.")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
        img = Image.open(io.BytesIO(data))
        fmt = img.format
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
        raise UploadError("The file is not a valid PNG, JPEG or WebP image.")
    if fmt not in ALLOWED_IMAGE_FORMATS:
        raise UploadError("Only PNG, JPEG or WebP images are allowed.")
    if img.width > max_px or img.height > max_px:
        raise UploadError(f"Image dimensions must not exceed {max_px}×{max_px} pixels.")
    from PIL import ImageOps
    img = ImageOps.exif_transpose(img)
    img.thumbnail(resize_to)
    out = io.BytesIO()
    if fmt == "JPEG":
        img.convert("RGB").save(out, "JPEG", quality=88)
    else:
        img.save(out, fmt)
    return ALLOWED_IMAGE_FORMATS[fmt], out.getvalue()


def sniff_document(data: bytes, filename: str, max_bytes: int):
    """Return (content_type, extension) for an allowed document, else raise UploadError."""
    if not data:
        raise UploadError("The file is empty.")
    if len(data) > max_bytes:
        raise UploadError(f"The file is larger than {max_bytes // (1024 * 1024)} MB.")
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
    ext = "jpg" if ext == "jpeg" else ext
    if ext not in DOCUMENT_TYPES:
        raise UploadError("Allowed file types: PDF, Word (.docx), Excel (.xlsx), PNG, JPEG, WebP.")
    head = data[:16]
    ok = False
    if ext == "pdf":
        ok = head.startswith(b"%PDF-")
    elif ext in ("docx", "xlsx"):
        if head.startswith(b"PK\x03\x04"):
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    names = set(z.namelist())
                    ok = "[Content_Types].xml" in names and (
                        any(n.startswith("word/") for n in names) if ext == "docx"
                        else any(n.startswith("xl/") for n in names))
                    # Reject macro-enabled payloads disguised as .docx/.xlsx
                    if any(n.lower().endswith("vbaproject.bin") for n in names):
                        ok = False
            except zipfile.BadZipFile:
                ok = False
    elif ext == "png":
        ok = head.startswith(b"\x89PNG\r\n\x1a\n")
    elif ext == "jpg":
        ok = head.startswith(b"\xff\xd8\xff")
    elif ext == "webp":
        ok = head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if not ok:
        raise UploadError(f"The file content does not match a valid .{ext} file.")
    return DOCUMENT_TYPES[ext], ext


def safe_filename(name: str, default="file"):
    name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" .")
    return (name or default)[:150]


# ---------------------------------------------------------------- backends
class DatabaseBackend:
    name = "database"

    def put(self, f: StoredFile, data: bytes):
        f.data = data

    def get(self, f: StoredFile) -> bytes:
        return f.data

    def delete(self, f: StoredFile):
        pass


class S3Backend:
    name = "s3"

    def __init__(self, cfg):
        import boto3  # optional dependency, only needed when STORAGE_BACKEND=s3
        self.bucket = cfg["S3_BUCKET"]
        self.client = boto3.client(
            "s3",
            endpoint_url=cfg.get("S3_ENDPOINT_URL") or None,
            region_name=cfg.get("S3_REGION") or None,
            aws_access_key_id=cfg.get("S3_ACCESS_KEY_ID"),
            aws_secret_access_key=cfg.get("S3_SECRET_ACCESS_KEY"),
        )

    def put(self, f: StoredFile, data: bytes):
        f.storage_key = f"org/{f.organization_id}/{f.category}/{uuid.uuid4().hex}"
        self.client.put_object(Bucket=self.bucket, Key=f.storage_key, Body=data, ContentType=f.content_type)
        f.data = None

    def get(self, f: StoredFile) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=f.storage_key)["Body"].read()

    def delete(self, f: StoredFile):
        if f.storage_key:
            self.client.delete_object(Bucket=self.bucket, Key=f.storage_key)


def _backend(name=None):
    name = name or current_app.config.get("STORAGE_BACKEND", "database")
    if name == "s3":
        ext = current_app.extensions.setdefault("hrm_s3", {})
        if "backend" not in ext:
            ext["backend"] = S3Backend(current_app.config)
        return ext["backend"]
    return DatabaseBackend()


# ---------------------------------------------------------------- public API
def save_file(*, organization_id, category, filename, content_type, data, uploaded_by_id=None):
    backend = _backend()
    f = StoredFile(
        organization_id=organization_id, category=category, filename=safe_filename(filename),
        content_type=content_type, size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(),
        uploaded_by_id=uploaded_by_id, backend=backend.name,
    )
    backend.put(f, data)
    db.session.add(f)
    db.session.flush()
    return f


def read_file(stored_file: StoredFile) -> bytes:
    return _backend(stored_file.backend).get(stored_file)


def delete_file(stored_file):
    if stored_file is not None:
        _backend(stored_file.backend).delete(stored_file)
        db.session.delete(stored_file)
