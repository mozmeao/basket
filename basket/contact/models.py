import re
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import models
from django.db.models.functions import Now
from django.utils import timezone

DEST_TYPES = [("gsheet", "Google Sheet"), ("salesforce", "Salesforce (Lead and Task)"), ("email", "Email (SES)")]

STATUS = [("queued", "queued"), ("delivered", "delivered"), ("failed", "failed")]

# Field types the public endpoint can validate; see basket.contact.intake_public.validate_fields.
FIELD_TYPES = ("text", "email", "url", "choice", "multichoice")
FIELD_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# File types attachments can be, detected from content; see basket.contact.attachments.
ATTACHMENT_TYPES = ("png", "jpeg", "gif", "webp", "pdf")
ATTACHMENT_KEYS = {"enabled", "field", "required", "max_files", "max_file_bytes", "max_total_bytes", "allowed_types"}
SCAN_STATUS = [("not_scanned", "not scanned")]
# How an email destination handles attachments: attach the files, link to them in the admin, or just say they exist.
EMAIL_ATTACHMENT_MODES = ("attach", "link", "omit")
RATE_RE = re.compile(r"^(\d+)/(\d*)([smhd])$")
_RATE_UNIT_SECONDS = {"s": 1, "m": 60, "h": 60 * 60, "d": 24 * 60 * 60}


def parse_rate(rate):
    """Split a django-ratelimit rate such as "5/h" or "10/15m" into (count, window in seconds); None if malformed."""
    match = RATE_RE.match(rate or "")
    if not match:
        return None
    count, multiplier, unit = match.groups()
    window = int(multiplier or 1) * _RATE_UNIT_SECONDS[unit]
    # "5/0h" would be a zero-length window.
    return (int(count), window) if window else None


def _origin_of(url):
    """scheme://host[:port] of a URL, or None if it can't be parsed (e.g. "https://[")."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    return f"{parts.scheme}://{parts.netloc}"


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

    # Public (browser) intake at /api/v1/intake/public/<form_id>/. See docs/intake.rst.
    public = models.BooleanField(
        default=False, db_default=False, help_text="Accept browser submissions on the public endpoint (in addition to signed partner posts)."
    )
    allowed_origins = models.JSONField(
        default=list, db_default=[], blank=True, help_text='Exact origins allowed to post, e.g. ["https://www.mozilla.org"]. Required when public.'
    )
    dev_origins = models.JSONField(
        default=list,
        db_default=[],
        blank=True,
        help_text='Extra origins for local development, e.g. ["http://localhost:8000"]; ignored unless INTAKE_ALLOW_DEV_ORIGINS is on.',
    )
    fields = models.JSONField(
        default=list,
        db_default=[],
        blank=True,
        help_text='Public field schema: [{"name": "email", "type": "email", "required": true, "max_length": 255}, '
        '{"name": "product", "type": "choice", "choices": ["firefox", "other"]}]. Types: ' + ", ".join(FIELD_TYPES) + ". "
        "Fields not listed are rejected.",
    )
    honeypot_field = models.CharField(
        max_length=64, blank=True, default="", db_default="", help_text="Hidden field bots fill in; a filled-in one gets a fake success."
    )
    redirect_success = models.URLField(
        max_length=500, blank=True, default="", db_default="", help_text="Where plain (no-JS) form posts go after success; on an allowed origin."
    )
    redirect_error = models.URLField(
        max_length=500, blank=True, default="", db_default="", help_text="Where plain (no-JS) form posts go after an error; on an allowed origin."
    )
    rate_limit = models.CharField(
        max_length=20, blank=True, default="", db_default="", help_text='Per-IP limit, e.g. "5/h". Blank uses INTAKE_PUBLIC_RATE_LIMIT.'
    )
    daily_cap = models.PositiveIntegerField(
        null=True, blank=True, help_text="Accepted public submissions per UTC day. Blank uses INTAKE_PUBLIC_DAILY_CAP."
    )
    attachments = models.JSONField(
        default=dict,
        db_default={},
        blank=True,
        help_text='File uploads on the public endpoint, e.g. {"enabled": true, "field": "attachment", "required": false, "max_files": 1, '
        '"max_file_bytes": 5242880, "max_total_bytes": 5242880, "allowed_types": ["png", "jpeg", "gif", "webp"]}. '
        "Types: " + ", ".join(ATTACHMENT_TYPES) + ", checked by content. {} means no uploads.",
    )

    def __str__(self):  # pragma: no cover
        return f"{self.name} ({self.form_id})"

    @property
    def effective_rate_limit(self):
        return self.rate_limit or settings.INTAKE_PUBLIC_RATE_LIMIT

    @property
    def effective_daily_cap(self):
        return self.daily_cap if self.daily_cap is not None else settings.INTAKE_PUBLIC_DAILY_CAP

    @property
    def attachment_settings(self):
        """The route's attachment settings with defaults filled in, or None when uploads are off."""
        config = self.attachments if isinstance(self.attachments, dict) else {}
        if not config.get("enabled"):
            return None
        max_files = config.get("max_files", 1)
        max_file_bytes = config.get("max_file_bytes", settings.INTAKE_ATTACHMENT_MAX_FILE_BYTES)
        return {
            "field": config.get("field", "attachment"),
            "required": config.get("required", False),
            "max_files": max_files,
            "max_file_bytes": max_file_bytes,
            "max_total_bytes": config.get("max_total_bytes", min(max_files * max_file_bytes, settings.INTAKE_ATTACHMENT_MAX_TOTAL_BYTES)),
            "allowed_types": config.get("allowed_types", list(ATTACHMENT_TYPES)),
        }

    def origins(self):
        """Origins the public endpoint accepts for this route right now."""
        origins = list(self.allowed_origins or [])
        if settings.INTAKE_ALLOW_DEV_ORIGINS:
            origins += list(self.dev_origins or [])
        return origins

    def clean(self):
        super().clean()
        errors = {}
        if self.retention_days is not None and not 1 <= self.retention_days <= settings.INTAKE_MAX_RETENTION_DAYS:
            errors["retention_days"] = f"Must be between 1 and {settings.INTAKE_MAX_RETENTION_DAYS} days."

        for name, schemes in (("allowed_origins", ("https",)), ("dev_origins", ("http", "https"))):
            message = self._clean_origins(getattr(self, name), schemes)
            if message:
                errors[name] = message
        if self.public and not self.allowed_origins:
            errors.setdefault("allowed_origins", "A public route needs at least one allowed origin.")

        if self.honeypot_field and not FIELD_NAME_RE.match(self.honeypot_field):
            errors["honeypot_field"] = "Use letters, digits, - and _ only (at most 64)."

        message = self._clean_fields()
        if message:
            errors["fields"] = message
        elif self.public and not self.fields:
            errors["fields"] = "A public route needs a field schema."

        message = self._clean_attachments()
        if message:
            errors["attachments"] = message

        # Redirects only ever go to the route's own origins, so the endpoint can't be used as an open redirect.
        if "allowed_origins" not in errors and "dev_origins" not in errors:
            permitted = set(self.allowed_origins) | set(self.dev_origins)
            for name in ("redirect_success", "redirect_error"):
                url = getattr(self, name)
                if url and _origin_of(url) not in permitted:
                    errors[name] = "Must be on one of the allowed origins."

        if self.rate_limit:
            parsed, ceiling = parse_rate(self.rate_limit), parse_rate(settings.INTAKE_PUBLIC_MAX_RATE_LIMIT)
            if parsed is None:
                errors["rate_limit"] = 'Use a rate like "5/h", "20/d" or "10/15m".'
            elif parsed[0] / parsed[1] > ceiling[0] / ceiling[1]:
                errors["rate_limit"] = f"Must be no more than {settings.INTAKE_PUBLIC_MAX_RATE_LIMIT}."

        if self.daily_cap is not None and not 1 <= self.daily_cap <= settings.INTAKE_PUBLIC_MAX_DAILY_CAP:
            errors["daily_cap"] = f"Must be between 1 and {settings.INTAKE_PUBLIC_MAX_DAILY_CAP}."

        if errors:
            raise ValidationError(errors)

    @staticmethod
    def _clean_origins(origins, schemes):
        if not isinstance(origins, list):
            return "Must be a JSON list of origins."
        for origin in origins:
            try:
                parts = urlsplit(origin) if isinstance(origin, str) else None
            except ValueError:
                parts = None
            # An origin is exactly scheme://host[:port]: no path, query, trailing slash or upper case.
            if not parts or parts.scheme not in schemes or not parts.netloc or origin != _origin_of(origin) or origin != origin.lower():
                return f"{origin!r} is not an origin: use {' or '.join(f'{scheme}://' for scheme in schemes)}host with no path, in lower case."
        return None

    def _clean_attachments(self):
        config = self.attachments
        if not isinstance(config, dict):
            return "Must be a JSON object ({} for no uploads)."
        unknown = set(config) - ATTACHMENT_KEYS
        if unknown:
            return f"Unknown keys: {', '.join(sorted(unknown))}"
        # Leave a key out to get its default; an explicit null would reach the endpoint as None.
        nulls = sorted(key for key, value in config.items() if value is None)
        if nulls:
            return f"Leave out keys rather than setting them to null: {', '.join(nulls)}"
        if not isinstance(config.get("enabled", False), bool) or not isinstance(config.get("required", False), bool):
            return "enabled and required must be true or false."
        if not config.get("enabled"):
            return None
        if self.active and not settings.INTAKE_ATTACHMENTS_BUCKET:
            return "Uploads need INTAKE_ATTACHMENTS_BUCKET set before the route can be active."

        field = config.get("field", "attachment")
        schema = self.fields if isinstance(self.fields, list) else []
        # Only well-formed names: a bad schema is reported by _clean_fields, and must not crash this check.
        schema_names = {item["name"] for item in schema if isinstance(item, dict) and isinstance(item.get("name"), str)}
        if not isinstance(field, str) or not FIELD_NAME_RE.match(field):
            return "field must be a name of letters, digits, - and _ only."
        if field in schema_names or field == self.honeypot_field:
            return f"field {field!r} is already used by the field schema or honeypot."

        limits = {
            "max_files": settings.INTAKE_ATTACHMENT_MAX_FILES,
            "max_file_bytes": settings.INTAKE_ATTACHMENT_MAX_FILE_BYTES,
            "max_total_bytes": settings.INTAKE_ATTACHMENT_MAX_TOTAL_BYTES,
        }
        for key, ceiling in limits.items():
            value = config.get(key)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= ceiling):
                return f"{key} must be a whole number from 1 to {ceiling}."

        allowed_types = config.get("allowed_types")
        if allowed_types is not None and (
            not isinstance(allowed_types, list) or not allowed_types or any(kind not in ATTACHMENT_TYPES for kind in allowed_types)
        ):
            return f"allowed_types must be a non-empty list from: {', '.join(ATTACHMENT_TYPES)}"
        return None

    def _clean_fields(self):
        if not isinstance(self.fields, list):
            return "Must be a JSON list of field definitions."
        names = set()
        for field in self.fields:
            if not isinstance(field, dict) or not isinstance(field.get("name"), str) or not FIELD_NAME_RE.match(field["name"]):
                return f"Each field needs a name of letters, digits, - and _ only: {field!r}"
            name = field["name"]
            if name in names:
                return f"Field {name!r} is defined more than once."
            if name == self.honeypot_field:
                return f"Field {name!r} is also the honeypot field."
            names.add(name)

            unknown_keys = set(field) - {"name", "type", "required", "max_length", "choices"}
            if unknown_keys:
                return f"Field {name!r} has unknown keys: {', '.join(sorted(unknown_keys))}"
            if field.get("type") not in FIELD_TYPES:
                return f"Field {name!r} needs a type, one of: {', '.join(FIELD_TYPES)}"
            if not isinstance(field.get("required", False), bool):
                return f"Field {name!r}: required must be true or false."
            max_length = field.get("max_length")
            if max_length is not None and (
                not isinstance(max_length, int) or isinstance(max_length, bool) or not 1 <= max_length <= settings.INTAKE_PUBLIC_MAX_FIELD_LENGTH
            ):
                return f"Field {name!r}: max_length must be a whole number from 1 to {settings.INTAKE_PUBLIC_MAX_FIELD_LENGTH}."

            choices = field.get("choices")
            if field["type"] in ("choice", "multichoice"):
                if not isinstance(choices, list) or not choices or not all(isinstance(choice, str) and choice for choice in choices):
                    return f"Field {name!r} needs a non-empty list of choices."
            elif choices is not None:
                return f"Field {name!r}: only choice and multichoice fields take choices."
        return None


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
        "timestamp_fields sets the date field to when the submission was received, if the checkbox was ticked) -- "
        'email: {"to": ["team@mozilla.com"], "subject": "...", "reply_to_field": "email", "attachments": "attach"} '
        "(reply_to_field optional; attachments is attach, link to the admin, or omit, default attach)",
    )
    field_map = models.JSONField(
        blank=True,
        default=dict,
        help_text='gsheet: {"email": "Business Email", "first_name": "First Name"} -- CMS field to the '
        "sheet's own header text (row 1), matched at delivery time -- not a fixed column letter, so "
        "reordering columns or adding new ones later doesn't misalign already-delivered rows. "
        'salesforce: {"email": "Email", "last_name": "LastName"} -- CMS field to the Salesforce Lead API field name; '
        "LastName and Company must be mapped or set in static_fields (a static value is the fallback when the mapped field is blank). "
        'email: {"url": "Website URL", "details": "Details"} -- CMS field to the label shown in the email, in this order.',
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

        # field_map may be blank for email (list every field). A blank gsheet map would write empty rows; Salesforce's
        # required-field check below catches its own.
        # None is left to the field's own null check.
        if self.dest_type == "gsheet" and self.field_map is not None:
            self._clean_field_map()  # rejects [] and other non-objects
            if not self.field_map:
                raise ValidationError({"field_map": "gsheet needs at least one mapped field."})

        # Unconditional, so an empty list can't slip past and crash every delivery.
        if self.dest_type == "salesforce":
            self._clean_salesforce_config()
            self._clean_field_map()
            self._clean_salesforce_required_fields()

        if self.dest_type == "email":
            self._clean_email_config()
            if self.field_map:
                self._clean_field_map()

    def _clean_email_config(self):
        if not isinstance(self.config, dict):
            raise ValidationError({"config": "email config must be a JSON object."})

        recipients = self.config.get("to")
        if not isinstance(recipients, list) or not recipients:
            raise ValidationError({"config": "email config needs to: a non-empty list of addresses."})
        allowed_domains = {domain.lower() for domain in settings.INTAKE_EMAIL_ALLOWED_RECIPIENT_DOMAINS}
        for address in recipients:
            try:
                validate_email(address)
            except (ValidationError, TypeError):
                raise ValidationError({"config": f"email to: {address!r} is not a valid address."}) from None
            # Exact domain, so a lookalike subdomain can't slip through; SES's IAM policy enforces the same.
            if address.rsplit("@", 1)[1].lower() not in allowed_domains:
                raise ValidationError({"config": f"email to: {address!r} is not in an allowed domain ({', '.join(sorted(allowed_domains))})."})

        subject = self.config.get("subject")
        if not isinstance(subject, str) or not subject.strip() or any(char in subject for char in "\r\n"):
            raise ValidationError({"config": "email config needs subject: one line of non-empty text."})

        reply_to_field = self.config.get("reply_to_field")
        if reply_to_field is not None:
            if not isinstance(reply_to_field, str) or not reply_to_field:
                raise ValidationError({"config": "email reply_to_field must be a field name when set."})
            # Only checkable for routes with a schema; signed partners send free-form data.
            try:
                route_fields = self.route.fields or []
            except FormRoute.DoesNotExist:
                route_fields = []
            schema = {field.get("name"): field.get("type") for field in route_fields if isinstance(field, dict)}
            if schema and schema.get(reply_to_field) != "email":
                raise ValidationError({"config": f"email reply_to_field {reply_to_field!r} must be an email field in the route's schema."})

        if self.config.get("attachments", "attach") not in EMAIL_ATTACHMENT_MODES:
            raise ValidationError({"config": f"email attachments must be one of: {', '.join(EMAIL_ATTACHMENT_MODES)}"})

        unknown = set(self.config) - {"to", "subject", "reply_to_field", "attachments"}
        if unknown:
            raise ValidationError({"config": f"email config has unknown keys: {', '.join(sorted(unknown))}"})

    def _clean_field_map(self):
        target_description = {"gsheet": "header text", "salesforce": "Salesforce field names"}.get(self.dest_type, "labels")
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
    # Set by the public endpoint and returned to the visitor; nullable so signed posts and older rows don't need one.
    request_id = models.UUIDField(null=True, blank=True, db_index=True)

    def __str__(self):  # pragma: no cover
        return f"{self.route.form_id} @ {self.received_at:%Y-%m-%d %H:%M}"


class FormAttachment(models.Model):
    """A file uploaded with a public submission, stored in GCS. The visitor's filename is never kept."""

    submission = models.ForeignKey(FormSubmission, on_delete=models.CASCADE, related_name="attachments")
    position = models.PositiveSmallIntegerField(help_text="1-based order in the submission.")
    object_name = models.CharField(max_length=500, help_text="GCS object in INTAKE_ATTACHMENTS_BUCKET.")
    file_type = models.CharField(max_length=10, help_text="Detected from content: " + ", ".join(ATTACHMENT_TYPES))
    content_type = models.CharField(max_length=100)
    size = models.PositiveIntegerField(help_text="Bytes.")
    sha256 = models.CharField(max_length=64)
    # Only not_scanned for now; virus scanning (WT-2070) adds pending, clean, infected and error.
    scan_status = models.CharField(max_length=20, choices=SCAN_STATUS, default="not_scanned")

    class Meta:
        ordering = ["submission", "position"]
        unique_together = ("submission", "position")

    def __str__(self):  # pragma: no cover
        return f"{self.submission_id} attachment {self.position} ({self.file_type}, {self.size} bytes)"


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
    # When the status last changed. A failed delivery is only final once RQ's retry window has passed since then;
    # see purge_intake_submissions.
    updated_at = models.DateTimeField(default=timezone.now, db_default=Now())

    class Meta:
        unique_together = ("submission", "destination")

    def __str__(self):  # pragma: no cover
        return f"{self.submission_id} -> {self.destination_id} @ row {self.row_number}"
