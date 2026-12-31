import smtplib
import uuid
from unittest.mock import patch

from django.core import mail
from django.core.exceptions import ValidationError

import pytest

from basket.contact import intake_tasks
from basket.contact.backends.intake_email import build_message, is_permanent_error
from basket.contact.intake_tasks import deliver_to_email
from basket.contact.models import FormDelivery, FormDestination, FormRoute, FormSubmission

REQUEST_ID = uuid.UUID("12345678-1234-4234-8234-123456789abc")
CONFIG = {"to": ["trademarks@mozilla.com"], "subject": "Trademark misuse report", "reply_to_field": "email"}


@pytest.fixture(autouse=True)
def email_settings(settings):
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.INTAKE_EMAIL_FROM = "forms@basket.mozilla.org"
    settings.INTAKE_EMAIL_ALLOWED_RECIPIENT_DOMAINS = ["mozilla.com"]


@pytest.fixture
def route(db):
    return FormRoute.objects.create(
        form_id="trademark-misuse-report",
        name="Trademark misuse report",
        created_by="dev@example.com",
        fields=[{"name": "url", "type": "url"}, {"name": "details", "type": "text"}, {"name": "email", "type": "email"}],
    )


@pytest.fixture
def destination(route):
    return FormDestination.objects.create(
        route=route, dest_type="email", label="Trademarks team", config=CONFIG, field_map={"url": "Website URL", "details": "Details"}
    )


@pytest.fixture
def submission(route):
    data = {"url": "https://example.com/fake", "details": "line one\nline two", "email": "visitor@example.com", "category": ["logo", "domain"]}
    return FormSubmission.objects.create(
        route=route,
        payload={"form_id": route.form_id, "data": data, "source_url": "https://www.mozilla.org/"},
        source_url="https://www.mozilla.org/",
        request_id=REQUEST_ID,
    )


@pytest.mark.django_db
class TestEmailDestinationValidation:
    def _clean(self, route, config=None, field_map=None):
        field_map = field_map or {"url": "Website URL"}
        FormDestination(route=route, dest_type="email", label="Team", config=CONFIG if config is None else config, field_map=field_map).full_clean()

    def test_valid(self, route):
        self._clean(route, field_map={"url": "Website URL"})

    @pytest.mark.parametrize(
        "config",
        [
            [],
            {"subject": "S"},
            {**CONFIG, "to": []},
            {**CONFIG, "to": "trademarks@mozilla.com"},
            {**CONFIG, "to": ["not-an-address"]},
            {**CONFIG, "to": ["someone@example.com"]},
            {**CONFIG, "to": ["someone@evil.mozilla.com"]},
            {**CONFIG, "to": ["someone@mozilla.com.evil.example"]},
            {**CONFIG, "subject": ""},
            {**CONFIG, "subject": "Two\nlines"},
            {**CONFIG, "reply_to_field": "details"},  # not an email field
            {**CONFIG, "reply_to_field": "missing"},
            {**CONFIG, "bcc": ["x@mozilla.com"]},
        ],
    )
    def test_invalid_config(self, route, config):
        with pytest.raises(ValidationError) as exc:
            self._clean(route, config=config)
        assert "config" in exc.value.message_dict

    def test_recipient_domain_is_case_insensitive(self, route):
        self._clean(route, config={**CONFIG, "to": ["Trademarks@Mozilla.COM"]})

    def test_reply_to_field_unchecked_without_schema(self, route):
        route.fields = []
        route.save()
        self._clean(route, config={**CONFIG, "reply_to_field": "contact_email"})

    def test_field_map_labels_must_be_unique(self, route):
        with pytest.raises(ValidationError):
            self._clean(route, field_map={"url": "Same", "details": "Same"})


@pytest.mark.django_db
class TestBuildMessage:
    def test_headers(self, submission, destination):
        message = build_message(submission, destination)
        assert message.from_email == "forms@basket.mozilla.org"
        assert message.to == ["trademarks@mozilla.com"]
        assert message.reply_to == ["visitor@example.com"]
        assert message.subject == "Trademark misuse report [12345678]"

    def test_body_lists_mapped_fields_in_order_then_metadata(self, submission, destination):
        body = build_message(submission, destination).body
        assert body.startswith("Website URL: https://example.com/fake\nDetails:\n    line one\n    line two\n")
        assert "category" not in body  # not mapped
        assert f"Request ID: {REQUEST_ID}" in body
        assert "Form: Trademark misuse report (trademark-misuse-report)" in body
        assert "Source: https://www.mozilla.org/" in body

    def test_empty_field_map_lists_every_field(self, submission, destination):
        destination.field_map = {}
        body = build_message(submission, destination).body
        assert "category: logo, domain" in body
        assert "email: visitor@example.com" in body

    @pytest.mark.parametrize("value", ["", "not-an-email", "a@b.test\nBcc: x@evil.example"])
    def test_no_reply_to_unless_valid(self, submission, destination, value):
        submission.payload["data"]["email"] = value
        assert build_message(submission, destination).reply_to == []

    def test_subject_is_one_line(self, submission, destination):
        destination.config = {**CONFIG, "subject": "Report\r\nBcc: x@evil.example"}
        assert "\n" not in build_message(submission, destination).subject

    def test_signed_submission_without_request_id(self, submission, destination):
        submission.request_id = None
        assert build_message(submission, destination).subject == f"Trademark misuse report [#{submission.pk}]"


@pytest.mark.django_db
class TestDeliverToEmail:
    def test_sends_and_records_delivery(self, submission, destination):
        deliver_to_email(submission.id, destination.id)

        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == ["trademarks@mozilla.com"]
        assert FormDelivery.objects.get().status == "delivered"
        submission.refresh_from_db()
        assert submission.status == "delivered"

    def test_already_delivered_is_not_resent(self, submission, destination):
        FormDelivery.objects.create(submission=submission, destination=destination, status="delivered")
        deliver_to_email(submission.id, destination.id)
        assert mail.outbox == []

    @pytest.mark.parametrize(
        "exc",
        [
            smtplib.SMTPServerDisconnected("gone"),
            ConnectionRefusedError(),
            smtplib.SMTPAuthenticationError(535, b"bad credentials"),
            smtplib.SMTPDataError(451, b"try later"),
            smtplib.SMTPRecipientsRefused({"a@mozilla.com": (450, b"busy")}),
        ],
    )
    def test_temporary_errors_are_retried(self, submission, destination, exc):
        with patch("django.core.mail.EmailMessage.send", side_effect=exc):
            with pytest.raises(type(exc)):
                deliver_to_email(submission.id, destination.id)
        delivery = FormDelivery.objects.get()
        assert delivery.status == "failed"
        assert delivery.error

    @pytest.mark.parametrize(
        "exc",
        [
            smtplib.SMTPDataError(554, b"Email address is not verified"),
            smtplib.SMTPSenderRefused(550, b"no", "forms@basket.mozilla.org"),
            smtplib.SMTPRecipientsRefused({"a@mozilla.com": (550, b"no such user")}),
        ],
    )
    def test_permanent_errors_are_recorded_without_retrying(self, submission, destination, exc):
        with patch("django.core.mail.EmailMessage.send", side_effect=exc), patch.object(intake_tasks, "sentry_capture") as sentry_capture:
            deliver_to_email(submission.id, destination.id)
        sentry_capture.assert_called_once()
        assert FormDelivery.objects.get().status == "failed"

    def test_missing_sender_is_a_permanent_error(self, submission, destination, settings):
        settings.INTAKE_EMAIL_FROM = ""
        with patch.object(intake_tasks, "sentry_capture"):
            deliver_to_email(submission.id, destination.id)
        delivery = FormDelivery.objects.get()
        assert delivery.status == "failed"
        assert "INTAKE_EMAIL_FROM" in delivery.error
        assert mail.outbox == []

    def test_is_permanent_error_for_mixed_recipient_codes(self):
        assert not is_permanent_error(smtplib.SMTPRecipientsRefused({"a@x": (550, b""), "b@x": (451, b"")}))


@pytest.fixture
def stored_attachment(submission, fake_gcs):
    from basket.contact.models import FormAttachment

    fake_gcs["clean/trademark-misuse-report/rid/aid"] = (b"\x89PNG\r\n\x1a\nimage", "image/png")
    return FormAttachment.objects.create(
        submission=submission,
        position=1,
        object_name="clean/trademark-misuse-report/rid/aid",
        file_type="png",
        content_type="image/png",
        size=13,
        sha256="0" * 64,
    )


@pytest.mark.django_db
class TestEmailAttachments:
    def test_attach_by_default(self, submission, destination, stored_attachment):
        message = build_message(submission, destination)
        assert message.attachments == [("attachment-1.png", b"\x89PNG\r\n\x1a\nimage", "image/png")]
        assert "Attachments: 1, attached to this email." in message.body

    def test_link_to_admin(self, submission, destination, stored_attachment, settings):
        settings.INTAKE_ADMIN_BASE_URL = "https://basket-admin.example/"
        destination.config = {**CONFIG, "attachments": "link"}
        message = build_message(submission, destination)
        assert message.attachments == []
        assert f"1. png, 13 bytes: https://basket-admin.example/admin/contact/formsubmission/{submission.pk}/attachment/1/" in message.body

    def test_omit(self, submission, destination, stored_attachment):
        destination.config = {**CONFIG, "attachments": "omit"}
        message = build_message(submission, destination)
        assert message.attachments == []
        assert "Attachments: 1, available in the Basket admin." in message.body

    def test_attachment_mode_validated(self, route):
        with pytest.raises(ValidationError):
            FormDestination(route=route, dest_type="email", label="T", config={**CONFIG, "attachments": "zip"}, field_map={"url": "U"}).full_clean()

    def test_sent_with_attachment(self, submission, destination, stored_attachment):
        deliver_to_email(submission.id, destination.id)
        assert mail.outbox[0].attachments[0][0] == "attachment-1.png"

    def test_missing_object_is_permanent(self, submission, destination, stored_attachment, fake_gcs):
        fake_gcs.clear()
        with patch.object(intake_tasks, "sentry_capture") as sentry_capture:
            deliver_to_email(submission.id, destination.id)
        sentry_capture.assert_called_once()
        assert FormDelivery.objects.get().status == "failed"

    def test_storage_outage_is_retried(self, submission, destination, stored_attachment, mocker):
        from google.api_core.exceptions import ServiceUnavailable

        mocker.patch("basket.contact.attachments.download", side_effect=ServiceUnavailable("down"))
        with pytest.raises(ServiceUnavailable):
            deliver_to_email(submission.id, destination.id)


class TestStrictSMTPBackend:
    def _backend(self, refused):
        from unittest.mock import MagicMock

        from basket.contact.backends.intake_email import StrictSMTPBackend

        backend = StrictSMTPBackend()
        backend.connection = MagicMock()
        backend.connection.sendmail.return_value = refused
        return backend

    def _message(self):
        from django.core.mail import EmailMessage

        return EmailMessage("S", "B", "forms@basket.mozilla.org", ["a@mozilla.com", "b@mozilla.com"])

    def test_partial_refusal_raises(self):
        with pytest.raises(smtplib.SMTPRecipientsRefused) as exc:
            self._backend({"b@mozilla.com": (450, b"busy")})._send(self._message())
        assert set(exc.value.recipients) == {"b@mozilla.com"}
        assert not is_permanent_error(exc.value)  # 4xx: retried

    def test_all_accepted(self):
        assert self._backend({})._send(self._message()) is True

    def test_used_only_when_the_default_backend_is_smtp(self, settings):
        from basket.contact.backends.intake_email import StrictSMTPBackend, get_intake_connection

        settings.EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
        assert isinstance(get_intake_connection(), StrictSMTPBackend)
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        assert not isinstance(get_intake_connection(), StrictSMTPBackend)
