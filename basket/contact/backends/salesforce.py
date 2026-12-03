import json
from datetime import UTC
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

import requests

from basket import metrics

_REQUEST_TIMEOUT_SECONDS = 10
_TASK_SUBJECT_MAX_LENGTH = 255
_TASK_DESCRIPTION_MAX_LENGTH = 32000
_CHECKED_VALUES = {"true", "on", "yes", "1"}


class SalesforceError(Exception):
    pass  # permanent: the data, permissions or config must change before a resend


class SalesforceRetryableError(Exception):
    pass  # temporary: rate limit, server error or expired token


def _raise_for(status_code, message):
    # Salesforce errors: https://developer.salesforce.com/docs/atlas.en-us.api_rest.meta/api_rest/errorcodes.htm
    if status_code in (401, 429) or status_code >= 500 or "REQUEST_LIMIT_EXCEEDED" in message:
        raise SalesforceRetryableError(message)
    raise SalesforceError(message)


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
    domain = urlparse(settings.SALESFORCE_DOMAIN_URL)
    if domain.scheme != "https" or not (domain.hostname or "").endswith(".salesforce.com"):
        raise SalesforceError("SALESFORCE_DOMAIN_URL must be https://<domain>.my.salesforce.com")

    response = requests.post(
        f"https://{domain.netloc}/services/oauth2/token",
        data={
            "grant_type": "client_credentials",
            "client_id": settings.SALESFORCE_CLIENT_ID,
            "client_secret": settings.SALESFORCE_CLIENT_SECRET,
        },
        timeout=_REQUEST_TIMEOUT_SECONDS,
    )
    if response.status_code != 200:
        _raise_for(response.status_code, response.text)

    body = response.json()
    token = {"access_token": body["access_token"], "instance_url": body["instance_url"]}
    cache.set(_token_cache_key(), token, timeout=settings.SALESFORCE_TOKEN_CACHE_SECONDS)
    return token


def _request(method, path, json=None):
    """Call the Salesforce REST API and return the JSON response."""
    token = _get_token()
    response = requests.request(
        method,
        f"{token['instance_url']}/services/data/v{settings.SALESFORCE_API_VERSION}{path}",
        headers={"Authorization": f"Bearer {token['access_token']}"},
        json=json,
        timeout=_REQUEST_TIMEOUT_SECONDS,
    )
    metrics.incr("contact.salesforce.request", tags=[f"method:{method}", f"status_code:{response.status_code}"])
    if response.status_code == 401:
        # Expired or revoked, so the retry fetches a fresh token.
        cache.delete(_token_cache_key())
    if response.status_code != 200:
        _raise_for(response.status_code, response.text)
    return response.json()


def describe_lead_fields(names=()):
    """Describe each Lead field by API name (label, type, active picklist values), cached as long as the token."""
    key = f"salesforce_lead_fields:{settings.SALESFORCE_DOMAIN_URL}:{settings.SALESFORCE_API_VERSION}"
    fields = cache.get(key)
    # Fetched again when a needed field is missing, so one just added or shared shows up straight away.
    if fields is None or not {name.lower() for name in names} <= {name.lower() for name in fields}:
        fields = {
            field["name"]: {
                "label": field["label"],
                "type": field["type"],
                "values": [value["value"] for value in field.get("picklistValues") or [] if value.get("active")],
            }
            for field in _request("GET", "/sobjects/Lead/describe")["fields"]
        }
        cache.set(key, fields, timeout=settings.SALESFORCE_TOKEN_CACHE_SECONDS)
    return fields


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
    )

    # Composite answers 200 even when a subrequest fails; the others then report PROCESSING_HALTED.
    results = body["compositeResponse"]
    failures = [result for result in results if result["httpStatusCode"] >= 400]
    if failures:
        failure = next((result for result in failures if "PROCESSING_HALTED" not in json.dumps(result["body"])), failures[0])
        _raise_for(failure["httpStatusCode"], json.dumps(failure["body"]))

    ids = {result["referenceId"]: result["body"]["id"] for result in results}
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


def to_vendor_lead(data, field_map, static_fields, fields):
    """Converts form data to Lead fields; mapped values win over static ones, blank values are left out, and checkbox fields get true or false."""
    types = {name: field["type"] for name, field in _by_name(fields).items()}
    lead = dict(static_fields or {})
    for form_field, vendor_field in field_map.items():
        value = data.get(form_field)
        if value in (None, ""):
            continue
        # Salesforce field names are case-insensitive, so drop a static fallback spelled differently.
        lead = {name: static for name, static in lead.items() if name.lower() != vendor_field.lower()}
        lead[vendor_field] = _is_checked(value) if types.get(vendor_field.lower()) == "boolean" else to_vendor_value(value)
    return lead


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
