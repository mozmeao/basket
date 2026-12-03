import json
from datetime import UTC
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

import requests
from urllib3.exceptions import ConnectTimeoutError

from basket import metrics

_REQUEST_TIMEOUT_SECONDS = 10
_TASK_SUBJECT_MAX_LENGTH = 255
_TASK_DESCRIPTION_MAX_LENGTH = 32000
_CHECKED_VALUES = {"true", "on", "yes", "1"}
# Flows wrap row-lock contention in CANNOT_INSERT_UPDATE_ACTIVATE_ENTITY, so these are matched anywhere in the body.
_RETRYABLE_ERROR_CODES = ("REQUEST_LIMIT_EXCEEDED", "UNABLE_TO_LOCK_ROW")
_UNCONFIRMED = "Salesforce did not confirm the create, so the Lead may exist: check Salesforce before resending"


class SalesforceError(Exception):
    pass  # permanent: the data, permissions or config must change before a resend


class SalesforceRetryableError(Exception):
    pass  # temporary: rate limit, server error or expired token


class SalesforceUnconfirmedError(SalesforceError):
    pass  # the create may have been saved, so a person checks Salesforce instead of RQ retrying


def _describe_error(status_code, text):
    # Codes and field names only: Salesforce error messages echo the submitted values.
    try:
        body = json.loads(text)
    except ValueError:
        body = []
    codes, fields = [], []
    for error in body if isinstance(body, list) else [body]:
        if isinstance(error, dict):
            codes += [str(error[key]) for key in ("errorCode", "error") if error.get(key)]  # REST API, or OAuth
            fields += [str(field) for field in error.get("fields") or []]
    message = f"Salesforce HTTP {status_code}: {', '.join(codes) or 'no error code'}"
    return f"{message} (fields: {', '.join(fields)})" if fields else message


def _raise_for(status_code, text):
    # Salesforce errors: https://developer.salesforce.com/docs/atlas.en-us.api_rest.meta/api_rest/errorcodes.htm
    message = _describe_error(status_code, text)
    if status_code in (401, 429) or status_code >= 500 or any(code in text for code in _RETRYABLE_ERROR_CODES):
        raise SalesforceRetryableError(message)
    raise SalesforceError(message)


def _salesforce_origin(url, name):
    # Rebuilt from the checked hostname, since userinfo tricks make requests connect elsewhere than urlparse reports.
    try:
        parsed = urlparse(url)
        host, port = parsed.hostname or "", parsed.port
    except ValueError:
        host, port = "", None
    if not url.startswith("https://") or "@" in url or "\\" in url or not host.endswith(".salesforce.com"):
        raise SalesforceError(f"{name} must be https://<domain>.my.salesforce.com")
    return f"https://{host}:{port}" if port else f"https://{host}"


def _send(method, url, creates=False, **kwargs):
    """Send a request, turning network errors into Salesforce errors."""
    try:
        return requests.request(method, url, timeout=_REQUEST_TIMEOUT_SECONDS, **kwargs)
    except requests.RequestException as exc:
        reason = getattr(exc.args[0], "reason", None) if exc.args else None
        reached = not isinstance(exc, requests.ConnectTimeout) and not isinstance(reason, ConnectTimeoutError)
        failure = f"Salesforce request failed: {type(exc).__name__}"
    # Raised outside the except block, so the requests frames holding the secret, token and Lead aren't chained.
    if creates and reached:
        raise SalesforceUnconfirmedError(f"{_UNCONFIRMED} ({failure})")
    raise SalesforceRetryableError(failure)


def _token_cache_key():
    return f"salesforce_token:{settings.SALESFORCE_DOMAIN_URL}:{settings.SALESFORCE_CLIENT_ID}"


def _get_token():
    """Get a client credentials token, as a dict with `access_token` and `instance_url`."""
    token = cache.get(_token_cache_key())
    if token:
        return token

    if not (settings.SALESFORCE_DOMAIN_URL and settings.SALESFORCE_CLIENT_ID and settings.SALESFORCE_CLIENT_SECRET):
        raise SalesforceError("Salesforce is not configured")

    # The client secret is sent here, so only to a Salesforce host over TLS.
    domain = _salesforce_origin(settings.SALESFORCE_DOMAIN_URL, "SALESFORCE_DOMAIN_URL")
    response = _send(
        "POST",
        f"{domain}/services/oauth2/token",
        data={
            "grant_type": "client_credentials",
            "client_id": settings.SALESFORCE_CLIENT_ID,
            "client_secret": settings.SALESFORCE_CLIENT_SECRET,
        },
    )
    if response.status_code != 200:
        _raise_for(response.status_code, response.text)

    body = response.json()
    # The token and Lead data go to instance_url, so it gets the same check.
    token = {"access_token": body["access_token"], "instance_url": _salesforce_origin(body["instance_url"], "Salesforce's instance_url")}
    cache.set(_token_cache_key(), token, timeout=settings.SALESFORCE_TOKEN_CACHE_SECONDS)
    return token


def _request(method, path, json=None, creates=False):
    """Call the Salesforce REST API and return the JSON response."""
    for _attempt in range(2):
        token = _get_token()
        response = _send(
            method,
            f"{token['instance_url']}/services/data/v{settings.SALESFORCE_API_VERSION}{path}",
            creates=creates,
            headers={"Authorization": f"Bearer {token['access_token']}"},
            json=json,
        )
        metrics.incr("contact.salesforce.request", tags=[f"method:{method}", f"status_code:{response.status_code}"])
        if response.status_code != 401:
            break
        # Expired or revoked (sessions can time out before the cache does), so retry once with a fresh token.
        cache.delete(_token_cache_key())

    # A gateway error can come back after Salesforce saved the records.
    if creates and response.status_code in (502, 504):
        raise SalesforceUnconfirmedError(f"{_UNCONFIRMED} (HTTP {response.status_code})")
    if response.status_code != 200:
        _raise_for(response.status_code, response.text)
    try:
        return response.json()
    except ValueError:
        pass
    # Raised outside the except block so the decoder's frames, holding the response text, aren't chained.
    if creates:
        raise SalesforceUnconfirmedError(f"{_UNCONFIRMED} (unreadable response)")
    raise SalesforceRetryableError("Salesforce returned an unreadable response")


def describe_lead_fields(names=()):
    """Describe each Lead field by API name (label, type, length, active picklist values), cached as long as the token."""
    key = f"salesforce_lead_fields:{settings.SALESFORCE_DOMAIN_URL}:{settings.SALESFORCE_API_VERSION}"
    fields = cache.get(key)
    missing = fields is not None and not {name.lower() for name in names} <= {name.lower() for name in fields}
    # A missing field is fetched again so one just added shows up, but once per window so a typo can't refetch every time.
    if fields is None or (missing and cache.add(f"{key}:refetched", True, timeout=settings.SALESFORCE_TOKEN_CACHE_SECONDS)):
        fields = {
            field["name"]: {
                "label": field["label"],
                "type": field["type"],
                "length": field.get("length") or 0,
                "values": [value["value"] for value in field.get("picklistValues") or [] if value.get("active")],
            }
            for field in _request("GET", "/sobjects/Lead/describe")["fields"]
        }
        cache.set(key, fields, timeout=settings.SALESFORCE_TOKEN_CACHE_SECONDS)
    return fields


def missing_lead_fields(names, fields):
    """The names that aren't Lead fields the integration user can see."""
    known = {name.lower() for name in fields}
    return [name for name in names if name.lower() not in known]


def sample_lead_values(field_map, email):
    """Valid form values for the mapped Lead fields that reject free text, for the admin test submission."""
    fields = _by_name(describe_lead_fields(field_map.values()))
    samples = {"email": email, "boolean": True, "date": timezone.now().date().isoformat(), "double": 1, "int": 1, "currency": 1, "percent": 1}
    values = {}
    for form_field, vendor_field in field_map.items():
        field = fields.get(vendor_field.lower())
        if field and field["values"]:
            values[form_field] = field["values"][0]
        elif field and field["type"] in samples:
            values[form_field] = samples[field["type"]]
    return values


def create_lead_with_task(lead_fields, task_fields):
    """
    Create a Lead and a Task on it in one all-or-none Composite request, and return their ids.

    The duplicate rule header saves the Lead when an Allow rule flags it; a Block rule still rejects it.
    https://developer.salesforce.com/docs/atlas.en-us.api_rest.meta/api_rest/resources_composite_composite.htm
    """
    sobjects = f"/services/data/v{settings.SALESFORCE_API_VERSION}/sobjects"
    body = _request(
        "POST",
        "/composite",
        json={
            "allOrNone": True,
            "compositeRequest": [
                {
                    "method": "POST",
                    "url": f"{sobjects}/Lead",
                    "referenceId": "lead",
                    "body": lead_fields,
                    "httpHeaders": {"Sforce-Duplicate-Rule-Header": "allowSave=true"},
                },
                {"method": "POST", "url": f"{sobjects}/Task", "referenceId": "task", "body": {**task_fields, "WhoId": "@{lead.id}"}},
            ],
        },
        creates=True,
    )

    # Composite answers 200 even when a subrequest fails; the others then report PROCESSING_HALTED.
    try:
        results = body["compositeResponse"]
        failures = [result for result in results if result["httpStatusCode"] >= 400]
        ids = {result["referenceId"]: result["body"]["id"] for result in results if not failures}
    except (KeyError, TypeError, AttributeError):
        failures, ids = None, {}
    if failures:
        failure = next((result for result in failures if "PROCESSING_HALTED" not in json.dumps(result["body"])), failures[0])
        _raise_for(failure["httpStatusCode"], json.dumps(failure["body"]))

    # A 200 we can't read may still have created both records, so it isn't retried.
    if "lead" not in ids or "task" not in ids:
        raise SalesforceUnconfirmedError(f"{_UNCONFIRMED} (unreadable response)")
    return ids["lead"], ids["task"]


def _by_name(fields):
    # Salesforce field names are case-insensitive.
    return {name.lower(): field for name, field in fields.items()}


def _is_checked(value):
    return str(value).strip().lower() in _CHECKED_VALUES


def to_vendor_value(value):
    """Converts a form value to a Salesforce one; multi-select values are semicolon separated."""
    if isinstance(value, list):
        return ";".join(str(item) for item in value)
    return value


def merge_fields(fields, overrides):
    """Merges Salesforce fields so the overrides win, matching names case-insensitively as Salesforce does."""
    names = {name.lower() for name in overrides}
    return {**{name: value for name, value in fields.items() if name.lower() not in names}, **overrides}


def to_vendor_lead(data, field_map, static_fields, fields):
    """
    Converts form data to Lead fields.

    Mapped values win over static ones, blank values are left out, checkbox fields get true or false,
    and text is cut to the field's length, since Salesforce rejects longer values outright.
    """
    described = _by_name(fields)
    mapped = {}
    for form_field, vendor_field in field_map.items():
        value = data.get(form_field)
        if value in (None, ""):
            continue
        field = described.get(vendor_field.lower(), {})
        if field.get("type") == "boolean":
            mapped[vendor_field] = _is_checked(value)
            continue
        value = to_vendor_value(value)
        length = field.get("length")
        mapped[vendor_field] = value[:length] if isinstance(value, str) and length else value
    return merge_fields(static_fields or {}, mapped)


def to_vendor_timestamps(data, timestamp_fields, received_at, fields):
    """Sets each Salesforce date or datetime field to when the submission was received, if its form checkbox was ticked."""
    types = {name: field["type"] for name, field in _by_name(fields).items()}
    utc = received_at.astimezone(UTC)
    return {
        vendor_field: utc.strftime("%Y-%m-%dT%H:%M:%SZ") if types.get(vendor_field.lower()) == "datetime" else utc.date().isoformat()
        for form_field, vendor_field in (timestamp_fields or {}).items()
        if _is_checked(data.get(form_field))
    }


def to_vendor_task(subject, data, field_map, timestamps, fields, source_url, submission_id):
    """Converts form data to Task fields, describing each submitted value and timestamp under its Salesforce field label."""
    labels = {name: field["label"] for name, field in _by_name(fields).items()}
    lines = [
        f"{labels.get(vendor_field.lower(), vendor_field)}: {to_vendor_value(data[form_field])}"
        for form_field, vendor_field in field_map.items()
        if data.get(form_field) not in (None, "")
    ]
    lines += [f"{labels.get(vendor_field.lower(), vendor_field)}: {value}" for vendor_field, value in timestamps.items()]
    if source_url:
        lines.append(f"Source URL: {source_url}")
    lines.append(f"Basket submission ID: {submission_id}")

    return {
        "Subject": subject[:_TASK_SUBJECT_MAX_LENGTH],
        "Status": "Completed",
        "ActivityDate": timezone.now().date().isoformat(),
        "Description": "\n".join(lines)[:_TASK_DESCRIPTION_MAX_LENGTH],
    }
