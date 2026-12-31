from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

import sentry_sdk

from basket import metrics
from basket.contact import attachments
from basket.contact.models import FormAttachment, FormRoute, FormSubmission

BATCH_SIZE = 500


class Command(BaseCommand):
    help = (
        "Delete stored form intake submissions older than their route's retention_days, once every delivery has finished "
        "(delivered or failed), along with their stored attachments. Submissions still in flight past retention are reported, not deleted."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report what would be deleted without deleting anything.")

    def handle(self, *args, dry_run=False, **options):
        now = timezone.now()
        total_deleted = total_stuck = 0
        for route in FormRoute.objects.order_by("form_id"):
            expired = FormSubmission.objects.filter(route=route, received_at__lt=now - timedelta(days=route.retention_days))
            # A delivery still queued may yet be sent or retried, so its submission has to stay.
            stuck = expired.filter(deliveries__status="queued").distinct()
            purgeable = expired.exclude(pk__in=stuck.values("pk"))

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
            batch = set(ids[start : start + BATCH_SIZE])
            # Stored files go first; a submission whose files can't be deleted is kept, so the next run retries it.
            for attachment in FormAttachment.objects.filter(submission_id__in=batch):
                try:
                    attachments.delete(attachment.object_name)
                except Exception as exc:
                    sentry_sdk.capture_exception(exc)
                    batch.discard(attachment.submission_id)
            # Deliveries and attachment rows cascade with their submission.
            FormSubmission.objects.filter(pk__in=batch).delete()
            deleted += len(batch)
        return deleted
