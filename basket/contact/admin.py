from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models.functions import Now
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.urls import path, reverse
from django.utils.html import format_html

import requests
from google.api_core.exceptions import NotFound

from . import attachments
from .backends.salesforce import SalesforceError, SalesforceRetryableError, sample_lead_values
from .intake_tasks import DELIVERY_TASKS
from .models import FormAttachment, FormDelivery, FormDestination, FormRoute, FormSubmission


class FormDestinationInline(admin.TabularInline):
    model = FormDestination
    extra = 1
    readonly_fields = ["next_row"]


@admin.register(FormRoute)
class FormRouteAdmin(admin.ModelAdmin):
    inlines = [FormDestinationInline]
    list_display = ["form_id", "name", "active", "public", "retention_days", "created_by", "created_at"]
    list_filter = ["active", "public"]
    actions = ["test_delivery"]
    fieldsets = [
        (None, {"fields": ["form_id", "name", "active", "created_by", "retention_days"]}),
        (
            "Public intake",
            {
                "description": "Browser posts to /api/v1/intake/public/&lt;form_id&gt;/. Signed partner posts are unaffected by these settings.",
                "fields": [
                    "public",
                    "allowed_origins",
                    "dev_origins",
                    "fields",
                    "honeypot_field",
                    "redirect_success",
                    "redirect_error",
                    "rate_limit",
                    "daily_cap",
                    "attachments",
                ],
            },
        ),
    ]

    @admin.action(
        description="Send a test submission through each active destination "
        "(writes a real row to a Google Sheet, a real Lead and Task to Salesforce, or sends a real email)",
        permissions=["change"],
    )
    def test_delivery(self, request, queryset):
        for route in queryset:
            destinations = route.destinations.filter(active=True)
            if not destinations.exists():
                self.message_user(request, f"{route.form_id}: no active destinations to test.", messages.WARNING)
                continue

            schema_fields = {field["name"] for field in route.fields or [] if isinstance(field, dict) and "name" in field}
            fields = {field for destination in destinations for field in destination.field_map} | schema_fields | {"email", "first_name"}
            data = {field: f"basket-admin-test_{field}" for field in fields}
            data["email"] = "basket-admin-test_email@example.invalid"
            # Salesforce rejects free text in picklist, email, number and date fields, so send values it accepts.
            for destination in destinations:
                if destination.dest_type == "salesforce":
                    data.update(dict.fromkeys(destination.config.get("timestamp_fields", {}), True))
                    try:
                        data.update(sample_lead_values(destination.field_map, data["email"]))
                    except (SalesforceError, SalesforceRetryableError, requests.RequestException):
                        pass  # the delivery below hits the same error and reports it

            submission = FormSubmission.objects.create(
                route=route,
                payload={"form_id": route.form_id, "data": data, "source_url": ""},
            )
            for destination in destinations:
                task = DELIVERY_TASKS.get(destination.dest_type)
                if task is None:
                    msg = f"{route.form_id} -> {destination.label}: skipped, unsupported dest_type {destination.dest_type!r}."
                    self.message_user(request, msg, messages.WARNING)
                    continue
                try:
                    task(submission.id, destination.id)
                except Exception as exc:
                    self.message_user(request, f"{route.form_id} -> {destination.label}: failed ({exc})", messages.ERROR)
                    continue

                # Permanent errors are recorded on the delivery without raising, so check it.
                delivery = FormDelivery.objects.filter(submission=submission, destination=destination).first()
                if delivery and delivery.status == "failed":
                    self.message_user(request, f"{route.form_id} -> {destination.label}: failed ({delivery.error})", messages.ERROR)
                else:
                    self.message_user(request, f"{route.form_id} -> {destination.label}: delivered successfully.", messages.SUCCESS)


class FormDeliveryInline(admin.TabularInline):
    model = FormDelivery
    fields = ["destination", "status", "row_number", "external_id", "error"]
    readonly_fields = ["destination", "status", "row_number", "external_id", "error"]
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


class FormAttachmentInline(admin.TabularInline):
    model = FormAttachment
    fields = ["position", "file_type", "size", "sha256", "scan_status", "download"]
    readonly_fields = fields
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    @admin.display(description="File")
    def download(self, obj):
        url = reverse("admin:contact_formsubmission_attachment", args=[obj.submission_id, obj.position])
        return format_html('<a href="{}">Download</a>', url)


@admin.register(FormSubmission)
class FormSubmissionAdmin(admin.ModelAdmin):
    inlines = [FormDeliveryInline, FormAttachmentInline]
    list_display = ["route", "status", "received_at", "source_url"]
    list_filter = ["status", "route"]
    readonly_fields = ["route", "payload", "source_url", "received_at", "status", "request_id"]
    search_fields = ["request_id"]
    actions = ["resend_failed_deliveries"]

    def get_urls(self):
        view = self.admin_site.admin_view(self.attachment_view)
        return [path("<int:submission_id>/attachment/<int:position>/", view, name="contact_formsubmission_attachment"), *super().get_urls()]

    def attachment_view(self, request, submission_id, position):
        if not self.has_view_permission(request):
            raise PermissionDenied
        attachment = get_object_or_404(FormAttachment, submission_id=submission_id, position=position)
        try:
            data = attachments.download(attachment.object_name)
        except NotFound:
            raise Http404("This attachment is no longer stored.") from None
        response = HttpResponse(data, content_type=attachment.content_type)
        # Always a download, never rendered in the admin's origin; the type was checked by content on upload.
        filename = f"submission-{submission_id}-attachment-{position}.{attachments.extension_of(attachment.file_type)}"
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Security-Policy"] = "default-src 'none'; sandbox"
        return response

    @admin.action(
        description="Resend failed deliveries (if a failed delivery actually reached Salesforce, the resend can log the submission a second time)",
        permissions=["resend"],
    )
    def resend_failed_deliveries(self, request, queryset):
        failed = FormDelivery.objects.filter(submission__in=queryset, status="failed", destination__active=True).select_related("destination")
        resent = not_queued = 0
        for delivery in failed:
            task = DELIVERY_TASKS.get(delivery.destination.dest_type)
            # Claim the row first so a double click can't enqueue it twice.
            if task is None or not FormDelivery.objects.filter(pk=delivery.pk, status="failed").update(status="queued", updated_at=Now()):
                continue
            try:
                task.delay(delivery.submission_id, delivery.destination_id)
            except Exception as exc:
                # Back to failed so it can be resent, unless a job got to it in the meantime.
                FormDelivery.objects.filter(pk=delivery.pk, status="queued").update(status="failed", updated_at=Now())
                self.message_user(request, f"Could not queue {delivery.destination.label} for resend: {exc}", messages.ERROR)
                not_queued += 1
                continue
            resent += 1

        if resent:
            self.message_user(request, f"Queued {resent} failed deliver{'y' if resent == 1 else 'ies'} to resend.", messages.SUCCESS)
        elif not not_queued:
            self.message_user(request, "No failed deliveries to resend for the selected submissions.", messages.WARNING)

    def has_resend_permission(self, request):
        # Submissions are read-only, so resending needs change permission on deliveries instead.
        return request.user.has_perm("contact.change_formdelivery")

    def has_add_permission(self, request):
        # Audit trail: only the intake endpoint and the test action create these.
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
