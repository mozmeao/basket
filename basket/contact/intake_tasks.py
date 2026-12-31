import json

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials

from basket.base.decorators import rq_task
from basket.base.rq import sentry_capture

from .backends.intake_email import build_message, is_permanent_error
from .backends.salesforce import (
    SalesforceError,
    create_lead_with_task,
    describe_lead_fields,
    merge_fields,
    missing_lead_fields,
    to_vendor_lead,
    to_vendor_task,
    to_vendor_timestamps,
)
from .models import FormDelivery, FormDestination, FormSubmission

_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
_VALUES_URL = "https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{range}"
_REQUEST_TIMEOUT_SECONDS = 10
_ERROR_MAX_LENGTH = 2000


def _get_session() -> AuthorizedSession:
    credentials = Credentials.from_service_account_info(
        json.loads(settings.GOOGLE_SHEETS_CONTACT_CREDENTIALS_JSON),
        scopes=_SCOPES,
    )
    return AuthorizedSession(credentials)


def _quote_tab(tab: str) -> str:
    # A1 notation needs tab names with spaces quoted; embedded quotes are doubled.
    return "'" + tab.replace("'", "''") + "'"


def _fetch_header_row(session: AuthorizedSession, sheet_id: str, tab: str) -> list:
    url = _VALUES_URL.format(spreadsheet_id=sheet_id, range=f"{_quote_tab(tab)}!1:1")
    response = session.get(url, timeout=_REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    rows = response.json().get("values", [])
    return rows[0] if rows else []


def _fetch_row_count(session: AuthorizedSession, sheet_id: str, tab: str) -> int:
    url = _VALUES_URL.format(spreadsheet_id=sheet_id, range=_quote_tab(tab))
    response = session.get(url, timeout=_REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    return len(response.json().get("values", []))


def _fetch_row(session: AuthorizedSession, sheet_id: str, tab: str, row_number: int) -> list:
    url = _VALUES_URL.format(spreadsheet_id=sheet_id, range=f"{_quote_tab(tab)}!{row_number}:{row_number}")
    response = session.get(url, timeout=_REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    rows = response.json().get("values", [])
    return rows[0] if rows else []


def _trim(cells: list) -> list:
    # Sheets omits trailing empty cells, so compare rows with those trimmed.
    cells = [str(cell) for cell in cells]
    while cells and cells[-1] == "":
        cells.pop()
    return cells


def _claim_row(session: AuthorizedSession, delivery: FormDelivery, sheet_id: str, tab: str) -> int:
    if delivery.row_number is not None:
        return delivery.row_number

    with transaction.atomic():
        destination = FormDestination.objects.select_for_update().get(pk=delivery.destination_id)
        delivery.refresh_from_db(fields=["row_number"])
        if delivery.row_number is not None:  # claimed by a concurrent attempt while we waited
            return delivery.row_number
        # Under the lock so concurrent claims see each other's writes; skip rows claimed but not yet written.
        existing_rows = _fetch_row_count(session, sheet_id, tab)
        reserved = (
            FormDelivery.objects.filter(destination=destination, row_number__isnull=False)
            .exclude(status="delivered")
            .aggregate(highest=Max("row_number"))["highest"]
        )
        delivery.row_number = max(existing_rows, reserved or 0) + 1
        # Unused; kept current for the admin and old pods mid-deploy.
        destination.next_row = delivery.row_number + 1
        destination.save(update_fields=["next_row"])
        delivery.save(update_fields=["row_number"])
    return delivery.row_number


def _build_row(data: dict, field_map: dict, headers: list) -> list:
    if not field_map:
        return []

    positions = {}
    for field, header in field_map.items():
        try:
            index = headers.index(header)
        except ValueError:
            raise ValueError(f"header {header!r} not found in the destination's sheet header row -- check field_map") from None
        value = data.get(field, "")
        # Multichoice fields are lists, which Sheets rejects as a cell value.
        positions[index] = ", ".join(str(item) for item in value) if isinstance(value, list) else value

    width = max(positions) + 1
    return [positions.get(i, "") for i in range(width)]


def _write_row(session: AuthorizedSession, sheet_id: str, tab: str, row_number: int, row: list) -> None:
    # Explicit row, not values:append, which misplaces rows when the header row has gaps.
    url = _VALUES_URL.format(spreadsheet_id=sheet_id, range=f"{_quote_tab(tab)}!A{row_number}")
    response = session.put(url, params={"valueInputOption": "RAW"}, json={"values": [row]}, timeout=_REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()


def _record_outcome(delivery: FormDelivery, status: str, error="", **fields) -> None:
    # Locked so concurrent destination tasks can't race on the rollup. Lock order is always the delivery, then its
    # submission, as in the Salesforce and email tasks and in purge_intake_submissions, so they can't deadlock.
    with transaction.atomic():
        FormDelivery.objects.select_for_update().filter(pk=delivery.pk).exists()
        submission = FormSubmission.objects.select_for_update().get(pk=delivery.submission_id)
        delivery.status = status
        # Some exceptions (e.g. ConnectionRefusedError()) have no message; the type still helps an admin.
        message = str(error) or (type(error).__name__ if isinstance(error, BaseException) else "")
        delivery.error = message[:_ERROR_MAX_LENGTH]
        delivery.updated_at = timezone.now()
        for name, value in fields.items():
            setattr(delivery, name, value)
        delivery.save(update_fields=["status", "error", "updated_at", *fields])
        statuses = set(submission.deliveries.values_list("status", flat=True))
        if "failed" in statuses:
            submission.status = "failed"
        elif statuses == {"delivered"}:
            submission.status = "delivered"
        else:
            submission.status = "queued"
        submission.save(update_fields=["status"])


@rq_task
def deliver_to_gsheet(submission_id, destination_id):
    submission = FormSubmission.objects.get(pk=submission_id)
    destination = FormDestination.objects.get(pk=destination_id)
    delivery, _created = FormDelivery.objects.get_or_create(submission=submission, destination=destination)
    # A late RQ retry after a resend already delivered it would otherwise write a second row.
    if delivery.status == "delivered":
        return

    try:
        session = _get_session()
        sheet_id = destination.config["sheet_id"]
        tab = destination.config["tab"]
        headers = _fetch_header_row(session, sheet_id, tab)
        row = _build_row(submission.payload["data"], destination.field_map, headers)
        is_retry = delivery.row_number is not None
        row_number = _claim_row(session, delivery, sheet_id, tab)
        existing = _trim(_fetch_row(session, sheet_id, tab, row_number))
        # Keep the row if it holds our data, or is empty and not stranded past the end by deletions.
        stranded = is_retry and not existing and row_number > _fetch_row_count(session, sheet_id, tab) + 1
        if not (existing == _trim(row) or (not existing and not stranded)):
            FormDelivery.objects.filter(pk=delivery.pk).update(row_number=None)
            delivery.row_number = None
            row_number = _claim_row(session, delivery, sheet_id, tab)
        _write_row(session, sheet_id, tab, row_number, row)
    except Exception as exc:
        _record_outcome(delivery, "failed", error=exc)
        raise

    _record_outcome(delivery, "delivered")


@rq_task
def deliver_to_salesforce(submission_id, destination_id):
    submission = FormSubmission.objects.get(pk=submission_id)
    destination = FormDestination.objects.get(pk=destination_id)
    FormDelivery.objects.get_or_create(submission=submission, destination=destination)

    retry = None
    # Locked through the call so an RQ retry and an admin resend can't both create a Lead.
    with transaction.atomic():
        delivery = FormDelivery.objects.select_for_update().get(submission=submission, destination=destination)
        if delivery.status == "delivered":
            return

        try:
            data = submission.payload["data"]
            config = destination.config
            subject = config.get("task_subject") or f"Form submission: {submission.route.name}"
            timestamp_fields = config.get("timestamp_fields", {})
            names = [*destination.field_map.values(), *timestamp_fields.values()]
            fields = describe_lead_fields(names)
            # A typo, or a field hidden from the integration user, fails every delivery until the config changes.
            missing = missing_lead_fields(names, fields)
            if missing:
                raise SalesforceError(f"Lead fields not found, or hidden from the Salesforce integration user: {', '.join(missing)}")
            timestamps = to_vendor_timestamps(data, timestamp_fields, submission.received_at, fields)
            lead_id, _task_id = create_lead_with_task(
                merge_fields(to_vendor_lead(data, destination.field_map, config.get("static_fields"), fields), timestamps),
                to_vendor_task(subject, data, destination.field_map, timestamps, fields, submission.source_url, submission.id),
            )
        except SalesforceError as exc:
            sentry_capture(exc, "failed")
            _record_outcome(delivery, "failed", error=exc)
            return
        except Exception as exc:
            _record_outcome(delivery, "failed", error=exc)
            retry = exc
        else:
            _record_outcome(delivery, "delivered", external_id=lead_id)

    # Raised after commit so the failed status isn't rolled back.
    if retry is not None:
        raise retry


@rq_task
def deliver_to_email(submission_id, destination_id):
    submission = FormSubmission.objects.select_related("route").get(pk=submission_id)
    destination = FormDestination.objects.get(pk=destination_id)
    FormDelivery.objects.get_or_create(submission=submission, destination=destination)

    retry = None
    # Locked through the send so an RQ retry and an admin resend can't both send it.
    with transaction.atomic():
        delivery = FormDelivery.objects.select_for_update().get(submission=submission, destination=destination)
        if delivery.status == "delivered":
            return

        try:
            build_message(submission, destination).send()
        except Exception as exc:
            _record_outcome(delivery, "failed", error=exc)
            if is_permanent_error(exc):
                sentry_capture(exc, "failed")
            else:
                retry = exc
        else:
            _record_outcome(delivery, "delivered")

    # Raised after commit so the failed status isn't rolled back.
    if retry is not None:
        raise retry


DELIVERY_TASKS = {"gsheet": deliver_to_gsheet, "salesforce": deliver_to_salesforce, "email": deliver_to_email}
