from django.core.exceptions import ValidationError
from django.db.models import ProtectedError

import pytest

from basket.contact.intake_tasks import DELIVERY_TASKS
from basket.contact.models import DEST_TYPES, STATUS, FormDelivery, FormDestination, FormRoute, FormSubmission

GSHEET_CONFIG = {"sheet_id": "abc", "tab": "Responses"}


@pytest.fixture
def route():
    return FormRoute.objects.create(form_id="enterprise-contact", name="Enterprise Contact", created_by="dev@example.com")


@pytest.mark.django_db
class TestFormRoute:
    def test_defaults_to_inactive(self, route):
        assert route.active is False

    def test_form_id_must_be_unique(self, route):
        with pytest.raises(Exception):  # noqa: B017 -- IntegrityError, backend-dependent
            FormRoute.objects.create(form_id="enterprise-contact", name="Duplicate", created_by="dev@example.com")

    def test_str(self, route):
        assert str(route) == "Enterprise Contact (enterprise-contact)"

    def test_retention_defaults_to_90_days(self, route):
        assert route.retention_days == 90
        route.full_clean()

    @pytest.mark.parametrize("days", [0, 366])
    def test_retention_outside_limits_rejected(self, route, days, settings):
        settings.INTAKE_MAX_RETENTION_DAYS = 365
        route.retention_days = days
        with pytest.raises(ValidationError) as exc:
            route.full_clean()
        assert "retention_days" in exc.value.message_dict


@pytest.mark.django_db
class TestFormDestination:
    def test_defaults_to_active(self, route):
        dest = FormDestination.objects.create(route=route, dest_type="gsheet", label="Sheet", config={}, field_map={})
        assert dest.active is True

    def test_offered_types_all_have_a_delivery_task(self):
        # A type without a task would silently enqueue nothing.
        assert [dest_type for dest_type, _label in DEST_TYPES] == ["gsheet", "salesforce", "email"]
        assert {dest_type for dest_type, _label in DEST_TYPES} == set(DELIVERY_TASKS)

    def test_deleting_route_cascades_to_destinations(self, route):
        dest = FormDestination.objects.create(route=route, dest_type="gsheet", label="Sheet", config={}, field_map={})
        route.delete()
        assert not FormDestination.objects.filter(pk=dest.pk).exists()

    def test_str(self, route):
        dest = FormDestination.objects.create(route=route, dest_type="gsheet", label="Sheet", config={}, field_map={})
        assert str(dest) == "Sheet (gsheet)"

    def test_clean_accepts_header_text(self, route):
        dest = FormDestination(
            route=route, dest_type="gsheet", label="Sheet", config=GSHEET_CONFIG, field_map={"email": "Business Email", "first_name": "First Name"}
        )
        dest.clean()  # should not raise

    def test_clean_rejects_empty_string_values(self, route):
        dest = FormDestination(route=route, dest_type="gsheet", label="Sheet", config=GSHEET_CONFIG, field_map={"email": "  "})
        with pytest.raises(ValidationError):
            dest.clean()

    def test_clean_rejects_non_string_values(self, route):
        dest = FormDestination(route=route, dest_type="gsheet", label="Sheet", config=GSHEET_CONFIG, field_map={"email": 1})
        with pytest.raises(ValidationError):
            dest.clean()

    def test_clean_does_not_crash_when_field_map_is_none(self, route):
        dest = FormDestination(route=route, dest_type="gsheet", label="Sheet", config=GSHEET_CONFIG, field_map=None)
        dest.clean()  # should not raise

    def test_clean_accepts_complete_gsheet_config(self, route):
        dest = FormDestination(
            route=route, dest_type="gsheet", label="Sheet", config={"sheet_id": "abc", "tab": "Responses"}, field_map={"email": "Email"}
        )
        dest.clean()  # should not raise

    def test_clean_rejects_gsheet_config_missing_tab(self, route):
        # Regression: used to pass, then fail every delivery with KeyError: 'tab'.
        dest = FormDestination(route=route, dest_type="gsheet", label="Sheet", config={"sheet_id": "abc"}, field_map={"email": "Email"})
        with pytest.raises(ValidationError, match="tab"):
            dest.clean()

    def test_clean_rejects_blank_or_non_string_config_values(self, route):
        dest = FormDestination(route=route, dest_type="gsheet", label="Sheet", config={"sheet_id": 123, "tab": " "}, field_map={"email": "Email"})
        with pytest.raises(ValidationError, match="sheet_id, tab"):
            dest.clean()

    def test_clean_rejects_non_dict_config(self, route):
        dest = FormDestination(route=route, dest_type="gsheet", label="Sheet", config=["abc"], field_map={"email": "Email"})
        with pytest.raises(ValidationError):
            dest.clean()

    def test_clean_rejects_non_dict_field_map(self, route):
        # Must be a ValidationError, not an AttributeError from .items().
        dest = FormDestination(route=route, dest_type="gsheet", label="Sheet", config=GSHEET_CONFIG, field_map=["email"])
        with pytest.raises(ValidationError):
            dest.clean()

    def test_clean_rejects_duplicate_mapped_headers(self, route):
        dest = FormDestination(
            route=route, dest_type="gsheet", label="Sheet", config=GSHEET_CONFIG, field_map={"email": "Contact", "phone": "Contact"}
        )
        with pytest.raises(ValidationError):
            dest.clean()

    def test_full_clean_rejects_an_empty_gsheet_config(self, route):
        # config may be blank for Salesforce, so gsheet must still catch {}.
        dest = FormDestination(route=route, dest_type="gsheet", label="Sheet", config={}, field_map={"email": "Email"})
        with pytest.raises(ValidationError, match="sheet_id, tab"):
            dest.full_clean()


SALESFORCE_CONFIG = {}
SALESFORCE_FIELD_MAP = {"email": "Email", "last_name": "LastName", "company": "Company"}


@pytest.mark.django_db
class TestSalesforceDestination:
    def make(self, route, config=None, field_map=None):
        return FormDestination(
            route=route,
            dest_type="salesforce",
            label="Salesforce",
            config=SALESFORCE_CONFIG if config is None else config,
            field_map=SALESFORCE_FIELD_MAP if field_map is None else field_map,
        )

    def test_accepts_a_complete_config(self, route):
        self.make(route).clean()  # should not raise

    def test_accepts_optional_static_fields_and_task_subject(self, route):
        config = {"static_fields": {"LeadSource": "Web"}, "task_subject": "Web form"}
        self.make(route, config=config).clean()  # should not raise

    def test_company_can_come_from_static_fields(self, route):
        config = {"static_fields": {"Company": "[not provided]"}}
        self.make(route, config=config, field_map={"email": "Email", "last_name": "LastName"}).clean()  # should not raise

    def test_required_lead_fields_are_matched_case_insensitively(self, route):
        self.make(route, field_map={"last_name": "lastname", "company": "COMPANY"}).clean()  # should not raise

    @pytest.mark.parametrize("config", [["email"], "email", 1])
    def test_rejects_non_dict_config(self, route, config):
        with pytest.raises(ValidationError, match="JSON object"):
            self.make(route, config=config).clean()

    def test_rejects_a_missing_required_lead_field_even_with_an_empty_config(self, route):
        with pytest.raises(ValidationError, match="Company"):
            self.make(route, config={}, field_map={"last_name": "LastName"}).clean()

    @pytest.mark.parametrize("static_fields", [["Company"], "Company", {"Company": 1}])
    def test_rejects_bad_static_fields(self, route, static_fields):
        with pytest.raises(ValidationError, match="static_fields"):
            self.make(route, config={"static_fields": static_fields}).clean()

    @pytest.mark.parametrize("task_subject", ["", "  ", 1])
    def test_rejects_bad_task_subject(self, route, task_subject):
        with pytest.raises(ValidationError, match="task_subject"):
            self.make(route, config={"task_subject": task_subject}).clean()

    def test_accepts_timestamp_fields(self, route):
        self.make(route, config={"timestamp_fields": {"opt_in": "Website_Terms_Accepted_Date__c"}}).clean()  # should not raise

    @pytest.mark.parametrize("timestamp_fields", [["opt_in"], "opt_in", {"opt_in": ""}, {"opt_in": 1}])
    def test_rejects_bad_timestamp_fields(self, route, timestamp_fields):
        with pytest.raises(ValidationError, match="timestamp_fields"):
            self.make(route, config={"timestamp_fields": timestamp_fields}).clean()

    @pytest.mark.parametrize(("missing", "field_map"), [("LastName", {"company": "Company"}), ("Company", {"last_name": "LastName"})])
    def test_rejects_a_field_map_missing_a_required_lead_field(self, route, missing, field_map):
        with pytest.raises(ValidationError, match=missing):
            self.make(route, field_map=field_map).clean()

    def test_rejects_duplicate_salesforce_fields(self, route):
        with pytest.raises(ValidationError, match="unique"):
            self.make(route, field_map={**SALESFORCE_FIELD_MAP, "other_email": "Email"}).clean()

    @pytest.mark.parametrize("field_map", [["email"], []])
    def test_rejects_non_dict_field_map(self, route, field_map):
        with pytest.raises(ValidationError, match="Salesforce field names"):
            self.make(route, config={"static_fields": {"LastName": "x", "Company": "x"}}, field_map=field_map).clean()

    def test_rejects_an_empty_list_config(self, route):
        with pytest.raises(ValidationError, match="JSON object"):
            self.make(route, config=[]).clean()

    def test_duplicate_salesforce_fields_are_matched_case_insensitively(self, route):
        with pytest.raises(ValidationError, match="unique"):
            self.make(route, field_map={**SALESFORCE_FIELD_MAP, "other_email": "email"}).clean()

    def test_empty_config_and_field_map_give_a_validation_error_not_a_crash(self, route):
        # full_clean() calls clean() even after required-field errors.
        with pytest.raises(ValidationError, match="LastName, Company"):
            self.make(route, config={}, field_map={}).clean()

    def test_full_clean_accepts_an_empty_config(self, route):
        # Every config key is optional; JSONField treats {} as blank.
        self.make(route, config={}).full_clean()  # should not raise


@pytest.mark.django_db
class TestFormDelivery:
    def test_new_delivery_has_no_salesforce_ids_or_error(self, route):
        submission = FormSubmission.objects.create(route=route, payload={})
        destination = FormDestination.objects.create(route=route, dest_type="gsheet", label="Sheet", config={}, field_map={})
        delivery = FormDelivery.objects.create(submission=submission, destination=destination)
        assert (delivery.external_id, delivery.error) == ("", "")


@pytest.mark.django_db
class TestFormSubmission:
    def test_defaults_to_queued(self, route):
        submission = FormSubmission.objects.create(route=route, payload={})
        assert submission.status == "queued"

    def test_no_partial_state(self):
        # v1 deliberately dropped "partial" -- each destination's task sets status
        # directly to delivered/failed. See the module-level comment on STATUS.
        assert STATUS == [("queued", "queued"), ("delivered", "delivered"), ("failed", "failed")]

    def test_deleting_route_with_submissions_is_protected(self, route):
        # Submissions are an audit trail -- a route must not be deletable out from
        # under one, unlike destinations which cascade freely.
        FormSubmission.objects.create(route=route, payload={})
        with pytest.raises(ProtectedError):
            route.delete()

    def test_str(self, route):
        submission = FormSubmission.objects.create(route=route, payload={})
        assert str(submission) == f"enterprise-contact @ {submission.received_at:%Y-%m-%d %H:%M}"


PUBLIC = {
    "public": True,
    "allowed_origins": ["https://www.mozilla.org"],
    "fields": [{"name": "email", "type": "email", "required": True}, {"name": "product", "type": "choice", "choices": ["firefox"]}],
}


@pytest.mark.django_db
class TestFormRoutePublicValidation:
    def _route(self, **overrides):
        return FormRoute(form_id="public-form", name="Public", created_by="dev@example.com", **{**PUBLIC, **overrides})

    def _errors(self, **overrides):
        with pytest.raises(ValidationError) as exc:
            self._route(**overrides).full_clean()
        return exc.value.message_dict

    def test_valid_public_route(self):
        self._route(
            honeypot_field="office_fax",
            redirect_success="https://www.mozilla.org/en-US/thanks/",
            redirect_error="https://www.mozilla.org/en-US/error/",
            rate_limit="5/h",
            daily_cap=200,
            dev_origins=["http://localhost:8000"],
        ).full_clean()

    def test_signed_only_route_needs_no_public_settings(self):
        FormRoute(form_id="signed", name="Signed", created_by="dev@example.com").full_clean()

    def test_public_needs_origins_and_fields(self):
        errors = self._errors(allowed_origins=[], fields=[])
        assert set(errors) == {"allowed_origins", "fields"}

    @pytest.mark.parametrize(
        "origin",
        [
            "http://www.mozilla.org",
            "https://www.mozilla.org/",
            "https://www.mozilla.org/path",
            "https://WWW.mozilla.org",
            "www.mozilla.org",
            7,
            "https://[",
        ],
    )
    def test_allowed_origins_must_be_exact_https_origins(self, origin):
        assert "allowed_origins" in self._errors(allowed_origins=[origin])

    def test_dev_origins_may_use_http(self):
        self._route(dev_origins=["http://localhost:8000"]).full_clean()
        assert "dev_origins" in self._errors(dev_origins=["ftp://localhost"])

    @pytest.mark.parametrize("url", ["https://evil.example/thanks/", "https://www.mozilla.org.evil.example/", "http://www.mozilla.org/x"])
    def test_redirects_must_be_on_an_allowed_origin(self, url):
        assert "redirect_success" in self._errors(redirect_success=url)

    def test_redirect_may_use_a_dev_origin(self):
        self._route(dev_origins=["http://localhost:8000"], redirect_error="http://localhost:8000/error/").full_clean()

    @pytest.mark.parametrize(
        "fields",
        [
            {"email": "email"},
            [{"type": "text"}],
            [{"name": "bad name", "type": "text"}],
            [{"name": "a", "type": "text"}, {"name": "a", "type": "text"}],
            [{"name": "a", "type": "number"}],
            [{"name": "a", "type": "text", "required": "yes"}],
            [{"name": "a", "type": "text", "max_length": 0}],
            [{"name": "a", "type": "text", "max_length": 10001}],
            [{"name": "a", "type": "text", "max_length": True}],
            [{"name": "a", "type": "choice"}],
            [{"name": "a", "type": "multichoice", "choices": []}],
            [{"name": "a", "type": "choice", "choices": [""]}],
            [{"name": "a", "type": "text", "choices": ["x"]}],
            [{"name": "a", "type": "text", "label": "A"}],
            [{"name": "office_fax", "type": "text"}],
        ],
    )
    def test_field_schema_problems(self, fields):
        assert "fields" in self._errors(fields=fields, honeypot_field="office_fax")

    @pytest.mark.parametrize("rate", ["5", "5/x", "five/h", "61/h", "2/m", "5/0h"])
    def test_rate_limit_format_and_ceiling(self, rate, settings):
        settings.INTAKE_PUBLIC_MAX_RATE_LIMIT = "60/h"
        assert "rate_limit" in self._errors(rate_limit=rate)

    def test_rate_limit_with_multiplier(self, settings):
        settings.INTAKE_PUBLIC_MAX_RATE_LIMIT = "60/h"
        self._route(rate_limit="10/15m").full_clean()

    @pytest.mark.parametrize("cap", [0, 10001])
    def test_daily_cap_limits(self, cap, settings):
        settings.INTAKE_PUBLIC_MAX_DAILY_CAP = 10000
        assert "daily_cap" in self._errors(daily_cap=cap)

    def test_honeypot_name(self):
        assert "honeypot_field" in self._errors(honeypot_field="not ok")

    def test_effective_limits_fall_back_to_settings(self, settings):
        settings.INTAKE_PUBLIC_RATE_LIMIT = "7/h"
        settings.INTAKE_PUBLIC_DAILY_CAP = 77
        route = self._route()
        assert (route.effective_rate_limit, route.effective_daily_cap) == ("7/h", 77)
        route.rate_limit, route.daily_cap = "1/h", 1
        assert (route.effective_rate_limit, route.effective_daily_cap) == ("1/h", 1)

    def test_malformed_redirect_url_is_a_validation_error(self):
        assert "redirect_success" in self._errors(redirect_success="https://[")


@pytest.mark.django_db
class TestFieldMapBlanks:
    def test_email_may_list_every_field(self, route, settings):
        settings.INTAKE_EMAIL_ALLOWED_RECIPIENT_DOMAINS = ["mozilla.com"]
        FormDestination(route=route, dest_type="email", label="E", config={"to": ["a@mozilla.com"], "subject": "S"}, field_map={}).full_clean()

    @pytest.mark.parametrize("field_map", [{}, [], "Email"])
    def test_gsheet_needs_a_mapping(self, route, field_map):
        with pytest.raises(ValidationError) as exc:
            FormDestination(route=route, dest_type="gsheet", label="S", config=GSHEET_CONFIG, field_map=field_map).full_clean()
        assert "field_map" in exc.value.message_dict
