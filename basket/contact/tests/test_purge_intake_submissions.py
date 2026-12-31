from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.utils import timezone

import pytest

from basket.contact.models import FormAttachment, FormDelivery, FormDestination, FormRoute, FormSubmission


@pytest.fixture
def route():
    return FormRoute.objects.create(form_id="enterprise-contact", name="Enterprise Contact", created_by="dev@example.com", retention_days=30)


@pytest.fixture
def destination(route):
    return FormDestination.objects.create(route=route, dest_type="gsheet", label="Sheet", config={"sheet_id": "s", "tab": "t"}, field_map={})


def _submission(route, destination, age_days, *delivery_statuses):
    submission = FormSubmission.objects.create(route=route, payload={"form_id": route.form_id, "data": {}})
    # received_at is auto_now_add, so backdate it with update().
    FormSubmission.objects.filter(pk=submission.pk).update(received_at=timezone.now() - timedelta(days=age_days))
    for status in delivery_statuses:
        # Last changed when the submission arrived, so long past any retry window.
        FormDelivery.objects.create(
            submission=submission, destination=destination, status=status, updated_at=timezone.now() - timedelta(days=age_days)
        )
        # unique_together allows one delivery per destination, so later statuses need their own destination.
        destination = FormDestination.objects.create(route=route, dest_type="gsheet", label="Sheet", config={}, field_map={})
    return submission


def _purge(*args):
    out = StringIO()
    call_command("purge_intake_submissions", *args, stdout=out)
    return out.getvalue()


@pytest.mark.django_db
class TestPurgeIntakeSubmissions:
    def test_deletes_finished_submissions_past_retention(self, route, destination):
        delivered = _submission(route, destination, 31, "delivered")
        failed = _submission(route, destination, 31, "delivered", "failed")
        no_deliveries = _submission(route, destination, 31)

        _purge()

        assert not FormSubmission.objects.filter(pk__in=[delivered.pk, failed.pk, no_deliveries.pk]).exists()
        assert not FormDelivery.objects.exists()

    def test_keeps_submissions_within_retention(self, route, destination):
        recent = _submission(route, destination, 29, "delivered")
        _purge()
        assert FormSubmission.objects.filter(pk=recent.pk).exists()

    def test_keeps_and_reports_submissions_still_in_flight(self, route, destination, mocker):
        capture = mocker.patch("basket.contact.management.commands.purge_intake_submissions.sentry_sdk.capture_message")
        in_flight = _submission(route, destination, 31, "delivered", "queued")

        out = _purge()

        assert FormSubmission.objects.filter(pk=in_flight.pk).exists()
        assert "1 past retention still in flight" in out
        capture.assert_called_once()

    def test_uses_each_routes_own_retention(self, route, destination):
        other_route = FormRoute.objects.create(form_id="other", name="Other", created_by="dev@example.com", retention_days=365)
        other_destination = FormDestination.objects.create(route=other_route, dest_type="gsheet", label="S", config={}, field_map={})
        kept = _submission(other_route, other_destination, 100, "delivered")
        purged = _submission(route, destination, 100, "delivered")

        _purge()

        assert FormSubmission.objects.filter(pk=kept.pk).exists()
        assert not FormSubmission.objects.filter(pk=purged.pk).exists()

    def test_dry_run_deletes_nothing(self, route, destination, mocker):
        capture = mocker.patch("basket.contact.management.commands.purge_intake_submissions.sentry_sdk.capture_message")
        old = _submission(route, destination, 31, "delivered")
        _submission(route, destination, 31, "queued")

        out = _purge("--dry-run")

        assert FormSubmission.objects.filter(pk=old.pk).exists()
        assert "enterprise-contact: would delete 1, 1 past retention" in out
        capture.assert_not_called()

    def test_deletes_in_batches(self, route, destination, mocker):
        mocker.patch("basket.contact.management.commands.purge_intake_submissions.BATCH_SIZE", 2)
        for _ in range(5):
            _submission(route, destination, 31)
        assert "Deleted 5 submissions" in _purge()
        assert not FormSubmission.objects.exists()

    def test_deletes_stored_attachments(self, route, destination, fake_gcs):
        submission = _submission(route, destination, 31, "delivered")
        fake_gcs["clean/a"] = (b"x", "image/png")
        FormAttachment.objects.create(
            submission=submission, position=1, object_name="clean/a", file_type="png", content_type="image/png", size=1, sha256="0" * 64
        )

        _purge()

        assert fake_gcs == {}
        assert not FormAttachment.objects.exists()
        assert not FormSubmission.objects.exists()

    def test_files_are_deleted_after_the_rows(self, route, destination, fake_gcs, mocker):
        # A failed file delete leaves an orphaned private object for the bucket's lifecycle rule; the rows still go.
        capture = mocker.patch("basket.contact.management.commands.purge_intake_submissions.sentry_sdk.capture_exception")
        submission = _submission(route, destination, 31, "delivered")
        FormAttachment.objects.create(
            submission=submission, position=1, object_name="clean/a", file_type="png", content_type="image/png", size=1, sha256="0" * 64
        )

        def delete(name):
            assert not FormSubmission.objects.filter(pk=submission.pk).exists(), "rows must be gone before files"
            raise ConnectionError("gcs down")

        mocker.patch("basket.contact.attachments.delete", side_effect=delete)

        assert "Deleted 1 submissions" in _purge()
        capture.assert_called_once()

    def test_keeps_failed_deliveries_rq_may_still_retry(self, route, destination, mocker):
        capture = mocker.patch("basket.contact.management.commands.purge_intake_submissions.sentry_sdk.capture_message")
        retrying = _submission(route, destination, 31, "failed")
        FormDelivery.objects.filter(submission=retrying).update(updated_at=timezone.now() - timedelta(hours=1))

        _purge()

        assert FormSubmission.objects.filter(pk=retrying.pk).exists()
        capture.assert_not_called()  # retries past retention are expected, not stuck

    def test_failed_delivery_is_final_after_the_retry_window(self, route, destination, settings):
        from basket.contact.management.commands.purge_intake_submissions import retry_window

        settings.RQ_MAX_RETRIES, settings.RQ_MAX_RETRY_DELAY = 12, 34 * 60 * 60
        # 120s doubling, capped at 34h: 120 * (2**10 - 1) + 2 * 34h, plus a day's slack.
        assert retry_window() == timedelta(seconds=120 * 1023 + 2 * 34 * 60 * 60, days=1)

        failed = _submission(route, destination, 31, "failed")
        FormDelivery.objects.filter(submission=failed).update(updated_at=timezone.now() - retry_window() - timedelta(minutes=1))
        _purge()
        assert not FormSubmission.objects.filter(pk=failed.pk).exists()

    def test_rechecks_under_lock_so_a_concurrent_resend_wins(self, route, destination, mocker):
        # An admin resend flips the delivery back to queued after the purge listed it, but before its batch ran.
        submission = _submission(route, destination, 31, "failed")
        original = FormDelivery.objects.select_for_update

        def resend_then_lock(*args, **kwargs):
            FormDelivery.objects.filter(submission=submission).update(status="queued")
            return original(*args, **kwargs)

        mocker.patch.object(FormDelivery.objects, "select_for_update", side_effect=resend_then_lock)
        mocker.patch("basket.contact.management.commands.purge_intake_submissions.sentry_sdk.capture_message")

        assert "Deleted 0 submissions" in _purge()
        assert FormSubmission.objects.filter(pk=submission.pk).exists()
