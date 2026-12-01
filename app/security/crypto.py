"""Field-level encryption at rest for restricted employee data.

* ``EncryptedString`` – SQLAlchemy type that Fernet-encrypts values (AES-128-CBC +
  HMAC-SHA256) before they reach the database and decrypts on load.
* Keys come from ``FIELD_ENCRYPTION_KEYS`` (comma-separated Fernet keys, newest first).
  Older keys keep decrypting existing data, so keys can be rotated without downtime
  (``flask crypto rotate`` re-encrypts rows with the newest key).
* ``blind_index()`` – keyed HMAC (``BLIND_INDEX_KEY``, never rotated) used to enforce uniqueness / exact-match search on an
  encrypted value (e.g. Ghana Card) without storing it in clear text.

Development falls back to a key derived from SECRET_KEY (with a warning).
Production refuses to start without FIELD_ENCRYPTION_KEYS (see ProductionConfig).
"""
import base64
import hashlib
import hmac
import logging

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from flask import current_app
from sqlalchemy.types import Text, TypeDecorator

log = logging.getLogger(__name__)
_cache = {}


class DecryptionError(RuntimeError):
    pass


def _key_material():
    raw = current_app.config.get("FIELD_ENCRYPTION_KEYS") or ""
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    if not keys:
        if not current_app.config.get("_warned_derived_key"):
            log.warning("FIELD_ENCRYPTION_KEYS not set; deriving a development key from SECRET_KEY.")
            current_app.config["_warned_derived_key"] = True
        digest = hashlib.sha256(("hrm-field-key:" + current_app.config["SECRET_KEY"]).encode()).digest()
        keys = [base64.urlsafe_b64encode(digest).decode()]
    return tuple(keys)


def _fernet():
    keys = _key_material()
    f = _cache.get(keys)
    if f is None:
        f = MultiFernet([Fernet(k.encode()) for k in keys])
        _cache[keys] = f
    return f


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as e:  # wrong key / tampered data
        raise DecryptionError("Unable to decrypt a protected field; check FIELD_ENCRYPTION_KEYS.") from e


def rotate(token: str) -> str:
    return _fernet().rotate(token.encode()).decode()


def blind_index(value: str) -> str:
    """Deterministic keyed hash of a normalized value (uppercase, no spaces)."""
    if value is None:
        return None
    norm = "".join(value.split()).upper()
    secret = current_app.config.get("BLIND_INDEX_KEY") or ("dev:" + current_app.config["SECRET_KEY"])
    key = hashlib.sha256(("hrm-blind-index:" + secret).encode()).digest()
    return hmac.new(key, norm.encode(), hashlib.sha256).hexdigest()


def generate_key() -> str:
    return Fernet.generate_key().decode()


class EncryptedString(TypeDecorator):
    """Text column whose content is encrypted at rest."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None or value == "":
            return None
        return encrypt(str(value))

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return decrypt(value)


class EncryptedJSON(TypeDecorator):
    """JSON document encrypted at rest (payroll figures). Decimals are stored as strings."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        import json
        return encrypt(json.dumps(value, default=str, separators=(",", ":")))

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        import json
        return json.loads(decrypt(value))
