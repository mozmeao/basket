from django.contrib import admin, messages

import requests

from .backends.salesforce import SalesforceError, SalesforceRetryableError, sample_lead_values
from .intake_tasks import DELIVERY_TASKS
from .models import FormDelivery, FormDestination, FormRoute, FormSubmission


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


@admin.register(FormSubmission)
class FormSubmissionAdmin(admin.ModelAdmin):
    inlines = [FormDeliveryInline]
    list_display = ["route", "status", "received_at", "source_url"]
    list_filter = ["status", "route"]
    readonly_fields = ["route", "payload", "source_url", "received_at", "status"]
    actions = ["resend_failed_deliveries"]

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
            if task is None or not FormDelivery.objects.filter(pk=delivery.pk, status="failed").update(status="queued"):
                continue
            try:
                task.delay(delivery.submission_id, delivery.destination_id)
            except Exception as exc:
                # Back to failed so it can be resent, unless a job got to it in the meantime.
                FormDelivery.objects.filter(pk=delivery.pk, status="queued").update(status="failed")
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
