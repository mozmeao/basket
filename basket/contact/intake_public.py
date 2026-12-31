"""Field validation and responses for the public intake endpoint (see basket.contact.views.public_intake).

Responses are specific only about the visitor's own submission. Anything about configuration (an unknown,
inactive or non-public form, or an origin that isn't allowed) gets the same generic not_found, and the
detail goes to the logs under the request ID. Nothing from the request is echoed back.
"""

import json
import unicodedata
from html import escape
from urllib.parse import urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_email
from django.http import HttpResponse

# code: (HTTP status, message). These codes are a stable contract for sites; see docs/intake.rst.
ERRORS = {
    "not_found": (404, "This form is not available."),
    "method_not_allowed": (405, "Use POST to submit this form."),
    "invalid_fields": (400, "Some fields are missing or invalid."),
    "payload_too_large": (413, "The submission is too large."),
    "file_too_large": (413, "An attachment is too large."),
    "too_many_files": (413, "Too many attachments."),
    "file_type_not_allowed": (415, "An attachment is not an allowed file type."),
    "unsupported_media_type": (415, "Send the form as multipart/form-data or application/x-www-form-urlencoded."),
    "rate_limited": (429, "Too many submissions. Please try again later."),
    "temporarily_unavailable": (503, "The form is temporarily unavailable. Please try again later."),
}

# Field-level reason codes returned with invalid_fields.
REQUIRED = "required"
INVALID_EMAIL = "invalid_email"
INVALID_URL = "invalid_url"
TOO_LONG = "too_long"
INVALID_CHOICE = "invalid_choice"
UNKNOWN_FIELD = "unknown_field"

_validate_url = URLValidator(schemes=["http", "https"])
_SINGLE_LINE_TYPES = ("email", "url", "choice", "multichoice")


class IntakeError(Exception):
    def __init__(self, code, *, detail="", extra=None, retry_after=None):
        super().__init__(code)
        self.code = code
        self.detail = detail  # logged only, never returned
        self.extra = extra or {}
        self.retry_after = retry_after


def _strip_control(value, keep_newlines):
    # Control and format characters have no place in form text and can break email headers or spreadsheets.
    allowed = "\n\t" if keep_newlines else ""
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(char for char in value if char in allowed or unicodedata.category(char) not in ("Cc", "Cf"))


def validate_fields(schema, post, ignore=()):
    """Check submitted form data against a route's field schema.

    Returns (data, errors). data has every schema field: a string, or a list for multichoice ("" or [] when
    left blank). errors is a list of {"field", "code"} dicts, in schema order, then unknown fields.
    """
    data, errors = {}, []
    known = {field["name"] for field in schema} | set(ignore)
    for field in schema:
        name, field_type = field["name"], field["type"]
        keep_newlines = field_type not in _SINGLE_LINE_TYPES
        values = [_strip_control(value, keep_newlines).strip() for value in post.getlist(name)]
        max_length = field.get("max_length") or settings.INTAKE_PUBLIC_MAX_FIELD_LENGTH

        if field_type == "multichoice":
            # Unticked boxes send nothing, so blanks here are just noise; dict.fromkeys de-duplicates in order.
            values = list(dict.fromkeys(value for value in values if value))
            data[name] = values
            if field.get("required") and not values:
                errors.append({"field": name, "code": REQUIRED})
            elif any(len(value) > max_length for value in values):
                errors.append({"field": name, "code": TOO_LONG})
            elif any(value not in field["choices"] for value in values):
                errors.append({"field": name, "code": INVALID_CHOICE})
            continue

        # As QueryDict.get does, the last value wins if a field is sent twice, even when it is blank.
        value = values[-1] if values else ""
        data[name] = value
        if not value:
            if field.get("required"):
                errors.append({"field": name, "code": REQUIRED})
            continue
        if len(value) > max_length:
            errors.append({"field": name, "code": TOO_LONG})
        elif field_type == "email" and not _is_valid(validate_email, value):
            errors.append({"field": name, "code": INVALID_EMAIL})
        elif field_type == "url" and not _is_valid(_validate_url, value):
            errors.append({"field": name, "code": INVALID_URL})
        elif field_type == "choice" and value not in field["choices"]:
            errors.append({"field": name, "code": INVALID_CHOICE})

    # Field names are kept out of the response for unknown fields: they come from the request.
    if any(name not in known for name in post):
        errors.append({"field": None, "code": UNKNOWN_FIELD})
    return data, errors


def _is_valid(validator, value):
    try:
        validator(value)
    except ValidationError:
        return False
    return True


def wants_html(request):
    # Page scripts can't set Sec-Fetch-Mode: navigate, so it reliably means a plain form post.
    if request.headers.get("Sec-Fetch-Mode") == "navigate":
        return True
    return request.get_preferred_type(["application/json", "text/html"]) == "text/html"


def _with_query(url, **params):
    parts = urlsplit(url)
    query = f"{parts.query}&{urlencode(params)}" if parts.query else urlencode(params)
    return urlunsplit(parts._replace(query=query))


def success_response(request, route, request_id):
    if wants_html(request):
        if route.redirect_success:
            return _redirect(route.redirect_success, "ok", request_id)
        return _page(200, "Thank you", "Your submission has been received.", request_id)
    return _json(200, {"status": "ok", "request_id": str(request_id)}, request_id)


def error_response(request, route, error, request_id):
    """route is None when the form isn't (publicly) available, so nothing route-specific is used."""
    status, message = ERRORS[error.code]
    if wants_html(request):
        if route is not None and route.redirect_error:
            response = _redirect(route.redirect_error, error.code, request_id)
        else:
            response = _page(status, "Submission not sent", message, request_id)
    else:
        body = {"status": "error", "error": error.code, "message": message, "request_id": str(request_id), **error.extra}
        response = _json(status, body, request_id)
    if error.retry_after:
        response["Retry-After"] = str(error.retry_after)
    if error.code == "method_not_allowed":
        response["Allow"] = "POST, OPTIONS"
    return response


def _redirect(url, status_code, request_id):
    response = HttpResponse(status=303)
    response["Location"] = _with_query(url, status=status_code, request_id=str(request_id))
    response["X-Request-Id"] = str(request_id)
    return response


def _json(status, body, request_id):
    response = HttpResponse(json.dumps(body), status=status, content_type="application/json")
    response["X-Request-Id"] = str(request_id)
    return response


def _page(status, title, message, request_id):
    # Minimal and unbranded: escaped text only, no scripts, styles or external resources.
    html = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)}</title></head><body><h1>{escape(title)}</h1><p>{escape(message)}</p>"
        f"<p>Reference: {escape(str(request_id))}</p></body></html>"
    )
    response = HttpResponse(html, status=status, content_type="text/html; charset=utf-8")
    response["Content-Security-Policy"] = "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Request-Id"] = str(request_id)
    return response
