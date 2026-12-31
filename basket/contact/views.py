import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import BadRequest, RequestDataTooBig, TooManyFieldsSent, TooManyFilesSent
from django.db import DatabaseError
from django.http import HttpResponse
from django.http.multipartparser import MultiPartParserError
from django.utils import timezone
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.views.decorators.csrf import csrf_exempt

import sentry_sdk
from django_ratelimit.core import get_usage
from google.api_core.exceptions import GoogleAPIError
from redis.exceptions import RedisError

from basket import metrics

from . import attachments
from .attachments import LimitedUploadHandler
from .intake import create_submission
from .intake_public import REQUIRED, IntakeError, error_response, success_response, validate_fields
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


MULTIPART = "multipart/form-data"
URLENCODED = "application/x-www-form-urlencoded"
DAILY_CAP_TTL_SECONDS = 2 * 24 * 60 * 60


def _submit(request, route, request_id):
    # Django leaves request.POST empty for anything else, which would store a blank submission.
    if request.content_type not in (MULTIPART, URLENCODED):
        raise IntakeError("unsupported_media_type", detail=f"content type {request.content_type[:100]!r}")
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

    uploads = route.attachment_settings
    handler = LimitedUploadHandler(request, **({key: uploads[key] for key in ("field", "max_files", "max_file_bytes")} if uploads else {}))
    # Before request.POST is touched, so files are checked as they stream in.
    request.upload_handlers = [handler]
    try:
        post, files = request.POST, request.FILES
    except (RequestDataTooBig, TooManyFieldsSent, TooManyFilesSent) as exc:
        raise IntakeError("payload_too_large", detail=type(exc).__name__) from exc
    except BadRequest as exc:
        # e.g. a urlencoded body declaring a charset other than UTF-8.
        raise IntakeError("unsupported_media_type", detail=str(exc)[:200]) from exc
    except MultiPartParserError as exc:
        raise IntakeError("invalid_fields", detail=f"unparseable body: {exc}", extra={"fields": []}) from exc
    if handler.error:
        code, extra = handler.error
        raise IntakeError(code, detail="upload limit", extra=extra)
    # The attachment allowance in the body limit is for files only, so the form fields get their own budget.
    field_bytes = sum(len(key.encode()) + len(value.encode()) for key, values in post.lists() for value in values)
    if field_bytes > settings.INTAKE_PUBLIC_MAX_BODY_BYTES:
        raise IntakeError("payload_too_large", detail=f"{field_bytes} bytes of fields", extra={"limit": settings.INTAKE_PUBLIC_MAX_BODY_BYTES})

    # Only accepted (and honeypot) submissions count toward the per-IP limit, so a visitor fixing a typo isn't locked out.
    if route.honeypot_field and post.get(route.honeypot_field, "").strip():
        get_usage(request, increment=True, **ip_limit)
        metrics.incr("contact.intake.public.honeypot", tags=[f"form:{route.form_id}"])
        return success_response(request, route, request_id)

    ignore = [route.honeypot_field] if route.honeypot_field else []
    data, errors = validate_fields(route.fields, post, ignore=ignore)
    uploaded = files.getlist(uploads["field"]) if uploads else []
    if uploads and uploads["required"] and not uploaded:
        errors.append({"field": uploads["field"], "code": REQUIRED})
    if errors:
        raise IntakeError("invalid_fields", detail=", ".join(sorted({error["code"] for error in errors})), extra={"fields": errors})
    checked = _check_files(uploaded, uploads) if uploaded else []

    # The checks above were reads; reserve the slots with atomic increments now, so concurrent requests can't
    # all slip under the limits.
    cache.add(cap_key, 0, timeout=DAILY_CAP_TTL_SECONDS)
    if cache.incr(cap_key) > route.effective_daily_cap:
        _release(cap_key)
        metrics.incr("contact.intake.public.daily_cap_reached", tags=[f"form:{route.form_id}"])
        raise IntakeError("rate_limited", detail="daily cap", retry_after=_seconds_until_utc_midnight())
    usage = get_usage(request, increment=True, **ip_limit)
    if usage["should_limit"]:
        _release(cap_key)
        raise IntakeError("rate_limited", detail="per-IP limit", retry_after=max(1, usage["time_left"]))

    source_url = _source_url(request)
    payload = {"form_id": route.form_id, "data": data, "source_url": source_url}
    try:
        stored = _store_files(route, request_id, checked)
        try:
            create_submission(route, payload, source_url=source_url, request_id=request_id, attachments=stored)
        except Exception:
            # create_submission never raises once the submission is stored, so these files aren't referenced.
            _delete_files(stored)
            raise
    except Exception:
        # Give the daily slot back; the per-IP slot stays used, as django-ratelimit has no public way to return it.
        _release(cap_key)
        raise
    metrics.incr("contact.intake.public.accepted", tags=[f"form:{route.form_id}"])
    return success_response(request, route, request_id)


def _release(cap_key):
    try:
        cache.decr(cap_key)
    except ValueError:  # the key expired in the meantime
        pass


def _check_files(uploaded, uploads):
    checked, total = [], 0
    for position, upload in enumerate(uploaded, start=1):
        data, file_type, sha256 = attachments.inspect(upload)
        if file_type not in uploads["allowed_types"]:
            raise IntakeError("file_type_not_allowed", detail=f"detected {file_type}", extra={"attachment": position})
        total += len(data)
        if total > uploads["max_total_bytes"]:
            raise IntakeError("payload_too_large", detail="attachments total", extra={"limit": uploads["max_total_bytes"]})
        checked.append({"position": position, "data": data, "file_type": file_type, "sha256": sha256})
    return checked


def _store_files(route, request_id, checked):
    stored = []
    try:
        for item in checked:
            name = attachments.object_name(route.form_id, request_id, uuid.uuid4())
            content_type = attachments.content_type_of(item["file_type"])
            attachments.upload(name, item["data"], content_type)
            stored.append(
                {
                    "position": item["position"],
                    "object_name": name,
                    "file_type": item["file_type"],
                    "content_type": content_type,
                    "size": len(item["data"]),
                    "sha256": item["sha256"],
                }
            )
    except GoogleAPIError as exc:
        _delete_files(stored)
        sentry_sdk.capture_exception(exc)
        raise IntakeError("temporarily_unavailable", detail=f"attachment upload: {type(exc).__name__}") from exc
    return stored


def _delete_files(stored):
    for item in stored:
        try:
            attachments.delete(item["object_name"])
        except Exception as exc:  # best effort; the bucket's lifecycle rule is the backstop
            sentry_sdk.capture_exception(exc)


def _check_body_size(request, route):
    uploads = route.attachment_settings
    # Room for the form fields and multipart overhead on top of any files; only multipart bodies can carry files.
    allowance = uploads["max_total_bytes"] if uploads and request.content_type == MULTIPART else 0
    limit = settings.INTAKE_PUBLIC_MAX_BODY_BYTES + allowance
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
