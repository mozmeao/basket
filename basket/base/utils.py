import ipaddress
import uuid

from django.conf import settings


def email_is_testing(email):
    # Return true if email address is at a known testing domain
    if not settings.USE_SANDBOX_BACKEND:
        for domain in settings.TESTING_EMAIL_DOMAINS:
            if email.endswith(f"@{domain}"):
                return True

    return False


def is_valid_uuid(value, version=None):
    try:
        uuid_obj = uuid.UUID(value)
        if uuid_obj.version != 4:
            return False
        return True
    except ValueError:
        return False


def get_client_ip(request):
    """Client IP for per-IP rate limits (wired up as RATELIMIT_IP_META_KEY).

    With TRUSTED_PROXY_COUNT = n > 0, the client is the (n+1)th X-Forwarded-For entry from the right:
    our own infrastructure appends the last n entries, and anything further left is client-supplied
    and can be spoofed. Behind the Google load balancer the header ends "<client>, <lb>", so n = 1.
    With n = 0 (the default), or if the header is missing, too short or malformed, this falls back
    to REMOTE_ADDR. django-ratelimit buckets IPv6 by /64 itself.
    """
    remote_addr = request.META.get("REMOTE_ADDR", "")
    trusted = settings.TRUSTED_PROXY_COUNT
    if trusted <= 0:
        return remote_addr

    entries = [entry.strip() for entry in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if entry.strip()]
    if len(entries) <= trusted:
        return remote_addr

    try:
        return str(ipaddress.ip_address(entries[-(trusted + 1)]))
    except ValueError:
        return remote_addr
