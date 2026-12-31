from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

DEST_TYPES = [("gsheet", "Google Sheet"), ("salesforce", "Salesforce (Lead and Task)")]

STATUS = [("queued", "queued"), ("delivered", "delivered"), ("failed", "failed")]


class FormRoute(models.Model):
    form_id = models.SlugField(unique=True, help_text='e.g. "enterprise-contact"')
    name = models.CharField(max_length=255, help_text='e.g. "Enterprise Contact Form"')
    active = models.BooleanField(default=False)
    created_by = models.CharField(max_length=255, help_text="Email, for audit trail")
    created_at = models.DateTimeField(auto_now_add=True)
    retention_days = models.PositiveIntegerField(
        default=90,
        db_default=90,
        help_text="Days to keep stored submissions; purge_intake_submissions deletes them after this, once every delivery has finished.",
    )

    def __str__(self):  # pragma: no cover
        return f"{self.name} ({self.form_id})"

    def clean(self):
        super().clean()
        if self.retention_days is not None and not 1 <= self.retention_days <= settings.INTAKE_MAX_RETENTION_DAYS:
            raise ValidationError({"retention_days": f"Must be between 1 and {settings.INTAKE_MAX_RETENTION_DAYS} days."})


class FormDestination(models.Model):
    route = models.ForeignKey(FormRoute, on_delete=models.CASCADE, related_name="destinations")
    dest_type = models.CharField(max_length=20, choices=DEST_TYPES)
    label = models.CharField(max_length=255)
    config = models.JSONField(
        blank=True,
        default=dict,
        help_text='gsheet: {"sheet_id": "...", "tab": "Responses"} -- '
        'salesforce: {"static_fields": {"Company": "[not provided]"}, "task_subject": "...", '
        '"timestamp_fields": {"opt_in": "Terms_Accepted_Date__c"}} (all optional; '
        "timestamp_fields sets the date field to when the submission was received, if the checkbox was ticked)",
    )
    field_map = models.JSONField(
        help_text='gsheet: {"email": "Business Email", "first_name": "First Name"} -- CMS field to the '
        "sheet's own header text (row 1), matched at delivery time -- not a fixed column letter, so "
        "reordering columns or adding new ones later doesn't misalign already-delivered rows. "
        'salesforce: {"email": "Email", "last_name": "LastName"} -- CMS field to the Salesforce Lead API field name; '
        "LastName and Company must be mapped or set in static_fields (a static value is the fallback when the mapped field is blank)."
    )
    active = models.BooleanField(default=True)
    next_row = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Sheet row the next gsheet delivery will claim; managed automatically, do not edit.",
    )

    def __str__(self):  # pragma: no cover
        return f"{self.label} ({self.dest_type})"

    def clean(self):
        super().clean()
        # config may be blank (Salesforce needs no keys), so gsheet checks {} itself.
        if self.dest_type == "gsheet" and self.config is not None:
            if not isinstance(self.config, dict):
                raise ValidationError({"config": "gsheet config must be a JSON object."})
            missing = [key for key in ("sheet_id", "tab") if not isinstance(self.config.get(key), str) or not self.config[key].strip()]
            if missing:
                raise ValidationError({"config": f"gsheet config needs non-empty values for: {', '.join(missing)}"})

        if self.dest_type == "gsheet" and self.field_map:
            self._clean_field_map()

        # Unconditional, so an empty list can't slip past and crash every delivery.
        if self.dest_type == "salesforce":
            self._clean_salesforce_config()
            self._clean_field_map()
            self._clean_salesforce_required_fields()

    def _clean_field_map(self):
        target_description = "header text" if self.dest_type == "gsheet" else "Salesforce field names"
        if not isinstance(self.field_map, dict):
            raise ValidationError({"field_map": f"{self.dest_type} field_map must be a JSON object mapping CMS field to {target_description}."})

        bad = {field: value for field, value in self.field_map.items() if not isinstance(value, str) or not value.strip()}
        if bad:
            raise ValidationError({"field_map": f"{self.dest_type} field_map values must be non-empty {target_description}: {bad}"})

        # Salesforce field names are case-insensitive.
        values = [value.lower() if self.dest_type == "salesforce" else value for value in self.field_map.values()]
        duplicates = {value for value in values if values.count(value) > 1}
        if duplicates:
            raise ValidationError({"field_map": f"{self.dest_type} field_map values must be unique -- mapped more than once: {duplicates}"})

    def _clean_salesforce_config(self):
        if not isinstance(self.config, dict):
            raise ValidationError({"config": "salesforce config must be a JSON object."})

        static_fields = self.config.get("static_fields", {})
        # Blank values would count toward the required fields but leave them empty in Salesforce.
        if not isinstance(static_fields, dict) or any(not isinstance(value, str) or not value.strip() for value in static_fields.values()):
            raise ValidationError({"config": "salesforce static_fields must be a JSON object of Salesforce field name to non-empty text."})

        task_subject = self.config.get("task_subject")
        if task_subject is not None and (not isinstance(task_subject, str) or not task_subject.strip()):
            raise ValidationError({"config": "salesforce task_subject must be non-empty text when set."})

        timestamp_fields = self.config.get("timestamp_fields", {})
        if not isinstance(timestamp_fields, dict) or any(not isinstance(value, str) or not value.strip() for value in timestamp_fields.values()):
            raise ValidationError(
                {"config": "salesforce timestamp_fields must be a JSON object of CMS checkbox field to Salesforce date field name."}
            )

    def _clean_salesforce_required_fields(self):
        # Lead requires these, so catch a missing one here instead of failing every delivery.
        provided = {name.lower() for name in [*self.field_map.values(), *self.config.get("static_fields", {})]}
        missing = [name for name in ("LastName", "Company") if name.lower() not in provided]
        if missing:
            raise ValidationError(
                {"field_map": f"salesforce Leads require {', '.join(missing)}: map a CMS field to it or set it in config static_fields."}
            )


class FormSubmission(models.Model):
    route = models.ForeignKey(FormRoute, on_delete=models.PROTECT, related_name="submissions")
    payload = models.JSONField(help_text="Raw, unmodified CMS data")
    source_url = models.URLField(blank=True, max_length=2000)
    received_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, choices=STATUS, default="queued")

    def __str__(self):  # pragma: no cover
        return f"{self.route.form_id} @ {self.received_at:%Y-%m-%d %H:%M}"


class FormDelivery(models.Model):
    # Per-destination status, plus the claimed row so an RQ retry reuses it.
    submission = models.ForeignKey(FormSubmission, on_delete=models.CASCADE, related_name="deliveries")
    destination = models.ForeignKey(FormDestination, on_delete=models.CASCADE, related_name="deliveries")
    status = models.CharField(max_length=20, choices=STATUS, default="queued")
    row_number = models.PositiveIntegerField(null=True, blank=True)
    # db_default so inserts from pods still on the old code don't fail mid-deploy.
    external_id = models.CharField(
        max_length=64, blank=True, default="", db_default="", help_text="salesforce: id of the Lead created for this submission."
    )
    error = models.TextField(blank=True, default="", db_default="", help_text="Reason for the last failed attempt; cleared once delivered.")

    class Meta:
        unique_together = ("submission", "destination")

    def __str__(self):  # pragma: no cover
        return f"{self.submission_id} -> {self.destination_id} @ row {self.row_number}"
