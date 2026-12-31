from urllib.parse import parse_qs, urlsplit

from django.core.cache import cache
from django.db import DatabaseError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

import pytest

from basket.contact.models import FormDelivery, FormDestination, FormRoute, FormSubmission

ORIGIN = "https://www.mozilla.org"
FIELDS = [
    {"name": "url", "type": "url", "required": True, "max_length": 2000},
    {"name": "category", "type": "multichoice", "required": True, "choices": ["charging", "logo", "domain"]},
    {"name": "product", "type": "choice", "required": True, "choices": ["firefox", "thunderbird", "other"]},
    {"name": "details", "type": "text", "max_length": 20},
    {"name": "email", "type": "email", "max_length": 255},
]
VALID = {"url": "https://example.com/fake", "category": ["logo", "domain"], "product": "firefox", "details": "line one\nline two", "email": ""}
JSON = {"HTTP_ACCEPT": "application/json"}
NAVIGATE = {"HTTP_SEC_FETCH_MODE": "navigate", "HTTP_ACCEPT": "text/html,application/xhtml+xml,*/*;q=0.8"}


@pytest.fixture
def route():
    route = FormRoute.objects.create(
        form_id="trademark-misuse-report",
        name="Trademark misuse report",
        active=True,
        created_by="dev@example.com",
        public=True,
        allowed_origins=[ORIGIN],
        fields=FIELDS,
        honeypot_field="office_fax",
        rate_limit="3/h",
        daily_cap=5,
    )
    FormDestination.objects.create(route=route, dest_type="gsheet", label="Sheet", config={"sheet_id": "s", "tab": "t"}, field_map={"url": "URL"})
    return route


@pytest.fixture
def delay(mocker):
    return mocker.patch("basket.contact.intake_tasks.deliver_to_gsheet.delay")


@pytest.fixture
def client():
    return Client()


def _url(form_id="trademark-misuse-report"):
    return reverse("intake.public", args=[form_id])


def _post(client, data=None, origin=ORIGIN, form_id="trademark-misuse-report", **headers):
    if origin is not None:
        headers["HTTP_ORIGIN"] = origin
    return client.post(_url(form_id), data=VALID if data is None else data, **headers)


def _error(response):
    assert response["Content-Type"] == "application/json"
    return response.json()["error"]


@pytest.mark.django_db
class TestAccepted:
    def test_stores_submission_and_queues_delivery(self, client, route, delay):
        response = _post(client, HTTP_REFERER="https://www.mozilla.org/en-US/about/legal/defend-mozilla-trademarks/", **JSON)

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        submission = FormSubmission.objects.get()
        assert str(submission.request_id) == body["request_id"] == response["X-Request-Id"]
        assert submission.payload == {
            "form_id": "trademark-misuse-report",
            "data": {
                "url": "https://example.com/fake",
                "category": ["logo", "domain"],
                "product": "firefox",
                "details": "line one\nline two",
                "email": "",
            },
            "source_url": "https://www.mozilla.org/en-US/about/legal/defend-mozilla-trademarks/",
        }
        assert submission.source_url.startswith(ORIGIN)
        delay.assert_called_once_with(submission.id, route.destinations.get().id)

    def test_cors_headers_for_allowed_origin(self, client, route, delay):
        response = _post(client, **JSON)
        assert response["Access-Control-Allow-Origin"] == ORIGIN
        assert "Origin" in response["Vary"]
        assert "X-Request-Id" in response["Access-Control-Expose-Headers"]
        assert "no-store" in response["Cache-Control"]

    def test_plain_form_post_redirects_to_success_page(self, client, route, delay):
        route.redirect_success = f"{ORIGIN}/en-US/thanks/?from=form"
        route.save()

        response = _post(client, **NAVIGATE)

        assert response.status_code == 303
        location = urlsplit(response["Location"])
        assert f"{location.scheme}://{location.netloc}{location.path}" == f"{ORIGIN}/en-US/thanks/"
        query = parse_qs(location.query)
        assert query["from"] == ["form"]
        assert query["status"] == ["ok"]
        assert query["request_id"] == [str(FormSubmission.objects.get().request_id)]

    def test_plain_form_post_without_redirect_gets_minimal_page(self, client, route, delay):
        response = _post(client, **NAVIGATE)
        assert response.status_code == 200
        assert response["Content-Type"].startswith("text/html")
        assert "default-src 'none'" in response["Content-Security-Policy"]
        assert response["X-Content-Type-Options"] == "nosniff"

    def test_accept_header_without_sec_fetch_mode_picks_html(self, client, route, delay):
        response = _post(client, HTTP_ACCEPT="text/html")
        assert response["Content-Type"].startswith("text/html")

    def test_defaults_to_json(self, client, route, delay):
        response = _post(client)
        assert response.json()["status"] == "ok"

    def test_dev_origin_only_when_allowed(self, client, route, delay, settings):
        route.dev_origins = ["http://localhost:8000"]
        route.save()

        settings.INTAKE_ALLOW_DEV_ORIGINS = False
        assert _post(client, origin="http://localhost:8000", **JSON).status_code == 404

        settings.INTAKE_ALLOW_DEV_ORIGINS = True
        assert _post(client, origin="http://localhost:8000", **JSON).status_code == 200

    def test_honeypot_fakes_success_and_stores_nothing(self, client, route, delay):
        response = _post(client, {**VALID, "office_fax": "555"}, **JSON)
        assert response.status_code == 200
        assert response.json()["status"] == "ok"
        assert not FormSubmission.objects.exists()
        delay.assert_not_called()

    def test_queueing_failure_marks_delivery_failed_but_accepts(self, client, route, delay):
        delay.side_effect = ConnectionError("redis down")
        response = _post(client, **JSON)
        assert response.status_code == 200
        delivery = FormDelivery.objects.get()
        assert delivery.status == "failed"
        assert "Could not queue" in delivery.error
        assert delivery.submission.status == "failed"


@pytest.mark.django_db
class TestNotFound:
    """Every configuration problem looks the same from outside."""

    def _assert_generic(self, response):
        assert response.status_code == 404
        body = response.json()
        assert body["error"] == "not_found"
        assert set(body) == {"status", "error", "message", "request_id"}
        assert "Access-Control-Allow-Origin" not in response

    def test_unknown_form(self, client, route):
        self._assert_generic(_post(client, form_id="nope", **JSON))

    def test_malformed_form_id(self, client, route):
        self._assert_generic(_post(client, form_id="not a slug!", **JSON))

    def test_inactive_form(self, client, route):
        route.active = False
        route.save()
        self._assert_generic(_post(client, **JSON))

    def test_non_public_form(self, client, route):
        route.public = False
        route.save()
        self._assert_generic(_post(client, **JSON))

    @pytest.mark.parametrize("origin", [None, "https://evil.example", "null", "https://www.mozilla.org.evil.example", "http://www.mozilla.org"])
    def test_origin_not_allowed(self, client, route, origin):
        self._assert_generic(_post(client, origin=origin, **JSON))

    def test_identical_bodies_apart_from_request_id(self, client, route):
        bodies = [_post(client, form_id="nope", **JSON).json(), _post(client, origin="https://evil.example", **JSON).json()]
        for body in bodies:
            body.pop("request_id")
        assert bodies[0] == bodies[1]

    def test_plain_form_post_never_redirects(self, client, route):
        route.redirect_error = f"{ORIGIN}/error/"
        route.save()
        response = _post(client, origin="https://evil.example", **NAVIGATE)
        assert response.status_code == 404
        assert "Location" not in response
        assert response["Content-Type"].startswith("text/html")

    def test_nothing_stored(self, client, route, delay):
        _post(client, origin="https://evil.example", **JSON)
        assert not FormSubmission.objects.exists()


@pytest.mark.django_db
class TestInvalid:
    def test_reports_field_errors_by_name_and_code(self, client, route):
        data = {"url": "not a url", "category": ["logo", "made-up"], "product": "", "details": "x" * 21, "email": "nope"}
        response = _post(client, data, **JSON)

        assert response.status_code == 400
        assert response.json()["fields"] == [
            {"field": "url", "code": "invalid_url"},
            {"field": "category", "code": "invalid_choice"},
            {"field": "product", "code": "required"},
            {"field": "details", "code": "too_long"},
            {"field": "email", "code": "invalid_email"},
        ]
        assert not FormSubmission.objects.exists()

    def test_unknown_field_name_is_not_echoed(self, client, route):
        response = _post(client, {**VALID, "<script>": "x"}, **JSON)
        assert response.status_code == 400
        assert response.json()["fields"] == [{"field": None, "code": "unknown_field"}]
        assert "script" not in response.content.decode()

    def test_files_rejected_when_route_takes_none(self, client, route):
        from django.core.files.uploadedfile import SimpleUploadedFile

        response = _post(client, {**VALID, "attachment": SimpleUploadedFile("a.png", b"\x89PNG\r\n\x1a\n")}, **JSON)
        assert response.status_code == 400
        assert _error(response) == "invalid_fields"

    def test_control_characters_stripped(self, client, route, delay):
        _post(client, {**VALID, "details": "a\x00b​c\r\nd"}, **JSON)
        assert FormSubmission.objects.get().payload["data"]["details"] == "abc\nd"

    def test_plain_form_post_redirects_to_error_page(self, client, route):
        route.redirect_error = f"{ORIGIN}/error/"
        route.save()
        response = _post(client, {**VALID, "url": ""}, **NAVIGATE)
        assert response.status_code == 303
        assert parse_qs(urlsplit(response["Location"]).query)["status"] == ["invalid_fields"]


@pytest.mark.django_db
class TestLimits:
    def test_body_too_large(self, client, route, settings):
        settings.INTAKE_PUBLIC_MAX_BODY_BYTES = 100
        response = _post(client, {**VALID, "details": "x" * 200}, **JSON)
        assert response.status_code == 413
        assert response.json()["error"] == "payload_too_large"
        assert response.json()["limit"] == 100

    def test_per_ip_rate_limit_counts_accepted_submissions_only(self, client, route, delay):
        for _ in range(3):
            assert _post(client, {**VALID, "url": ""}, **JSON).status_code == 400  # don't count
        for _ in range(3):
            assert _post(client, **JSON).status_code == 200

        response = _post(client, **JSON)
        assert response.status_code == 429
        assert response.json()["error"] == "rate_limited"
        assert 0 < int(response["Retry-After"]) <= 3600

    def test_per_ip_rate_limit_uses_client_ip(self, client, route, delay, settings):
        settings.TRUSTED_PROXY_COUNT = 1
        for i in range(3):
            assert _post(client, HTTP_X_FORWARDED_FOR=f"203.0.113.1, 35.191.0.{i}", **JSON).status_code == 200
        assert _post(client, HTTP_X_FORWARDED_FOR="203.0.113.1, 35.191.0.9", **JSON).status_code == 429
        assert _post(client, HTTP_X_FORWARDED_FOR="203.0.113.2, 35.191.0.9", **JSON).status_code == 200

    def test_daily_cap(self, client, route, delay):
        route.rate_limit = "60/h"
        route.daily_cap = 2
        route.save()
        assert _post(client, **JSON).status_code == 200
        assert _post(client, **JSON).status_code == 200

        response = _post(client, **JSON)
        assert response.status_code == 429
        assert 0 < int(response["Retry-After"]) <= 24 * 60 * 60

    def test_honeypot_counts_toward_ip_limit_but_not_daily_cap(self, client, route, delay):
        for _ in range(3):
            _post(client, {**VALID, "office_fax": "x"}, **JSON)
        assert _post(client, **JSON).status_code == 429
        assert cache.get(f"intake:public:daily:{route.form_id}:{timezone.now():%Y-%m-%d}") is None


@pytest.mark.django_db
class TestProtocol:
    def test_preflight_for_allowed_origin(self, client, route):
        response = client.options(_url(), HTTP_ORIGIN=ORIGIN, HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST")
        assert response.status_code == 204
        assert response["Access-Control-Allow-Origin"] == ORIGIN
        assert "POST" in response["Access-Control-Allow-Methods"]
        assert "Content-Type" in response["Access-Control-Allow-Headers"]

    def test_preflight_for_other_origin(self, client, route):
        response = client.options(_url(), HTTP_ORIGIN="https://evil.example", HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST")
        assert response.status_code == 404
        assert "Access-Control-Allow-Origin" not in response

    def test_django_cors_headers_does_not_handle_the_path(self, client, route):
        # Otherwise CORS_ALLOW_ALL_ORIGINS would answer for any origin.
        response = client.options(_url(), HTTP_ORIGIN="https://evil.example", HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST")
        assert response.get("Access-Control-Allow-Origin") != "*"

    def test_get_not_allowed(self, client, route):
        response = client.get(_url(), HTTP_ORIGIN=ORIGIN, **JSON)
        assert response.status_code == 405
        assert response.json()["error"] == "method_not_allowed"
        assert response["Allow"] == "POST, OPTIONS"

    @pytest.mark.parametrize("content_type", ["application/json", "text/plain"])
    def test_other_content_types_rejected(self, client, route, content_type):
        response = client.post(_url(), data='{"url": "https://example.com/"}', content_type=content_type, HTTP_ORIGIN=ORIGIN, **JSON)
        assert response.status_code == 415
        assert response.json()["error"] == "unsupported_media_type"
        assert not FormSubmission.objects.exists()

    def test_urlencoded(self, client, route, delay):
        from urllib.parse import urlencode

        body = urlencode({**VALID, "category": "logo"})
        response = client.post(_url(), data=body, content_type="application/x-www-form-urlencoded", HTTP_ORIGIN=ORIGIN, **JSON)
        assert response.status_code == 200

    def test_csrf_not_required(self, route, delay):
        response = _post(Client(enforce_csrf_checks=True), **JSON)
        assert response.status_code == 200

    def test_database_failure_is_temporarily_unavailable(self, client, route, mocker):
        mocker.patch("basket.contact.views.create_submission", side_effect=DatabaseError("gone"))
        mocker.patch("basket.contact.views.sentry_sdk.capture_exception")
        response = _post(client, **JSON)
        assert response.status_code == 503
        assert response.json()["error"] == "temporarily_unavailable"


@pytest.mark.django_db
class TestQuotaReservation:
    def test_failed_storage_gives_the_daily_slot_back(self, client, route, delay, mocker):
        route.daily_cap = 1
        route.save()
        mocker.patch("basket.contact.views.sentry_sdk.capture_exception")
        mocker.patch("basket.contact.views.create_submission", side_effect=DatabaseError("gone"))
        assert _post(client, **JSON).status_code == 503

        mocker.stopall()
        mocker.patch("basket.contact.intake_tasks.deliver_to_gsheet.delay")
        assert _post(client, **JSON).status_code == 200

    def test_reservation_is_checked_after_validation(self, client, route, delay):
        # Another request took the last slot between this one's early check and its reservation.
        route.daily_cap = 1
        route.save()
        key = f"intake:public:daily:{route.form_id}:{timezone.now():%Y-%m-%d}"
        from basket.contact.views import validate_fields as original_validate

        def validate_then_race(*args, **kwargs):
            cache.set(key, 1)
            return original_validate(*args, **kwargs)

        from unittest.mock import patch

        with patch("basket.contact.views.validate_fields", side_effect=validate_then_race):
            response = _post(client, **JSON)
        assert response.status_code == 429
        assert cache.get(key) == 1  # its own increment was undone
        assert not FormSubmission.objects.exists()


@pytest.mark.django_db
class TestFieldEdgeCases:
    def test_last_value_wins_even_when_blank(self, client, route):
        response = _post(client, {**VALID, "product": ["firefox", ""]}, **JSON)
        assert response.json()["fields"] == [{"field": "product", "code": "required"}]

    def test_multichoice_values_respect_max_length(self, client, route):
        route.fields = [*FIELDS[:1], {**FIELDS[1], "max_length": 4}, *FIELDS[2:]]
        route.save()
        response = _post(client, **JSON)  # "domain" is longer than 4
        assert response.json()["fields"] == [{"field": "category", "code": "too_long"}]

    def test_unsupported_charset_gets_the_error_contract(self, client, route):
        response = client.post(_url(), data="url=x", content_type="application/x-www-form-urlencoded; charset=iso-8859-1", HTTP_ORIGIN=ORIGIN, **JSON)
        assert response.status_code == 415
        assert response.json()["error"] == "unsupported_media_type"
        assert response["X-Request-Id"]
        assert response["Access-Control-Allow-Origin"] == ORIGIN
