import json
import time

from django.urls import reverse

import pytest

from basket import errors
from basket.contact.models import FormDestination, FormRoute, FormSubmission
from basket.contact.tests.conftest import sign_intake_body as _sign
from basket.news.models import APIUser
from basket.news.tests.api import _TestAPIBase


@pytest.mark.django_db
class TestIntakeAPI(_TestAPIBase):
    def setup_method(self, method):
        super().setup_method(method)
        self.method = "POST"
        self.test_maintenance_mode = False
        self.url = reverse("api.v1:intake.submit")
        self.api_user = APIUser.objects.create(name="springfield", enabled=True, allowed_form_ids=["enterprise-contact"])
        self.route = FormRoute.objects.create(form_id="enterprise-contact", name="Enterprise Contact", active=True, created_by="dev@example.com")
        FormDestination.objects.create(
            route=self.route,
            dest_type="gsheet",
            label="Sheet",
            config={"sheet_id": "sheet-id", "tab": "Responses"},
            field_map={"email": "Email"},
            active=True,
        )

    def _post(self, body_dict, api_key=None, sign_ts=None, sign_body=None):
        body = json.dumps(body_dict).encode()
        key = api_key if api_key is not None else self.api_user.api_key
        ts, sig = _sign(self.api_user, sign_body if sign_body is not None else body, timestamp=sign_ts)
        return self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            headers={"X-Api-Key": key, "X-Basket-Signature": f"t={ts},v1={sig}"},
        )

    def valid_request(self):
        return self._post({"form_id": "enterprise-contact", "data": {"email": "a@b.com"}})

    def test_valid_submission_queues_and_enqueues_task(self, mocker):
        mock_delay = mocker.patch("basket.contact.intake_tasks.deliver_to_gsheet.delay")
        resp = self.valid_request()
        assert resp.status_code == 200
        assert resp.json() == {"status": "queued"}
        mock_delay.assert_called_once()

    def test_bad_api_key_returns_generic_401(self):
        resp = self._post({"form_id": "enterprise-contact", "data": {}}, api_key="nope")
        assert resp.status_code == 401
        assert resp.json() == {"status": "error", "detail": "unauthorized", "code": errors.BASKET_AUTH_ERROR}

    def test_missing_api_key_header_returns_generic_401(self):
        # ninja calls authenticate() with key=None, so this still gets our custom body.
        body = json.dumps({"form_id": "enterprise-contact", "data": {}}).encode()
        ts, sig = _sign(self.api_user, body)
        resp = self.client.post(self.url, data=body, content_type="application/json", headers={"X-Basket-Signature": f"t={ts},v1={sig}"})
        assert resp.status_code == 401
        assert resp.json() == {"status": "error", "detail": "unauthorized", "code": errors.BASKET_AUTH_ERROR}

    def test_bad_signature_returns_generic_401(self):
        resp = self._post({"form_id": "enterprise-contact", "data": {}}, sign_body=b"different-body")
        assert resp.status_code == 401
        assert resp.json() == {"status": "error", "detail": "unauthorized", "code": errors.BASKET_AUTH_ERROR}

    def test_stale_signature_returns_generic_401(self, settings):
        stale_ts = int(time.time()) - settings.INTAKE_SIGNATURE_TOLERANCE_SECONDS - 1
        resp = self._post({"form_id": "enterprise-contact", "data": {}}, sign_ts=stale_ts)
        assert resp.status_code == 401

    def test_form_id_outside_allowed_list_returns_403(self):
        resp = self._post({"form_id": "not-allowed", "data": {}})
        assert resp.status_code == 403
        assert resp.json()["detail"] == "form_id not permitted for this api user"

    def test_unknown_form_id_returns_404(self):
        self.api_user.allowed_form_ids = []
        self.api_user.save()
        resp = self._post({"form_id": "does-not-exist", "data": {}})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "unknown or inactive form_id"

    def test_inactive_route_returns_404(self):
        self.route.active = False
        self.route.save()
        resp = self.valid_request()
        assert resp.status_code == 404

    def test_inactive_destinations_are_not_enqueued(self, mocker):
        mock_delay = mocker.patch("basket.contact.intake_tasks.deliver_to_gsheet.delay")
        FormDestination.objects.filter(route=self.route).update(active=False)
        resp = self.valid_request()
        assert resp.status_code == 200
        mock_delay.assert_not_called()

    def test_creates_a_queued_delivery_per_active_destination(self, mocker):
        mocker.patch("basket.contact.intake_tasks.deliver_to_gsheet.delay")
        config = {"sheet_id": "sheet-id", "tab": "Responses"}
        FormDestination.objects.create(route=self.route, dest_type="gsheet", label="Second", config=config, field_map={"email": "Email"}, active=True)
        FormDestination.objects.create(route=self.route, dest_type="gsheet", label="Off", config=config, field_map={"email": "Email"}, active=False)

        self.valid_request()

        submission = FormSubmission.objects.get(route=self.route)
        assert set(submission.deliveries.values_list("destination__label", "status")) == {("Sheet", "queued"), ("Second", "queued")}

    def test_each_destination_is_enqueued_on_its_own_task(self, mocker):
        gsheet_delay = mocker.patch("basket.contact.intake_tasks.deliver_to_gsheet.delay")
        salesforce_delay = mocker.patch("basket.contact.intake_tasks.deliver_to_salesforce.delay")
        salesforce = FormDestination.objects.create(
            route=self.route,
            dest_type="salesforce",
            label="Salesforce",
            config={},
            field_map={"email": "Email", "last_name": "LastName", "company": "Company"},
            active=True,
        )
        sheet = FormDestination.objects.get(route=self.route, dest_type="gsheet")

        resp = self.valid_request()

        assert resp.status_code == 200
        submission = FormSubmission.objects.get(route=self.route)
        gsheet_delay.assert_called_once_with(submission.id, sheet.id)
        salesforce_delay.assert_called_once_with(submission.id, salesforce.id)
        assert set(submission.deliveries.values_list("destination__dest_type", flat=True)) == {"gsheet", "salesforce"}

    def test_destinations_with_an_unknown_type_are_ignored(self, mocker):
        mocker.patch("basket.contact.intake_tasks.deliver_to_gsheet.delay")
        FormDestination.objects.create(route=self.route, dest_type="webhook", label="Old", config={}, field_map={}, active=True)

        self.valid_request()

        submission = FormSubmission.objects.get(route=self.route)
        assert set(submission.deliveries.values_list("destination__dest_type", flat=True)) == {"gsheet"}

    def test_submission_is_recorded_with_raw_payload(self, mocker):
        mocker.patch("basket.contact.intake_tasks.deliver_to_gsheet.delay")
        self.valid_request()
        submission = FormSubmission.objects.get(route=self.route)
        assert submission.status == "queued"
        assert submission.payload["data"]["email"] == "a@b.com"

    def test_long_source_url_within_schema_limit_is_saved(self, mocker):
        # Real-world URLs with tracking params routinely exceed 200 chars -- the
        # schema (2000) and FormSubmission.source_url (also 2000) need to agree, or
        # this fails at the database layer instead of returning a clean validation error.
        mocker.patch("basket.contact.intake_tasks.deliver_to_gsheet.delay")
        long_url = "https://example.com/?" + "utm_param=value&" * 20
        assert 200 < len(long_url) <= 2000
        resp = self._post({"form_id": "enterprise-contact", "data": {}, "source_url": long_url})
        assert resp.status_code == 200
        submission = FormSubmission.objects.get(route=self.route)
        assert submission.source_url == long_url

    def test_replayed_request_returns_generic_401(self):
        # _post/_sign would compute a fresh timestamp+signature each call, so replaying
        # requires literally resending the same body and headers, not just resubmitting.
        body = json.dumps({"form_id": "enterprise-contact", "data": {"email": "a@b.com"}}).encode()
        ts, sig = _sign(self.api_user, body)
        headers = {"X-Api-Key": self.api_user.api_key, "X-Basket-Signature": f"t={ts},v1={sig}"}

        first = self.client.post(self.url, data=body, content_type="application/json", headers=headers)
        assert first.status_code == 200

        second = self.client.post(self.url, data=body, content_type="application/json", headers=headers)
        assert second.status_code == 401
        assert second.json() == {"status": "error", "detail": "unauthorized", "code": errors.BASKET_AUTH_ERROR}
