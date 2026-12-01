"""Payment providers (Stage 18).

* ``paystack`` — Paystack (cards and Ghana mobile money: MTN MoMo, Telecel Cash, AirtelTigo Money) through
  its REST API with the secret key (``PAYSTACK_SECRET_KEY``):
    - ``POST /transaction/initialize``  → hosted checkout (``authorization_url``)
    - ``GET  /transaction/verify/{ref}`` → confirm status, amount and currency before giving value
    - ``POST /transaction/charge_authorization`` → renew with a saved, *reusable* card
    - webhooks are signed: HMAC-SHA512 of the raw body with the secret key, in ``x-paystack-signature``.
  Amounts are sent in pesewas (GH₵ × 100).
* ``fake`` — a local stand-in for development and tests: "checkout" is a page in HRMaster+ that lets you
  approve or decline. Refused in production.
"""
import hashlib
import hmac
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal

from flask import current_app

PAYSTACK_API = "https://api.paystack.co"


class PaymentError(Exception):
    pass


@dataclass
class Verification:
    reference: str
    status: str                      # success | failed | abandoned | pending
    amount: Decimal                  # GH₵
    currency: str
    channel: str | None = None
    detail: str | None = None        # "Visa •••• 4081"
    authorization: dict | None = None  # reusable card authorization to save
    message: str | None = None
    raw: dict = field(default_factory=dict)


def provider_name():
    return current_app.config.get("PAYMENTS_PROVIDER", "fake")


def to_minor(amount):
    return int((Decimal(amount) * 100).quantize(Decimal("1")))


def from_minor(value):
    return (Decimal(int(value or 0)) / 100).quantize(Decimal("0.01"))


# ---------------------------------------------------------------- Paystack
def _paystack(method, path, payload=None):
    key = current_app.config.get("PAYSTACK_SECRET_KEY")
    if not key:
        raise PaymentError("PAYSTACK_SECRET_KEY is not set.")
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(PAYSTACK_API + path, data=data, method=method,
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                          "Accept": "application/json", "User-Agent": "HRMaster+/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=current_app.config.get("CHANNEL_TIMEOUT_SECONDS", 15)) as resp:  # noqa: S310
            body = json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("message")
        except Exception:  # noqa: BLE001
            msg = None
        raise PaymentError(f"Paystack {e.code}: {msg or 'request refused'}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise PaymentError(f"Could not reach Paystack: {e}") from None
    if not body.get("status"):
        raise PaymentError(f"Paystack: {body.get('message') or 'request failed'}")
    return body.get("data") or {}


def _detail(auth, channel):
    if not auth:
        return None
    if channel == "mobile_money":
        return f"{(auth.get('bank') or 'Mobile money').strip()} •••• {auth.get('last4') or ''}".strip()
    brand = (auth.get("brand") or auth.get("card_type") or "Card").strip().title()
    return f"{brand} •••• {auth.get('last4') or ''}".strip()


def _verification_from(data, reference):
    auth = data.get("authorization") or {}
    channel = data.get("channel") or auth.get("channel")
    saved = None
    if auth.get("reusable") and channel == "card" and auth.get("authorization_code"):
        saved = {"authorization_code": auth["authorization_code"], "last4": auth.get("last4"),
                 "brand": (auth.get("brand") or auth.get("card_type") or "card").strip(),
                 "exp": f"{auth.get('exp_month')}/{auth.get('exp_year')}", "bank": auth.get("bank"),
                 "email": (data.get("customer") or {}).get("email")}
    return Verification(reference=reference, status=data.get("status") or "pending",
                        amount=from_minor(data.get("amount")), currency=data.get("currency") or "GHS",
                        channel=channel, detail=_detail(auth, channel), authorization=saved,
                        message=data.get("gateway_response"), raw={"id": data.get("id")})


def initialize(*, reference, email, amount, callback_url, metadata):
    """Start a hosted checkout. Returns the URL to send the payer to."""
    if provider_name() == "fake":
        _forbid_fake_in_production()
        from flask import url_for
        return url_for("billing.fake_checkout", reference=reference)
    data = _paystack("POST", "/transaction/initialize", {
        "email": email, "amount": to_minor(amount), "currency": "GHS", "reference": reference,
        "callback_url": callback_url, "metadata": metadata,
        "channels": ["card", "mobile_money"]})
    return data["authorization_url"]


def verify(reference, fake_store=None):
    if provider_name() == "fake":
        _forbid_fake_in_production()
        return (fake_store or {}).get(reference) or Verification(reference, "pending", Decimal(0), "GHS")
    return _verification_from(_paystack("GET", f"/transaction/verify/{reference}"), reference)


def charge_saved_card(*, authorization, email, amount, reference, metadata):
    if provider_name() == "fake":
        _forbid_fake_in_production()
        ok = authorization.get("authorization_code") != "AUTH_decline"
        return Verification(reference, "success" if ok else "failed", Decimal(amount), "GHS", "card",
                            _detail(authorization, "card"), message=None if ok else "Insufficient funds")
    data = _paystack("POST", "/transaction/charge_authorization", {
        "authorization_code": authorization["authorization_code"], "email": authorization.get("email") or email,
        "amount": to_minor(amount), "currency": "GHS", "reference": reference, "metadata": metadata})
    return _verification_from(data, reference)


def valid_signature(raw_body, signature):
    key = current_app.config.get("PAYSTACK_SECRET_KEY") or ""
    if not key or not signature:
        return False
    expected = hmac.new(key.encode(), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature)


def _forbid_fake_in_production():
    if current_app.config.get("ENV_NAME") == "production" and not current_app.config.get("ALLOW_FAKE_PAYMENTS"):
        raise PaymentError("Online payments are not set up on this server (PAYSTACK_SECRET_KEY is missing).")
