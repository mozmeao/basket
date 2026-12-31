"""Storing intake submissions and queueing their deliveries, shared by the signed and public endpoints."""

from django.db import transaction
from django.db.models.functions import Now

from basket.base.rq import sentry_capture

from .intake_tasks import DELIVERY_TASKS
from .models import FormAttachment, FormDelivery, FormSubmission


def create_submission(route, payload, source_url="", attachments=(), **fields):
    """Store a submission with one queued delivery per active destination, then queue those deliveries.

    attachments are FormAttachment field dicts for files already stored in GCS.
    """
    with transaction.atomic():
        submission = FormSubmission.objects.create(route=route, payload=payload, source_url=source_url, **fields)
        FormAttachment.objects.bulk_create(FormAttachment(submission=submission, **attachment) for attachment in attachments)
        destinations = [destination for destination in route.destinations.filter(active=True) if destination.dest_type in DELIVERY_TASKS]
        FormDelivery.objects.bulk_create(FormDelivery(submission=submission, destination=destination) for destination in destinations)
    # After the commit, so a worker never picks up a job for rows it can't see yet. The submission is stored by now,
    # so nothing here may raise: callers treat an exception as "not stored" and clean up (e.g. delete its files).
    try:
        enqueue_deliveries(submission)
    except Exception as exc:
        # Deliveries left queued are reported by purge_intake_submissions.
        sentry_capture(exc, "failed")
    return submission


def enqueue_deliveries(submission):
    """Queue an RQ job for each queued delivery on the submission.

    The submission is already stored, so a queueing failure marks that delivery failed (where an admin can resend it)
    rather than failing the request.
    """
    deliveries = submission.deliveries.filter(status="queued").select_related("destination")
    for delivery in deliveries:
        try:
            DELIVERY_TASKS[delivery.destination.dest_type].delay(submission.id, delivery.destination_id)
        except Exception as exc:
            sentry_capture(exc, "failed")
            FormDelivery.objects.filter(pk=delivery.pk, status="queued").update(
                status="failed", error=f"Could not queue delivery: {exc}"[:2000], updated_at=Now()
            )
            FormSubmission.objects.filter(pk=submission.pk).update(status="failed")
