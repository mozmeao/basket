from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

import sentry_sdk

from basket import metrics
from basket.contact import attachments
from basket.contact.models import FormAttachment, FormDelivery, FormRoute, FormSubmission

BATCH_SIZE = 500


def retry_window():
    """Longest time RQ can keep retrying a delivery after its first failure (see basket.base.rq), plus a day's slack.

    Delivery tasks record a temporary error as failed and then raise for RQ to retry, so a failed delivery is only
    final once this long has passed since it last changed.
    """
    delays = (min(settings.RQ_MAX_RETRY_DELAY, 120 * 2**attempt) for attempt in range(settings.RQ_MAX_RETRIES))
    return timedelta(seconds=sum(delays)) + timedelta(days=1)


class Command(BaseCommand):
    help = (
        "Delete stored form intake submissions older than their route's retention_days, once every delivery has finished "
        "(delivered or failed), along with their stored attachments. Submissions still in flight past retention are reported, not deleted."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report what would be deleted without deleting anything.")

    def handle(self, *args, dry_run=False, **options):
        now = timezone.now()
        retrying_since = now - retry_window()
        total_deleted = total_stuck = 0
        for route in FormRoute.objects.order_by("form_id"):
            expired = FormSubmission.objects.filter(route=route, received_at__lt=now - timedelta(days=route.retention_days))
            # Queued deliveries may yet be sent, and recently failed ones may still be retried by RQ.
            in_flight = Q(deliveries__status="queued") | Q(deliveries__status="failed", deliveries__updated_at__gte=retrying_since)
            purgeable = expired.exclude(pk__in=expired.filter(in_flight).values("pk"))
            # Only queued ones are unusual this long after submission; retries past retention are expected.
            stuck = expired.filter(deliveries__status="queued").distinct()

            stuck_count = stuck.count()
            deleted = purgeable.count() if dry_run else self._delete(purgeable)
            total_deleted += deleted
            total_stuck += stuck_count

            tags = [f"form:{route.form_id}"]
            if not dry_run:
                metrics.incr("contact.intake.purge.deleted", value=deleted, tags=tags)
                metrics.gauge("contact.intake.purge.stuck", stuck_count, tags=tags)
            if deleted or stuck_count:
                verb = "would delete" if dry_run else "deleted"
                self.stdout.write(f"{route.form_id}: {verb} {deleted}, {stuck_count} past retention with deliveries still queued")

        if total_stuck and not dry_run:
            sentry_sdk.capture_message(f"purge_intake_submissions: {total_stuck} submissions past retention still have queued deliveries")
        verb = "Would delete" if dry_run else "Deleted"
        self.stdout.write(f"{verb} {total_deleted} submissions; {total_stuck} past retention still in flight.")

    def _delete(self, queryset):
        ids = list(queryset.values_list("pk", flat=True))
        deleted = 0
        for start in range(0, len(ids), BATCH_SIZE):
            candidates = ids[start : start + BATCH_SIZE]
            with transaction.atomic():
                # Lock the deliveries, then check again: an admin resend or an RQ retry may have picked one up since
                # the list was made. Both change deliveries under the same row locks, so they wait for this batch
                # and then find nothing to resend. Deliveries before submissions, the order every task uses.
                list(FormDelivery.objects.select_for_update().filter(submission_id__in=candidates).order_by("pk").values_list("pk", flat=True))
                batch = list(queryset.filter(pk__in=candidates).values_list("pk", flat=True))
                object_names = list(FormAttachment.objects.filter(submission_id__in=batch).values_list("object_name", flat=True))
                # Deliveries and attachment rows cascade with their submission.
                FormSubmission.objects.filter(pk__in=batch).delete()
            deleted += len(batch)
            # Files only go once the rows are gone for good, so a rollback can't leave rows pointing at deleted files.
            # A file that fails to delete is orphaned but private, and the bucket's lifecycle rule removes it.
            for name in object_names:
                try:
                    attachments.delete(name)
                except Exception as exc:
                    sentry_sdk.capture_exception(exc)
        return deleted
