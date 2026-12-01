import io

from PIL import Image

from app import create_app
from app.extensions import db
from app.models import Organization, StoredFile
from app.services.rbac import sync_rbac
from tests.conftest import PASSWORD


def test_security_headers(client):
    r = client.get("/")
    csp = r.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-eval" not in csp
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"


def test_templates_have_no_inline_scripts(app):
    import pathlib
    import re
    for p in pathlib.Path(app.template_folder).rglob("*.html"):
        text = p.read_text()
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", text), p
        assert not re.search(r"\son[a-z]+=\"", text), f"inline event handler in {p}"


def test_csrf_is_enforced_when_enabled(tmp_path):
    app = create_app("testing", WTF_CSRF_ENABLED=True)
    with app.app_context():
        db.drop_all()
        db.create_all()
        sync_rbac()
    c = app.test_client()
    r = c.post("/register", data={"full_name": "No Token", "email": "csrf@example.com", "password": PASSWORD,
                                   "confirm": PASSWORD, "accept_terms": "y"})
    assert r.status_code == 302  # CSRF error handler redirects with a warning
    with app.app_context():
        from tests.conftest import user_by_email
        assert user_by_email("csrf@example.com") is None
        db.session.remove()  # release the read transaction before DROP (Postgres locks)
        db.drop_all()


def _prod_env(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "x" * 40)
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setenv("FIELD_ENCRYPTION_KEYS", "I0jIL8JR6bGat-rxPCdwbfk1DLBAjw5QoIfO2TSQJNM=")
    monkeypatch.setenv("BLIND_INDEX_KEY", "b" * 40)


def test_session_cookie_flags_in_production(monkeypatch):
    _prod_env(monkeypatch)
    app = create_app("production")
    assert app.config["SESSION_COOKIE_SECURE"] and app.config["SESSION_COOKIE_HTTPONLY"]
    assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"


def test_production_refuses_weak_or_missing_secrets(monkeypatch):
    import pytest
    _prod_env(monkeypatch)
    for var in ("SECRET_KEY", "FIELD_ENCRYPTION_KEYS", "BLIND_INDEX_KEY"):
        saved = __import__("os").environ[var]
        monkeypatch.delenv(var)
        with pytest.raises(RuntimeError, match=var):
            create_app("production")
        monkeypatch.setenv(var, saved)
    monkeypatch.setenv("SECRET_KEY", "short")
    with pytest.raises(RuntimeError):
        create_app("production")
    monkeypatch.setenv("SECRET_KEY", "x" * 40)
    monkeypatch.setenv("STORAGE_BACKEND", "s3")
    with pytest.raises(RuntimeError, match="S3_BUCKET"):
        create_app("production")


def test_database_url_normalization(monkeypatch):
    from app.config import _database_url
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@h:5432/db")
    assert _database_url("x") == "postgresql+psycopg://u:p@h:5432/db"


def _png_bytes(size=(64, 64)):
    buf = io.BytesIO()
    Image.new("RGB", size, "teal").save(buf, "PNG")
    return buf.getvalue()


def test_logo_upload_validates_content(app, two_tenants):
    ca = two_tenants["client_a"]
    # A text file renamed .png is rejected (content sniffing, not extension)
    r = ca.post("/app/settings/branding", data={"logo": (io.BytesIO(b"<script>alert(1)</script>"), "evil.png")},
                content_type="multipart/form-data")
    assert r.status_code == 400 and b"not a valid" in r.data
    # Disallowed extension
    r = ca.post("/app/settings/branding", data={"logo": (io.BytesIO(_png_bytes()), "logo.svg")},
                content_type="multipart/form-data")
    assert b"PNG, JPEG or WebP only" in r.data
    # Valid image is stored in the database (persists across redeploys) and audited
    r = ca.post("/app/settings/branding", data={"logo": (io.BytesIO(_png_bytes()), "logo.png"), "brand_color": "#0B1F3A"},
                content_type="multipart/form-data")
    assert r.status_code == 302
    with app.app_context():
        org = db.session.get(Organization, two_tenants["org_a"])
        f = db.session.get(StoredFile, org.logo_file_id)
        assert f.organization_id == org.id and f.content_type == "image/png" and org.brand_color == "#0B1F3A"
    r = ca.get("/app/logo")
    assert r.status_code == 200 and r.mimetype == "image/png" and r.headers["X-Content-Type-Options"] == "nosniff"
    # Replace + remove leaves no orphan files
    ca.post("/app/settings/branding", data={"logo": (io.BytesIO(_png_bytes((80, 80))), "logo2.png")},
            content_type="multipart/form-data")
    ca.post("/app/settings/branding/remove-logo")
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(StoredFile.id))) == 0


def test_oversized_upload_rejected(app, two_tenants):
    ca = two_tenants["client_a"]
    # Over the 1 MB logo limit → rejected by validation
    r = ca.post("/app/settings/branding", data={"logo": (io.BytesIO(b"0" * (2 * 1024 * 1024)), "big.png")},
                content_type="multipart/form-data")
    assert r.status_code == 400 and b"larger than" in r.data
    # Over the request ceiling (MAX_CONTENT_LENGTH) → 413 handler redirects with a message
    r = ca.post("/app/settings/branding", data={"logo": (io.BytesIO(b"0" * (13 * 1024 * 1024)), "huge.png")},
                content_type="multipart/form-data")
    assert r.status_code in (302, 413)
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(StoredFile.id))) == 0


def test_brand_color_validation(app, two_tenants):
    r = two_tenants["client_a"].post("/app/settings/branding", data={"brand_color": "red; background:url(x)"})
    assert r.status_code == 200 and b"hex colour" in r.data


def test_settings_update_is_audited(app, two_tenants):
    ca = two_tenants["client_a"]
    r = ca.post("/app/settings", data={"name": "Alpha School Ltd", "org_type": "school", "country_code": "GH",
                                       "currency": "GHS", "timezone": "Africa/Accra", "address": "12 Ring Road, Accra",
                                       "phone": "+233 30 000 0000", "website": "https://alpha.example.com"})
    assert r.status_code == 302
    from app.models import AuditLog
    with app.app_context():
        org = db.session.get(Organization, two_tenants["org_a"])
        assert org.name == "Alpha School Ltd" and org.address == "12 Ring Road, Accra"
        log = db.session.scalars(db.select(AuditLog).where(AuditLog.action == "org.updated")).one()
        assert log.details["changes"]["name"] == {"from": "Alpha School", "to": "Alpha School Ltd"}


def test_healthz(client):
    assert client.get("/healthz").get_json() == {"status": "ok"}


def test_error_pages(client):
    r = client.get("/definitely-missing")
    assert r.status_code == 404 and b"Page not found" in r.data
