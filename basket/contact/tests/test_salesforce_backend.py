import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

from django.core.cache import cache

import pytest
import requests
import requests_mock

from basket.contact.backends import salesforce as sf
from basket.contact.backends.salesforce import (
    create_lead_with_task,
    describe_lead_fields,
    merge_fields,
    missing_lead_fields,
    sample_lead_values,
    to_vendor_lead,
    to_vendor_task,
    to_vendor_timestamps,
)

DOMAIN = "https://test.my.salesforce.com"
TOKEN_URL = f"{DOMAIN}/services/oauth2/token"
INSTANCE = "https://instance.my.salesforce.com"
COMPOSITE_URL = f"{INSTANCE}/services/data/v68.0/composite"
DESCRIBE_URL = f"{INSTANCE}/services/data/v68.0/sobjects/Lead/describe"
CREATED = {
    "compositeResponse": [
        {"referenceId": "lead", "httpStatusCode": 201, "body": {"id": "00Q1", "success": True}},
        {"referenceId": "task", "httpStatusCode": 201, "body": {"id": "00T1", "success": True}},
    ]
}


@pytest.fixture(autouse=True)
def configured(settings):
    settings.SALESFORCE_DOMAIN_URL = DOMAIN
    settings.SALESFORCE_CLIENT_ID = "client-id"
    settings.SALESFORCE_CLIENT_SECRET = "client-secret"
    settings.SALESFORCE_API_VERSION = "68.0"
    settings.SALESFORCE_TOKEN_CACHE_SECONDS = 1800
    return settings


@pytest.fixture
def api():
    with requests_mock.mock() as m:
        m.register_uri("POST", TOKEN_URL, json={"access_token": "tok", "instance_url": INSTANCE})
        m.register_uri("POST", COMPOSITE_URL, json=CREATED)
        yield m


def create():
    return create_lead_with_task({"LastName": "Doe"}, {"Subject": "Hi"})


def calls(m, url):
    return [request for request in m.request_history if request.url == url]


class TestCreateLeadWithTask:
    def test_sends_one_all_or_none_composite_request_with_the_duplicate_header(self, api):
        assert create() == ("00Q1", "00T1")
        assert calls(api, COMPOSITE_URL)[0].headers["Authorization"] == "Bearer tok"
        assert api.last_request.json() == {
            "allOrNone": True,
            "compositeRequest": [
                {
                    "method": "POST",
                    "url": "/services/data/v68.0/sobjects/Lead",
                    "referenceId": "lead",
                    "body": {"LastName": "Doe"},
                    "httpHeaders": {"Sforce-Duplicate-Rule-Header": "allowSave=true"},
                },
                {
                    "method": "POST",
                    "url": "/services/data/v68.0/sobjects/Task",
                    "referenceId": "task",
                    "body": {"Subject": "Hi", "WhoId": "@{lead.id}"},
                },
            ],
        }

    def test_subrequest_failure_raises_the_real_error_not_the_halted_one(self, api):
        api.register_uri(
            "POST",
            COMPOSITE_URL,
            json={
                "compositeResponse": [
                    {"referenceId": "lead", "httpStatusCode": 400, "body": [{"errorCode": "DUPLICATES_DETECTED"}]},
                    {"referenceId": "task", "httpStatusCode": 400, "body": [{"errorCode": "PROCESSING_HALTED"}]},
                ]
            },
        )
        with pytest.raises(sf.SalesforceError, match="DUPLICATES_DETECTED"):
            create()

    @pytest.mark.parametrize(
        ("status_code", "body", "exception"),
        [
            (400, '[{"errorCode": "REQUIRED_FIELD_MISSING"}]', sf.SalesforceError),
            (403, '[{"errorCode": "INSUFFICIENT_ACCESS"}]', sf.SalesforceError),
            (404, "[]", sf.SalesforceError),
            (403, '[{"errorCode": "REQUEST_LIMIT_EXCEEDED"}]', sf.SalesforceRetryableError),
            (429, "[]", sf.SalesforceRetryableError),
            (503, "[]", sf.SalesforceRetryableError),
        ],
    )
    def test_errors_are_permanent_or_retryable(self, api, status_code, body, exception):
        api.register_uri("POST", COMPOSITE_URL, status_code=status_code, text=body)
        with pytest.raises(exception):
            create()
        assert len(calls(api, COMPOSITE_URL)) == 1  # RQ owns retries

    def test_error_messages_keep_codes_and_fields_but_not_the_submitted_values(self, api):
        # Salesforce echoes submitted values in its messages, and these errors go to Sentry.
        api.register_uri(
            "POST",
            COMPOSITE_URL,
            json={
                "compositeResponse": [
                    {
                        "referenceId": "lead",
                        "httpStatusCode": 400,
                        "body": [{"errorCode": "INVALID_EMAIL_ADDRESS", "message": "Email: invalid email address: a@b", "fields": ["Email"]}],
                    },
                    {"referenceId": "task", "httpStatusCode": 400, "body": [{"errorCode": "PROCESSING_HALTED", "message": "halted"}]},
                ]
            },
        )
        with pytest.raises(sf.SalesforceError) as error:
            create()
        assert str(error.value) == "Salesforce HTTP 400: INVALID_EMAIL_ADDRESS (fields: Email)"

    def test_a_body_that_is_not_json_is_left_out_of_the_message(self, api):
        api.register_uri("POST", COMPOSITE_URL, status_code=503, text="<html>a@b.com</html>")
        with pytest.raises(sf.SalesforceRetryableError) as error:
            create()
        assert str(error.value) == "Salesforce HTTP 503: no error code"

    @pytest.mark.parametrize(
        "error",
        [
            {"errorCode": "UNABLE_TO_LOCK_ROW", "message": "unable to obtain exclusive access to this record"},
            {"errorCode": "CANNOT_INSERT_UPDATE_ACTIVATE_ENTITY", "message": "Flow failed: UNABLE_TO_LOCK_ROW, unable to obtain exclusive access"},
        ],
    )
    def test_row_lock_contention_is_retryable(self, api, error):
        api.register_uri(
            "POST",
            COMPOSITE_URL,
            json={"compositeResponse": [{"referenceId": "lead", "httpStatusCode": 400, "body": [error]}]},
        )
        with pytest.raises(sf.SalesforceRetryableError):
            create()

    @pytest.mark.parametrize("status_code", [502, 504])
    def test_a_gateway_error_on_the_create_is_unconfirmed_not_retried(self, api, status_code):
        # The gateway can give up after Salesforce saved the records.
        api.register_uri("POST", COMPOSITE_URL, status_code=status_code, text="")
        with pytest.raises(sf.SalesforceUnconfirmedError, match="check Salesforce before resending"):
            create()

    @pytest.mark.parametrize("exception", [requests.ReadTimeout, requests.ConnectionError])
    def test_a_network_error_after_sending_the_create_is_unconfirmed(self, api, exception):
        api.register_uri("POST", COMPOSITE_URL, exc=exception)
        with pytest.raises(sf.SalesforceUnconfirmedError) as error:
            create()
        # Not chained, so the requests frames holding the token and Lead stay out of Sentry.
        assert error.value.__cause__ is None
        assert error.value.__context__ is None

    @pytest.mark.parametrize(
        "response",
        [
            {"text": "<html>not json</html>"},
            {"json": {}},
            {"json": {"compositeResponse": [{"referenceId": "lead", "httpStatusCode": 201, "body": {"id": "00Q1"}}]}},
            {"json": {"compositeResponse": [{"referenceId": "lead", "httpStatusCode": 201, "body": {}}]}},
            {"json": {"compositeResponse": "unexpected"}},
        ],
    )
    def test_an_unreadable_success_on_the_create_is_unconfirmed_not_retried(self, api, response):
        # Salesforce answered 200, so the records may exist.
        api.register_uri("POST", COMPOSITE_URL, status_code=200, **response)
        with pytest.raises(sf.SalesforceUnconfirmedError, match="unreadable response") as error:
            create()
        assert error.value.__context__ is None

    def test_an_unreadable_success_reading_is_retryable(self, api):
        api.register_uri("GET", DESCRIBE_URL, status_code=200, text="not json")
        with pytest.raises(sf.SalesforceRetryableError, match="unreadable response"):
            describe_lead_fields()

    def test_a_connect_timeout_on_the_create_is_retryable(self, api):
        # The request never reached Salesforce.
        api.register_uri("POST", COMPOSITE_URL, exc=requests.ConnectTimeout)
        with pytest.raises(sf.SalesforceRetryableError):
            create()

    def test_a_network_error_reading_is_retryable(self, api):
        api.register_uri("GET", DESCRIBE_URL, exc=requests.ReadTimeout)
        with pytest.raises(sf.SalesforceRetryableError) as error:
            describe_lead_fields()
        assert error.value.__context__ is None

    def test_a_network_error_getting_the_token_is_retryable_and_not_chained(self, api):
        api.register_uri("POST", TOKEN_URL, exc=requests.ConnectionError)
        with pytest.raises(sf.SalesforceRetryableError) as error:
            create()
        assert error.value.__context__ is None
        assert "client-secret" not in str(error.value)


class TestLeadFields:
    def test_describes_each_field_and_is_cached(self, api):
        api.register_uri(
            "GET",
            DESCRIBE_URL,
            json={
                "fields": [
                    {"name": "FirstName", "label": "First Name", "type": "string"},
                    {"name": "Priorities__c", "label": "Firefox Enterprise Priorities", "type": "multipicklist"},
                ]
            },
        )

        assert describe_lead_fields() == {
            "FirstName": {"label": "First Name", "type": "string", "length": 0, "values": []},
            "Priorities__c": {"label": "Firefox Enterprise Priorities", "type": "multipicklist", "length": 0, "values": []},
        }
        describe_lead_fields()
        assert len(calls(api, DESCRIBE_URL)) == 1

    def test_is_fetched_again_when_a_needed_field_is_missing_from_the_cache(self, api):
        api.register_uri(
            "GET",
            DESCRIBE_URL,
            [
                {"json": {"fields": [{"name": "FirstName", "label": "First Name", "type": "string"}]}},
                {
                    "json": {
                        "fields": [
                            {"name": "FirstName", "label": "First Name", "type": "string"},
                            {"name": "Terms_At__c", "label": "Terms", "type": "datetime"},
                        ]
                    }
                },
            ],
        )

        describe_lead_fields(["FirstName"])
        assert list(describe_lead_fields(["firstname"])) == ["FirstName"]
        assert len(calls(api, DESCRIBE_URL)) == 1  # cached, matched regardless of case

        assert describe_lead_fields(["Terms_At__c"])["Terms_At__c"]["type"] == "datetime"
        assert len(calls(api, DESCRIBE_URL)) == 2

    def test_a_field_salesforce_does_not_have_is_refetched_once_per_window(self, api):
        # A typo or a hidden field would otherwise refetch on every delivery.
        api.register_uri("GET", DESCRIBE_URL, json={"fields": [{"name": "FirstName", "label": "First Name", "type": "string"}]})

        for _ in range(5):
            describe_lead_fields(["FirstName", "Gone__c"])

        assert len(calls(api, DESCRIBE_URL)) == 2

    def test_keeps_each_fields_length(self, api):
        api.register_uri("GET", DESCRIBE_URL, json={"fields": [{"name": "FirstName", "label": "First Name", "type": "string", "length": 40}]})
        assert describe_lead_fields()["FirstName"]["length"] == 40

    def test_missing_lead_fields_are_matched_case_insensitively(self):
        assert missing_lead_fields(["firstname", "Gone__c"], {"FirstName": {}}) == ["Gone__c"]

    def test_errors_use_the_same_handling(self, api):
        api.register_uri("GET", DESCRIBE_URL, status_code=503, text="[]")
        with pytest.raises(sf.SalesforceRetryableError):
            describe_lead_fields()


class TestSampleLeadValues:
    def test_gives_values_salesforce_accepts_and_leaves_text_fields_alone(self, api):
        api.register_uri(
            "GET",
            DESCRIBE_URL,
            json={
                "fields": [
                    {"name": "FirstName", "label": "First Name", "type": "string", "picklistValues": []},
                    {"name": "Email", "label": "Email", "type": "email", "picklistValues": []},
                    {
                        "name": "Priorities__c",
                        "label": "Firefox Enterprise Priorities",
                        "type": "multipicklist",
                        "picklistValues": [{"value": "old", "active": False}, {"value": "security", "active": True}],
                    },
                    {"name": "Seats__c", "label": "Seats", "type": "double", "picklistValues": []},
                ]
            },
        )

        field_map = {"first_name": "FirstName", "work_email": "email", "priorities": "Priorities__c", "seats": "Seats__c", "unknown": "Gone__c"}
        assert sample_lead_values(field_map, "t@example.invalid") == {"work_email": "t@example.invalid", "priorities": "security", "seats": 1}


class TestToken:
    def test_requested_with_client_credentials_and_cached(self, api):
        create()
        create()

        assert len(calls(api, TOKEN_URL)) == 1
        assert parse_qs(calls(api, TOKEN_URL)[0].text) == {
            "grant_type": ["client_credentials"],
            "client_id": ["client-id"],
            "client_secret": ["client-secret"],
        }

    def test_rejected_token_is_replaced_and_the_request_sent_once_more(self, api):
        # Sessions can time out before the cached token does.
        api.register_uri("POST", COMPOSITE_URL, [{"status_code": 401, "text": "[]"}, {"json": CREATED}])

        assert create() == ("00Q1", "00T1")
        assert len(calls(api, TOKEN_URL)) == 2
        assert len(calls(api, COMPOSITE_URL)) == 2

    def test_a_token_rejected_twice_is_retryable(self, api):
        api.register_uri("POST", COMPOSITE_URL, status_code=401, text="[]")

        with pytest.raises(sf.SalesforceRetryableError):
            create()
        assert len(calls(api, COMPOSITE_URL)) == 2

    def test_cache_key_is_scoped_to_the_org_and_app(self, api, configured):
        create()
        configured.SALESFORCE_DOMAIN_URL = "https://other.my.salesforce.com"
        assert cache.get(sf._token_cache_key()) is None

    def test_bad_credentials_are_permanent(self, api):
        api.register_uri("POST", TOKEN_URL, status_code=400, json={"error": "invalid_client"})
        with pytest.raises(sf.SalesforceError, match="invalid_client"):
            create()

    @pytest.mark.parametrize("missing", ["SALESFORCE_DOMAIN_URL", "SALESFORCE_CLIENT_ID", "SALESFORCE_CLIENT_SECRET"])
    def test_not_configured_is_permanent(self, configured, missing):
        setattr(configured, missing, "")
        with pytest.raises(sf.SalesforceError, match="not configured"):
            create()

    @pytest.mark.parametrize(
        "url",
        [
            "http://test.my.salesforce.com",
            "https://evil.test",
            "https://salesforce.com.evil.test",
            # urlparse reports the Salesforce host, but requests connects to evil.test.
            "https://evil.test\\@x.my.salesforce.com",
            "https://user:pass@x.my.salesforce.com",
        ],
    )
    def test_secret_is_only_sent_to_a_salesforce_host_over_https(self, configured, url):
        configured.SALESFORCE_DOMAIN_URL = url
        with requests_mock.mock() as m, pytest.raises(sf.SalesforceError, match="must be https"):
            create()
        assert m.call_count == 0

    def test_the_token_is_only_sent_to_a_salesforce_instance_url(self, api):
        api.register_uri("POST", TOKEN_URL, json={"access_token": "tok", "instance_url": "https://evil.test"})

        with pytest.raises(sf.SalesforceError, match="instance_url"):
            create()
        assert not calls(api, COMPOSITE_URL)

    def test_the_domain_is_rebuilt_from_its_hostname_and_port(self, configured):
        configured.SALESFORCE_DOMAIN_URL = "https://test.my.salesforce.com:8443/some/path"
        with requests_mock.mock() as m:
            m.register_uri(
                "POST", "https://test.my.salesforce.com:8443/services/oauth2/token", json={"access_token": "tok", "instance_url": INSTANCE}
            )
            m.register_uri("POST", COMPOSITE_URL, json=CREATED)
            assert create() == ("00Q1", "00T1")


class TestToVendorLead:
    def test_maps_form_fields_and_drops_unmapped_ones(self):
        assert to_vendor_lead({"email": "a@b.com", "secret": "shh"}, {"email": "Email"}, None, {}) == {"Email": "a@b.com"}

    @pytest.mark.parametrize("blank", [None, ""])
    def test_blank_or_missing_values_are_omitted(self, blank):
        assert to_vendor_lead({"phone": blank}, {"phone": "Phone", "last": "LastName"}, None, {}) == {}

    def test_mapped_values_win_over_static_fields(self):
        fields = to_vendor_lead({"company": "Acme"}, {"company": "Company"}, {"Company": "[not provided]", "LeadSource": "Web"}, {})
        assert fields == {"Company": "Acme", "LeadSource": "Web"}

    def test_mapped_values_win_over_static_fields_spelled_differently(self):
        fields = to_vendor_lead({"company": "Acme"}, {"company": "company"}, {"Company": "[not provided]"}, {})
        assert fields == {"company": "Acme"}

    def test_static_fallback_stays_when_the_mapped_value_is_blank(self):
        fields = to_vendor_lead({"company": ""}, {"company": "company"}, {"Company": "[not provided]"}, {})
        assert fields == {"Company": "[not provided]"}

    def test_text_is_cut_to_the_salesforce_field_length(self):
        fields = {"FirstName": {"type": "string", "length": 4}, "Seats__c": {"type": "double", "length": 0}}
        lead = to_vendor_lead({"first": "Jonathan", "seats": "12345678"}, {"first": "firstname", "seats": "Seats__c"}, None, fields)
        assert lead == {"firstname": "Jona", "Seats__c": "12345678"}

    def test_multi_select_lists_become_semicolon_separated(self):
        assert to_vendor_lead({"interests": ["a", "b"]}, {"interests": "Interests__c"}, None, {}) == {"Interests__c": "a;b"}

    def test_falsey_but_real_values_are_kept(self):
        assert to_vendor_lead({"optin": False, "count": 0}, {"optin": "Optin__c", "count": "Count__c"}, None, {}) == {
            "Optin__c": False,
            "Count__c": 0,
        }


class TestToVendorLeadCheckboxes:
    FIELDS = {"Website_Terms_Accepted__c": {"label": "Website Terms Accepted", "type": "boolean", "values": []}}

    @pytest.mark.parametrize(("value", "expected"), [("on", True), (True, True), ("true", True), ("off", False), ("false", False), (False, False)])
    def test_checkbox_fields_get_true_or_false(self, value, expected):
        lead = to_vendor_lead({"opt_in": value}, {"opt_in": "website_terms_accepted__c"}, None, self.FIELDS)
        assert lead == {"website_terms_accepted__c": expected}

    def test_an_unticked_checkbox_that_is_not_sent_is_left_out(self):
        assert to_vendor_lead({}, {"opt_in": "Website_Terms_Accepted__c"}, None, self.FIELDS) == {}

    def test_text_fields_keep_the_submitted_value(self):
        assert to_vendor_lead({"opt_in": "on"}, {"opt_in": "Notes__c"}, None, self.FIELDS) == {"Notes__c": "on"}


class TestToVendorTimestamps:
    RECEIVED = datetime(2026, 12, 1, 23, 30, tzinfo=timezone(timedelta(hours=-8)))  # 2026-12-02 07:30 UTC

    FIELDS = {
        "Terms_Date__c": {"label": "Terms Date", "type": "date", "values": []},
        "Terms_At__c": {"label": "Terms At", "type": "datetime", "values": []},
    }

    @pytest.mark.parametrize("checked", [True, "on", "true", "True", "yes", "1", 1])
    def test_a_ticked_checkbox_sets_the_date_it_was_received_in_utc(self, checked):
        assert to_vendor_timestamps({"opt_in": checked}, {"opt_in": "Terms_Date__c"}, self.RECEIVED, self.FIELDS) == {"Terms_Date__c": "2026-12-02"}

    def test_datetime_fields_get_the_full_utc_timestamp(self):
        assert to_vendor_timestamps({"opt_in": "on"}, {"opt_in": "terms_at__c"}, self.RECEIVED, self.FIELDS) == {
            "terms_at__c": "2026-12-02T07:30:00Z"
        }

    @pytest.mark.parametrize("data", [{}, {"opt_in": False}, {"opt_in": "false"}, {"opt_in": ""}, {"opt_in": None}, {"opt_in": "off"}])
    def test_an_unticked_or_missing_checkbox_sets_nothing(self, data):
        assert to_vendor_timestamps(data, {"opt_in": "Terms_Date__c"}, self.RECEIVED, self.FIELDS) == {}

    def test_no_timestamp_fields_configured(self):
        assert to_vendor_timestamps({"opt_in": "on"}, None, self.RECEIVED, self.FIELDS) == {}


class TestToVendorTask:
    def test_describes_the_submission(self):
        fields = to_vendor_task(
            "Form submission: Contact",
            {"email": "a@b.com", "priorities": ["security", "privacy"], "secret": "shh"},
            {"email": "Email", "priorities": "Priorities__c"},
            {"Terms_Date__c": "2026-12-02"},
            {
                "Email": {"label": "Email"},
                "Priorities__c": {"label": "Firefox Enterprise Priorities"},
                "Terms_Date__c": {"label": "Website Terms Accepted Date"},
            },
            "https://x.test/f",
            7,
        )

        assert fields["Subject"] == "Form submission: Contact"
        assert fields["Status"] == "Completed"
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", fields["ActivityDate"])
        assert fields["Description"].splitlines() == [
            "Email: a@b.com",
            "Firefox Enterprise Priorities: security;privacy",
            "Website Terms Accepted Date: 2026-12-02",
            "Source URL: https://x.test/f",
            "Basket submission ID: 7",
        ]

    def test_falls_back_to_the_api_name_when_salesforce_has_no_label(self):
        assert to_vendor_task("s", {"x": "1"}, {"x": "Hidden__c"}, {}, {}, "", 1)["Description"].startswith("Hidden__c: 1")

    def test_subject_and_description_are_truncated_to_salesforce_limits(self):
        fields = to_vendor_task("s" * 300, {"msg": "x" * 40000}, {"msg": "Msg"}, {}, {}, "", 1)
        assert len(fields["Subject"]) == 255
        assert len(fields["Description"]) == 32000


class TestMergeFields:
    def test_overrides_win_regardless_of_case(self):
        assert merge_fields({"Company": "x", "LeadSource": "Web"}, {"company": "Acme"}) == {"LeadSource": "Web", "company": "Acme"}
