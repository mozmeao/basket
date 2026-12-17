import json
import logging

from django.core.handlers.wsgi import WSGIHandler
from django.test import RequestFactory
from django.test.utils import override_settings

import pytest
import sentry_sdk
from sentry_sdk.transport import Transport

from basket.base.rq import get_queue, get_worker
from basket.base.tests.tasks import failing_email_job
from basket.news import views
from basket.settings import SENTRY_INIT_OPTIONS


class CapturingTransport(Transport):
    def __init__(self, options=None):
        super().__init__(options)
        self.items = []

    def capture_envelope(self, envelope):
        self.items.extend(envelope.items)


@pytest.fixture
def sentry_items():
    transport = CapturingTransport()
    sentry_sdk.init(dsn="https://public@sentry.invalid/1", transport=transport, **SENTRY_INIT_OPTIONS)
    yield transport.items
    sentry_sdk.get_client().close()
    # Back to the non-recording client UNITTEST runs with, so the integrations' class patches pass through in later tests.
    sentry_sdk.get_global_scope().set_client(None)


def _events(items):
    sentry_sdk.flush()
    return [item.get_event() for item in items if item.type == "event"]


def _without_source(event):
    # Source lines around the raise hold the test's own literals, not captured data.
    for value in (event.get("exception") or {}).get("values") or []:
        for frame in (value.get("stacktrace") or {}).get("frames") or []:
            for key in ("pre_context", "context_line", "post_context"):
                frame.pop(key, None)
    return event


def test_error_logs_become_events_and_nothing_goes_to_sentry_logs(sentry_items):
    log = logging.getLogger("basket.tests.sentry_config")
    log.setLevel(logging.INFO)
    log.info("info message")
    log.error("error message")

    events = _events(sentry_items)

    assert len(events) == 1
    assert "error message" in json.dumps(events[0])
    assert "info message" in json.dumps(events[0]["breadcrumbs"])
    assert not [item for item in sentry_items if item.type == "log"]


def test_disallowed_host_logs_send_no_event(sentry_items):
    logging.getLogger("django.security.DisallowedHost").error("Invalid HTTP_HOST header")

    assert _events(sentry_items) == []


def test_exception_locals_are_filtered_by_sensitive_key(sentry_items):
    def fail():
        email = "user@example.com"  # noqa: F841
        newsletter = "mozilla-foundation"  # noqa: F841
        raise ValueError("boom")

    try:
        fail()
    except ValueError:
        sentry_sdk.capture_exception()

    (event,) = _events(sentry_items)
    frame_vars = event["exception"]["values"][0]["stacktrace"]["frames"][-1]["vars"]
    assert "user@example.com" not in json.dumps(frame_vars)
    assert "mozilla-foundation" in frame_vars["newsletter"]


def test_capture_message_has_no_thread_stacktrace(sentry_items):
    email = "user@example.com"  # noqa: F841

    sentry_sdk.capture_message("hello")

    (event,) = _events(sentry_items)
    assert "threads" not in event
    assert "user@example.com" not in json.dumps(event)


@pytest.mark.django_db
@override_settings(RQ_IS_ASYNC=True)
def test_failed_rq_job_sends_no_job_args_or_call_string(sentry_items):
    queue = get_queue()
    queue.empty()
    job = failing_email_job.delay("user@example.com", to="kwarg-value")

    get_worker().work(burst=True)

    events = _events(sentry_items)
    queue.empty()
    assert job.is_failed
    rq_events = [event for event in events if "rq-job" in event.get("extra", {})]
    assert rq_events
    for event in rq_events:
        assert event["extra"]["rq-job"]["func"] == "basket.base.tests.tasks.failing_email_job"
        assert "args" not in event["extra"]["rq-job"]
        assert "kwargs" not in event["extra"]["rq-job"]
        assert "description" not in event["extra"]["rq-job"]
        assert "kwarg-value" not in json.dumps(event["extra"])
    assert "user@example.com" not in json.dumps(events)


@pytest.mark.django_db
@override_settings(RQ_IS_ASYNC=True)
def test_failed_rq_job_masks_email_in_kwarg_under_any_name(sentry_items):
    queue = get_queue()
    queue.empty()
    failing_email_job.delay("x", to="user@example.com")

    get_worker().work(burst=True)

    events = _events(sentry_items)
    queue.empty()
    assert events
    assert "user@example.com" not in json.dumps(events)


def test_email_in_renamed_local_is_masked(sentry_items):
    def fail():
        recipient = "user@example.com"  # noqa: F841
        raise ValueError("boom")

    try:
        fail()
    except ValueError:
        sentry_sdk.capture_exception()

    (event,) = _events(sentry_items)
    frame_vars = event["exception"]["values"][0]["stacktrace"]["frames"][-1]["vars"]
    assert "recipient" in frame_vars
    assert "user@example.com" not in json.dumps(_without_source(event))


def test_email_in_exception_message_is_masked(sentry_items):
    try:
        raise ValueError("bad address user@example.com")
    except ValueError:
        sentry_sdk.capture_exception()

    (event,) = _events(sentry_items)
    assert event["exception"]["values"][0]["value"].startswith("bad address ")
    assert "user@example.com" not in json.dumps(_without_source(event))


def test_email_in_breadcrumb_is_masked(sentry_items):
    sentry_sdk.add_breadcrumb(message="sent to user@example.com", data={"to": "user@example.com"})

    sentry_sdk.capture_message("hello")

    (event,) = _events(sentry_items)
    assert "sent to " in json.dumps(event["breadcrumbs"])
    assert "user@example.com" not in json.dumps(event)


@pytest.mark.django_db
def test_failed_request_sends_no_credentials_or_ip(sentry_items, monkeypatch):
    def boom(request, email):
        raise RuntimeError("boom")

    # A plain function, not a Mock, so no mock frames hold the call args.
    monkeypatch.setattr(views, "is_authorized", boom)
    request = RequestFactory().get(
        "/news/lookup-user/?email=user@example.com&api-key=QUERY-SECRET",
        secure=True,
        headers={
            "Authorization": "Bearer BEARER-SECRET",
            "X-Api-Key": "HEADER-SECRET",
            "X-Real-Ip": "203.0.113.9",
            "Cookie": "sessionid=COOKIE-SECRET",
        },
    )
    statuses = []

    # Sentry attaches headers in its WSGIHandler patch, which the test Client bypasses.
    response = WSGIHandler()(request.environ, lambda status, headers, exc_info=None: statuses.append(status))
    b"".join(response)
    response.close()

    assert statuses == ["500 Internal Server Error"]
    (event,) = _events(sentry_items)
    assert event["request"]["headers"]
    dumped = json.dumps(_without_source(event))
    for secret in ("user@example.com", "QUERY-SECRET", "BEARER-SECRET", "HEADER-SECRET", "203.0.113.9", "COOKIE-SECRET"):
        assert secret not in dumped
