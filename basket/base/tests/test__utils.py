import inspect
import json
import uuid

from django.test.utils import override_settings

import pytest

from basket.base.utils import email_is_testing, is_valid_uuid
from basket.news.utils import generate_token
from basket.settings import (
    SENSITIVE_FIELDS_TO_MASK_ENTIRELY,
    SENSITIVE_FIELDS_TO_MASK_PARTIALLY,
    before_send,
)


@override_settings(TESTING_EMAIL_DOMAINS=["restmail.net"], USE_SANDBOX_BACKEND=False)
def test_email_is_testing():
    assert email_is_testing("dude@restmail.net")
    assert not email_is_testing("dude@restmail.net.com")
    assert not email_is_testing("dude@real.restmail.net")
    assert not email_is_testing("restmail.net@example.com")
    assert not email_is_testing("dude@example.com")


def test_pre_sentry_sanitisation__before_send_setup():
    # It's tricky getting hold of the live/configured sentry_sdk Client in tests
    # but we can at least confirm the source is set up how we expect

    # Sense check that we're passing in the params
    _func_source = inspect.getsource(before_send)
    assert "with_default_keys=True,\n" in _func_source
    assert "sensitive_keys=SENSITIVE_FIELDS_TO_MASK_ENTIRELY,\n" in _func_source
    assert "# partial_keys=SENSITIVE_FIELDS_TO_MASK_PARTIALLY,\n" in _func_source
    assert "# mask_position=POSITION.LEFT," in _func_source
    assert "# off_set=3" in _func_source

    assert SENSITIVE_FIELDS_TO_MASK_ENTIRELY == [
        "amo_id",
        "api-key",
        "company",
        "country",
        "countrycode",
        "custom_id",
        "email",
        "first_name",
        "firstname",
        "fxa_id",
        "ip_address",
        "job_title",
        "last_name",
        "lastname",
        "lead_fields",
        "mobile_number",
        "payee_id",
        "payload",
        "phone",
        "primary_email",
        "remote_addr",
        "remoteaddresschain",
        "task_fields",
        "token",
        "uid",
        "user",
        "x-forwarded-for",
        "x-real-ip",
    ]

    assert SENSITIVE_FIELDS_TO_MASK_PARTIALLY == []


def test_sensitive_fields_are_lowercase():
    # sentry_processor lowercases the field name but not the term, so a mixed-case term never matches.
    assert [field for field in SENSITIVE_FIELDS_TO_MASK_ENTIRELY if field != field.lower()] == []


example_unsanitised_data = {
    # Default blocklist
    "password": "this is in sentry_processor's default set of keys to scrub",
    "secret": "this is in sentry_processor's default set of keys to scrub",
    "passwd": "this is in sentry_processor's default set of keys to scrub",
    "api_key": "this is in sentry_processor's default set of keys to scrub",
    "apikey": "this is in sentry_processor's default set of keys to scrub",
    "dsn": "this is in sentry_processor's default set of keys to scrub",
    "token": "this is in sentry_processor's default set of keys to scrub AND out blocklist of keys",
    # Custom blocklist
    "ip_address": "These items are on our blocklist and should be removed entirely",
    "remote_addr": "These items are on our blocklist and should be removed entirely",
    "remoteaddresschain": "These items are on our blocklist and should be removed entirely",
    "x-forwarded-for": "These items are on our blocklist and should be removed entirely",
    "x-real-ip": "These items are on our blocklist and should be removed entirely",
    "api-key": "These items are on our blocklist and should be removed entirely",
    "email": "These items are on our blocklist and should be removed entirely",
    "custom_id": "These items are on our blocklist and should be removed entirely",
    "payee_id": "These items are on our blocklist and should be removed entirely",
    "mobile_number": "These items are on our blocklist and should be removed entirely",
    "user": "These items are on our blocklist and should be removed entirely",
    "first_name": "These items are on our blocklist and should be removed entirely",
    "last_name": "These items are on our blocklist and should be removed entirely",
    "amo_id": "These items are on our blocklist and should be removed entirely",
    "fxa_id": "These items are on our blocklist and should be removed entirely",
    "uid": "These items are on our blocklist and should be removed entirely",
    "country": "These items are on our blocklist and should be removed entirely",
    "countryCode": "These items are on our blocklist and should be removed entirely",
    "company": "These items are on our blocklist and should be removed entirely",
    "firstname": "These items are on our blocklist and should be removed entirely",
    "lastname": "These items are on our blocklist and should be removed entirely",
    "lead_fields": "These items are on our blocklist and should be removed entirely",
    "payload": "These items are on our blocklist and should be removed entirely",
    "phone": "These items are on our blocklist and should be removed entirely",
    "job_title": "These items are on our blocklist and should be removed entirely",
    "task_fields": "These items are on our blocklist and should be removed entirely",
}

expected_sanitised_data = {
    "password": "********",
    "secret": "********",
    "passwd": "********",
    "api_key": "********",
    "apikey": "********",
    "dsn": "********",
    "token": "********",
    # Custom blocklist
    "ip_address": "********",
    "remote_addr": "********",
    "remoteaddresschain": "********",
    "x-forwarded-for": "********",
    "x-real-ip": "********",
    "api-key": "********",
    "email": "********",
    "custom_id": "********",
    "payee_id": "********",
    "mobile_number": "********",
    "user": "********",
    "first_name": "********",
    "last_name": "********",
    "amo_id": "********",
    "fxa_id": "********",
    "uid": "********",
    "country": "********",
    "countryCode": "********",
    "company": "********",
    "firstname": "********",
    "lastname": "********",
    "lead_fields": "********",
    "payload": "********",
    "phone": "********",
    "job_title": "********",
    "task_fields": "********",
}


def _prep_test_data(shared_datadir, data_to_splice):
    retval = []

    raw_json = (shared_datadir / "example_sentry_payload.json").read_text()

    for payload in data_to_splice:
        fake_event = json.loads(raw_json)["payload"]

        # Splice in some fake data we expect to be sanitised
        fake_event["exception"]["values"][0]["stacktrace"]["frames"][1]["vars"].update(
            payload,
        )

        # This gets filtered by filter_http
        _request = {}
        _request["data"] = payload
        _request["cookies"] = payload
        _request["env"] = payload
        _request["headers"] = payload
        _request["query_string"] = "?" + "&".join(
            [f"{key}={val}" for key, val in payload.items()],
        )
        fake_event["request"] = _request

        # This gets filtered by filter_extra - where we add a nested version, too
        fake_event["extra"].update(payload)
        fake_event["extra"]["nested"] = payload

        retval.append(fake_event)

    return retval


def test_pre_sentry_sanitisation(shared_datadir):
    # Be sure that sentry_processor is dropping/masking what we expect it to.
    # Note that this test is worked backwards from the sentry_processor code,
    # not based on actual Sentry data payloads (which we should also do.)

    # (datadir is a pytest fixture from pytest-datadir)

    noop_because_hint_is_not_used = None

    input_event, expected_sanitised_event = _prep_test_data(
        shared_datadir=shared_datadir,
        data_to_splice=[example_unsanitised_data, expected_sanitised_data],
    )

    # quick pre-flight check
    stringified = json.dumps(input_event)

    assert "blocklist" in stringified

    output = before_send(
        event=input_event,
        hint=noop_because_hint_is_not_used,
    )
    assert output == expected_sanitised_event

    # quick belt-and-braces check, too
    stringified = json.dumps(output)

    assert "blocklist" not in stringified


def _event(module, request_data=None):
    return {
        "request": {"data": request_data or {}},
        "exception": {
            "values": [{"stacktrace": {"frames": [{"module": "requests.api", "vars": {"body": "x"}}, {"module": module, "vars": {"data": "x"}}]}}]
        },
        "extra": {"rq-job": {"description": "basket.news.tasks.fxa_login(...)"}},
    }


def test_pre_sentry_sanitisation__message_and_description_are_masked_by_exact_key_in_request_bodies():
    output = before_send(_event("basket.news.tasks", {"message": "free text", "Description": "free text", "message_id": "m1"}), None)

    assert output["request"]["data"] == {"message": "********", "Description": "********", "message_id": "m1"}


def test_pre_sentry_sanitisation__rq_job_description_is_dropped():
    # RQ defaults the description to the call string, which can hold an email.
    output = before_send(_event("basket.news.tasks"), None)

    assert "description" not in output["extra"]["rq-job"]


@pytest.mark.parametrize(
    "body", [{"form_id": "enterprise-contact", "data": {"notes": "private details"}, "source_url": "https://x.test/?e=a"}, "raw"]
)
def test_pre_sentry_sanitisation__intake_bodies_are_masked_whole_apart_from_form_id(body):
    # Intake data takes any key a CMS form sends, so a field list can't cover it.
    event = _event("basket.news.tasks", body)
    event["request"]["url"] = "https://basket.mozilla.org/api/v1/intake/"

    output = before_send(event, None)

    expected = {"form_id": "enterprise-contact", "data": "********"} if isinstance(body, dict) else "********"
    assert output["request"]["data"] == expected


def test_pre_sentry_sanitisation__public_intake_form_posts_are_masked_whole():
    # Sentry records multipart and urlencoded posts as a dict of form fields, with no form_id in the body.
    # form_id is an ordinary visitor-supplied field here (the real one is in the URL), so it goes too.
    body = {"form_id": "a@b.test", "email": "a@b.test", "details": "private details", "url": "https://x.test/"}
    event = _event("basket.news.tasks", body)
    event["request"]["url"] = "https://basket.mozilla.org/api/v1/intake/public/trademark-misuse-report/"

    output = before_send(event, None)

    assert output["request"]["data"] == "********"


def test_pre_sentry_sanitisation__nested_request_fields_are_masked_elsewhere():
    # Regression: a top-level check missed form fields nested under "data".
    body = {"form_id": "enterprise-contact", "data": {"message": "private text", "message_id": "m1"}, "items": [{"description": "x"}]}

    output = before_send(_event("basket.news.tasks", body), None)

    assert output["request"]["data"] == {
        "form_id": "enterprise-contact",
        "data": {"message": "********", "message_id": "m1"},
        "items": [{"description": "********"}],
    }


def test_pre_sentry_sanitisation__contact_frames_drop_every_local():
    # requests frames hold the Salesforce secret and token under keys masking can't recognise.
    frames = before_send(_event("basket.contact.intake_tasks"), None)["exception"]["values"][0]["stacktrace"]["frames"]
    assert all("vars" not in frame for frame in frames)


def test_pre_sentry_sanitisation__other_frames_keep_their_locals():
    frames = before_send(_event("basket.news.tasks"), None)["exception"]["values"][0]["stacktrace"]["frames"]
    assert [frame["vars"] for frame in frames] == [{"body": "x"}, {"data": "x"}]


def test_is_valid_uuid():
    # Valid uuid4
    assert is_valid_uuid(generate_token())
    assert is_valid_uuid(str(uuid.uuid4()))

    # Not valid uuid4
    assert not is_valid_uuid("thedude")
    assert not is_valid_uuid("abcdef-1234")
    assert not is_valid_uuid(str(uuid.uuid1()))
    assert not is_valid_uuid(str(uuid.uuid3(uuid.NAMESPACE_URL, "http://example.com")))
    assert not is_valid_uuid(str(uuid.uuid5(uuid.NAMESPACE_URL, "http://example.com")))
