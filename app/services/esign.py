"""E-signature provider adapter (Stage 14).

Signature requests are sent through a *provider*. HRMaster+ ships a built-in provider that is fully
working: the employee signs inside their own HRMaster+ account. External providers (Dropbox Sign,
DocuSign, a Ghanaian certificate authority…) plug in by implementing ``SignatureProvider``; the
``external`` entry below is the integration point and reports itself unavailable until it is built and
configured — nothing pretends to send a document anywhere.

How the built-in provider meets the "authentic signature" tests in Ghana's Electronic Transactions
Act, 2008 (Act 772) — signing means linked to the signatory, under their sole control, and any later
alteration detectable:

* **Linked to the signatory** — only the employee's own active user account can sign, and they must
  re-enter their password at the moment of signing and type their full name.
* **Sole control, no duress** — the request goes to the employee's account only; HR cannot sign on
  their behalf; the employee may decline with a reason instead.
* **Alteration detectable** — the SHA-256 of the exact document is fixed when the request is made and
  recomputed at signing (signing is refused if it differs) and again whenever integrity is verified.
  The certificate of completion records the hash, timestamps, a keyed hash of the IP address and the
  browser.

This is not legal advice: Act 772 excludes some instruments (e.g. wills, powers of attorney,
negotiable instruments), and a new Electronic Transactions Bill (2025) is under review.
"""
from flask import current_app


class ProviderUnavailable(RuntimeError):
    pass


class SignatureProvider:
    key = ""
    label = ""
    description = ""

    def available(self) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def unavailable_reason(self) -> str:
        return ""

    def send(self, request) -> str | None:
        """Deliver the request; return the provider's reference (None for in-app signing)."""
        raise NotImplementedError

    def cancel(self, request) -> None:
        """Withdraw a pending request at the provider."""
        raise NotImplementedError


class InternalProvider(SignatureProvider):
    key = "internal"
    label = "HRMaster+ (built-in)"
    description = ("The employee signs in their HRMaster+ account, confirming with their password and typed "
                   "name. A certificate of completion records the document fingerprint and signing evidence.")

    def available(self):
        return True

    def send(self, request):
        return None  # nothing leaves the system; the employee is notified in-app

    def cancel(self, request):
        return None


class ExternalProvider(SignatureProvider):
    """Integration point for a third-party e-signature service. Not connected in this release."""
    key = "external"
    label = "External e-signature service"
    description = "Send through a third-party provider (e.g. Dropbox Sign or DocuSign) once an integration is set up."

    def available(self):
        return False

    def unavailable_reason(self):
        name = current_app.config.get("ESIGN_EXTERNAL_PROVIDER")
        if name:
            return (f"An external provider ({name}) is named in the configuration, but no integration for it is "
                    "included in this release.")
        return "No external e-signature service is connected. Use the built-in signing."

    def send(self, request):
        raise ProviderUnavailable(self.unavailable_reason())

    def cancel(self, request):
        raise ProviderUnavailable(self.unavailable_reason())


_PROVIDERS = {p.key: p for p in (InternalProvider(), ExternalProvider())}


def providers():
    return list(_PROVIDERS.values())


def get(key):
    p = _PROVIDERS.get(key)
    if p is None:
        raise ProviderUnavailable("Unknown signature provider.")
    return p
