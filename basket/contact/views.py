import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import RequestDataTooBig, TooManyFieldsSent
from django.db import DatabaseError
from django.http import HttpResponse
from django.http.multipartparser import MultiPartParserError
from django.utils import timezone
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.views.decorators.csrf import csrf_exempt

import sentry_sdk
from django_ratelimit.core import get_usage
from redis.exceptions import RedisError

from basket import metrics

from .intake import create_submission
from .intake_public import UNKNOWN_FIELD, IntakeError, error_response, success_response, validate_fields
from .models import FormRoute

log = logging.getLogger(__name__)

PREFLIGHT_MAX_AGE_SECONDS = 60 * 60


@csrf_exempt
def public_intake(request, form_id):
    """Browser form posts to /api/v1/intake/public/<form_id>/, as multipart or urlencoded form data.

    Checks run cheapest first, and the origin is checked before the body is read. A wrong origin and an
    unknown form get the same not_found, so the endpoint doesn't reveal which forms exist.
    """
    request_id = uuid.uuid4()
    route = None
    try:
        if request.method not in ("POST", "OPTIONS"):
            raise IntakeError("method_not_allowed")
        route = _get_route(request, form_id)
        response = _preflight() if request.method == "OPTIONS" else _submit(request, route, request_id)
    except IntakeError as error:
        _log_rejection(route, error, request_id)
        response = error_response(request, route, error, request_id)
    except (DatabaseError, RedisError) as exc:
        sentry_sdk.capture_exception(exc)
        error = IntakeError("temporarily_unavailable", detail=type(exc).__name__)
        _log_rejection(route, error, request_id)
        response = error_response(request, route, error, request_id)

    # route is only set once the origin has been checked, so CORS is only ever granted to an allowed origin.
    if route is not None:
        response["Access-Control-Allow-Origin"] = request.headers["Origin"]
        response["Access-Control-Expose-Headers"] = "X-Request-Id, Retry-After"
    patch_vary_headers(response, ["Origin", "Accept", "Sec-Fetch-Mode"])
    patch_cache_control(response, no_store=True)
    response["X-Request-Id"] = str(request_id)
    return response


def _get_route(request, form_id):
    route = FormRoute.objects.filter(form_id=form_id, active=True, public=True).first()
    if route is None:
        raise IntakeError("not_found", detail=f"no active public route {form_id[:100]!r}")
    origin = request.headers.get("Origin")
    if origin not in route.origins():
        raise IntakeError("not_found", detail=f"origin {str(origin)[:200]!r} not allowed")
    return route


def _preflight():
    response = HttpResponse(status=204)
    response["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    response["Access-Control-Allow-Headers"] = "Content-Type, Accept"
    response["Access-Control-Max-Age"] = str(PREFLIGHT_MAX_AGE_SECONDS)
    return response


def _submit(request, route, request_id):
    _check_body_size(request, route)

    ip_limit = {"group": f"basket.intake.public.{route.form_id}.ip", "key": "ip", "rate": route.effective_rate_limit}
    usage = get_usage(request, increment=False, **ip_limit)
    # A check without incrementing: django-ratelimit itself only limits once count > limit, after incrementing.
    if usage["count"] >= usage["limit"]:
        raise IntakeError("rate_limited", detail="per-IP limit", retry_after=max(1, usage["time_left"]))
    cap_key = f"intake:public:daily:{route.form_id}:{timezone.now():%Y-%m-%d}"
    if (cache.get(cap_key) or 0) >= route.effective_daily_cap:
        metrics.incr("contact.intake.public.daily_cap_reached", tags=[f"form:{route.form_id}"])
        raise IntakeError("rate_limited", detail="daily cap", retry_after=_seconds_until_utc_midnight())

    try:
        post, files = request.POST, request.FILES
    except (RequestDataTooBig, TooManyFieldsSent) as exc:
        raise IntakeError("payload_too_large", detail=type(exc).__name__) from exc
    except MultiPartParserError as exc:
        raise IntakeError("invalid_fields", detail=f"unparseable body: {exc}", extra={"fields": []}) from exc

    # Only accepted (and honeypot) submissions count toward the per-IP limit, so a visitor fixing a typo isn't locked out.
    if route.honeypot_field and post.get(route.honeypot_field, "").strip():
        get_usage(request, increment=True, **ip_limit)
        metrics.incr("contact.intake.public.honeypot", tags=[f"form:{route.form_id}"])
        return success_response(request, route, request_id)

    ignore = [route.honeypot_field] if route.honeypot_field else []
    data, errors = validate_fields(route.fields, post, ignore=ignore)
    if files:
        errors.append({"field": None, "code": UNKNOWN_FIELD})
    if errors:
        raise IntakeError("invalid_fields", detail=", ".join(sorted({error["code"] for error in errors})), extra={"fields": errors})

    get_usage(request, increment=True, **ip_limit)
    cache.add(cap_key, 0, timeout=2 * 24 * 60 * 60)
    cache.incr(cap_key)

    source_url = _source_url(request)
    create_submission(route, {"form_id": route.form_id, "data": data, "source_url": source_url}, source_url=source_url, request_id=request_id)
    metrics.incr("contact.intake.public.accepted", tags=[f"form:{route.form_id}"])
    return success_response(request, route, request_id)


def _check_body_size(request, route):
    limit = settings.INTAKE_PUBLIC_MAX_BODY_BYTES
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = limit + 1
    if length > limit:
        raise IntakeError("payload_too_large", detail=f"{length} bytes", extra={"limit": limit})


def _source_url(request):
    # The Referer is often cut down to the origin by the site's referrer policy, which is fine.
    referer = request.headers.get("Referer", "")
    return referer if referer.startswith(("https://", "http://")) and len(referer) <= 2000 else ""


def _seconds_until_utc_midnight():
    now = timezone.now()
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((midnight - now).total_seconds()))


def _log_rejection(route, error, request_id):
    form = route.form_id if route is not None else "unknown"
    metrics.incr("contact.intake.public.rejected", tags=[f"form:{form}", f"reason:{error.code}"])
    log.info("public intake %s rejected for form %s: %s (%s)", request_id, form, error.code, error.detail)
