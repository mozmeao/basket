from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.test import Client
from django.urls import reverse

import pytest
from google.api_core.exceptions import ServiceUnavailable

from basket.contact.attachments import detect_type, object_name
from basket.contact.models import FormAttachment, FormRoute, FormSubmission

ORIGIN = "https://www.mozilla.org"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 100
PDF = b"%PDF-1.7\n" + b"\x00" * 100
ATTACHMENTS = {
    "enabled": True,
    "field": "attachment",
    "max_files": 2,
    "max_file_bytes": 1000,
    "max_total_bytes": 1500,
    "allowed_types": ["png", "jpeg"],
}


@pytest.mark.parametrize(
    "head, expected",
    [
        (PNG, "png"),
        (JPEG, "jpeg"),
        (b"GIF89a....", "gif"),
        (b"GIF87a....", "gif"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "webp"),
        (PDF, "pdf"),
        (b"RIFF\x00\x00\x00\x00AVI LIST", None),
        (b"<svg xmlns=", None),
        (b"MZ\x90\x00", None),
        (b"", None),
    ],
)
def test_detect_type(head, expected):
    assert detect_type(head[:16]) == expected


def test_object_name_uses_only_server_side_values():
    assert object_name("trademark", "rid", "aid") == "clean/trademark/rid/aid"


@pytest.fixture
def route(db, settings):
    settings.INTAKE_ATTACHMENTS_BUCKET = "test-intake-attachments"
    return FormRoute.objects.create(
        form_id="trademark-misuse-report",
        name="Trademark misuse report",
        active=True,
        created_by="dev@example.com",
        public=True,
        allowed_origins=[ORIGIN],
        fields=[{"name": "details", "type": "text"}],
        rate_limit="60/h",
        attachments=ATTACHMENTS,
    )


def _post(files=(), field="attachment", **data):
    payload = {"details": "x", **data}
    if files:
        payload[field] = [SimpleUploadedFile(name, content, content_type="image/png") for name, content in files]
    return Client().post(reverse("intake.public", args=["trademark-misuse-report"]), payload, HTTP_ORIGIN=ORIGIN, HTTP_ACCEPT="application/json")


@pytest.mark.django_db
class TestUploads:
    def test_stores_files_and_rows(self, route, fake_gcs):
        response = _post([("photo.png", PNG), ("evidence.php.jpg", JPEG)])

        assert response.status_code == 200, response.content
        submission = FormSubmission.objects.get()
        rows = list(submission.attachments.all())
        assert [(row.position, row.file_type, row.content_type, row.size) for row in rows] == [
            (1, "png", "image/png", len(PNG)),
            (2, "jpeg", "image/jpeg", len(JPEG)),
        ]
        for row in rows:
            assert row.object_name.startswith(f"clean/trademark-misuse-report/{submission.request_id}/")
            assert "photo" not in row.object_name and "evidence" not in row.object_name
            assert row.scan_status == "not_scanned"
        assert fake_gcs[rows[0].object_name] == (PNG, "image/png")
        assert len(rows[0].sha256) == 64

    def test_attachment_optional_unless_required(self, route, fake_gcs):
        assert _post().status_code == 200
        route.attachments = {**ATTACHMENTS, "required": True}
        route.save()
        response = _post()
        assert response.status_code == 400
        assert response.json()["fields"] == [{"field": "attachment", "code": "required"}]

    @pytest.mark.parametrize("content", [PDF, b"<script>alert(1)</script>", b"GIF89a" + b"\x00" * 10])
    def test_type_checked_by_content_not_name(self, route, fake_gcs, content):
        response = _post([("photo.png", PNG), ("innocent.png", content)])
        assert response.status_code == 415
        assert response.json() == {**response.json(), "error": "file_type_not_allowed", "attachment": 2}
        assert not FormSubmission.objects.exists()
        assert fake_gcs == {}

    def test_file_too_large(self, route, fake_gcs):
        response = _post([("big.png", PNG + b"\x00" * 1000)])
        assert response.status_code == 413
        assert response.json()["error"] == "file_too_large"
        assert response.json()["attachment"] == 1
        assert response.json()["limit"] == 1000

    def test_too_many_files(self, route, fake_gcs):
        response = _post([("a.png", PNG)] * 3)
        assert response.status_code == 413
        assert response.json()["error"] == "too_many_files"

    def test_total_size_limit(self, route, fake_gcs):
        response = _post([("a.png", PNG + b"\x00" * 800), ("b.png", PNG + b"\x00" * 800)])
        assert response.status_code == 413
        assert response.json()["error"] == "payload_too_large"

    def test_body_limit_allows_for_attachments(self, route, fake_gcs, settings):
        settings.INTAKE_PUBLIC_MAX_BODY_BYTES = 1000
        assert _post([("a.png", PNG + b"\x00" * 800)]).status_code == 200

    def test_other_file_field_rejected(self, route, fake_gcs):
        response = _post([("a.png", PNG)], field="other")
        assert response.status_code == 400
        assert response.json()["fields"] == [{"field": None, "code": "unknown_field"}]

    def test_storage_failure_is_temporarily_unavailable_and_cleans_up(self, route, fake_gcs, mocker):
        from basket.contact import attachments

        real_upload = attachments.upload.side_effect
        calls = []

        def flaky(name, data, content_type):
            calls.append(name)
            if len(calls) == 2:
                raise ServiceUnavailable("gcs down")
            real_upload(name, data, content_type)

        attachments.upload.side_effect = flaky
        mocker.patch("basket.contact.views.sentry_sdk.capture_exception")

        response = _post([("a.png", PNG), ("b.png", PNG)])

        assert response.status_code == 503
        assert fake_gcs == {}
        assert not FormSubmission.objects.exists()

    def test_queueing_failure_after_commit_keeps_files(self, route, fake_gcs, mocker):
        # The submission is committed by then, so its attachments must stay.
        mocker.patch("basket.contact.intake.enqueue_deliveries", side_effect=DatabaseError("gone"))
        mocker.patch("basket.contact.intake.sentry_capture")
        response = _post([("a.png", PNG)])
        assert response.status_code == 200
        assert FormAttachment.objects.get().object_name in fake_gcs

    def test_form_fields_have_their_own_budget(self, route, fake_gcs, settings):
        # The attachment allowance in the body limit is for files, not for oversized form fields.
        settings.INTAKE_PUBLIC_MAX_BODY_BYTES = 1000
        route.fields = [{"name": "details", "type": "text", "max_length": 5000}]
        route.save()
        response = _post(details="x" * 1200)
        assert response.status_code == 413
        assert response.json()["limit"] == 1000

    def test_urlencoded_gets_no_attachment_allowance(self, route, fake_gcs, settings):
        from urllib.parse import urlencode

        settings.INTAKE_PUBLIC_MAX_BODY_BYTES = 1000
        body = urlencode({"details": "x" * 1200})
        response = Client().post(
            reverse("intake.public", args=["trademark-misuse-report"]),
            data=body,
            content_type="application/x-www-form-urlencoded",
            HTTP_ORIGIN=ORIGIN,
            HTTP_ACCEPT="application/json",
        )
        assert response.status_code == 413

    def test_database_failure_removes_stored_files(self, route, fake_gcs, mocker):
        mocker.patch("basket.contact.views.create_submission", side_effect=DatabaseError("gone"))
        mocker.patch("basket.contact.views.sentry_sdk.capture_exception")
        assert _post([("a.png", PNG)]).status_code == 503
        assert fake_gcs == {}


@pytest.mark.django_db
class TestAttachmentSettingsValidation:
    def _errors(self, route, **attachments):
        route.attachments = attachments
        with pytest.raises(ValidationError) as exc:
            route.full_clean()
        return exc.value.message_dict

    def test_valid(self, route):
        route.full_clean()
        route.attachments = {}
        route.full_clean()

    @pytest.mark.parametrize(
        "overrides",
        [
            {"max_files": 0},
            {"max_files": 5},
            {"max_file_bytes": 5 * 1024 * 1024 + 1},
            {"max_total_bytes": 10 * 1024 * 1024 + 1},
            {"allowed_types": []},
            {"allowed_types": ["svg"]},
            {"field": "details"},
            {"field": "bad name"},
            {"required": "yes"},
            {"unexpected": True},
            {"max_total_bytes": None},
            {"allowed_types": None},
            {"field": None},
        ],
    )
    def test_invalid(self, route, overrides):
        assert "attachments" in self._errors(route, **{**ATTACHMENTS, **overrides})

    def test_active_route_needs_a_bucket(self, route, settings):
        settings.INTAKE_ATTACHMENTS_BUCKET = ""
        assert "attachments" in self._errors(route, **ATTACHMENTS)
        route.active = False
        route.full_clean()

    def test_defaults(self, route, settings):
        route.attachments = {"enabled": True}
        assert route.attachment_settings == {
            "field": "attachment",
            "required": False,
            "max_files": 1,
            "max_file_bytes": settings.INTAKE_ATTACHMENT_MAX_FILE_BYTES,
            "max_total_bytes": settings.INTAKE_ATTACHMENT_MAX_FILE_BYTES,
            "allowed_types": ["png", "jpeg", "gif", "webp", "pdf"],
        }
        route.attachments = {"enabled": False, "max_files": 2}
        assert route.attachment_settings is None


@pytest.mark.django_db
class TestAdminDownload:
    @pytest.fixture
    def attachment(self, route, fake_gcs):
        submission = FormSubmission.objects.create(route=route, payload={"form_id": route.form_id, "data": {}})
        fake_gcs["clean/x/y/z"] = (PNG, "image/png")
        return FormAttachment.objects.create(
            submission=submission, position=1, object_name="clean/x/y/z", file_type="png", content_type="image/png", size=len(PNG), sha256="0" * 64
        )

    def _url(self, attachment):
        return reverse("admin:contact_formsubmission_attachment", args=[attachment.submission_id, attachment.position])

    def test_staff_can_download(self, admin_client, attachment):
        response = admin_client.get(self._url(attachment))
        assert response.status_code == 200
        assert response.content == PNG
        assert response["Content-Type"] == "image/png"
        assert response["Content-Disposition"] == f'attachment; filename="submission-{attachment.submission_id}-attachment-1.png"'
        assert response["X-Content-Type-Options"] == "nosniff"

    def test_anonymous_redirected_to_login(self, client, attachment):
        response = client.get(self._url(attachment))
        assert response.status_code == 302
        assert "/login/" in response["Location"]

    def test_purged_object_is_404(self, admin_client, attachment, fake_gcs):
        fake_gcs.clear()
        assert admin_client.get(self._url(attachment)).status_code == 404

    def test_submission_page_lists_attachments(self, admin_client, attachment):
        response = admin_client.get(f"/admin/contact/formsubmission/{attachment.submission_id}/change/")
        assert response.status_code == 200
        assert self._url(attachment) in response.content.decode()


@pytest.mark.django_db
def test_bad_schema_names_dont_crash_attachment_validation(route):
    route.fields = [{"name": [], "type": "text"}]
    with pytest.raises(ValidationError) as exc:
        route.full_clean()
    assert "fields" in exc.value.message_dict
