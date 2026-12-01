from urllib.parse import urljoin, urlparse

from flask import request


def is_safe_redirect(target):
    """Allow only same-host relative redirects (prevents open redirects via ?next=)."""
    if not target or target.startswith("//") or "\\" in target:
        return False
    host = urlparse(request.host_url)
    test = urlparse(urljoin(request.host_url, target))
    return test.scheme in ("http", "https") and host.netloc == test.netloc


def page_arg():
    try:
        return max(1, int(request.args.get("page", 1)))
    except ValueError:
        return 1
