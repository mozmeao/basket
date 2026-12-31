"""Email delivery for form intake: one plain-text message per submission, sent through the default email backend."""

import smtplib
import unicodedata

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import BadHeaderError, EmailMessage, get_connection
from django.core.mail.backends.smtp import EmailBackend as SMTPBackend
from django.core.mail.message import sanitize_address
from django.core.validators import validate_email
from django.urls import reverse

from google.api_core.exceptions import NotFound

from basket.contact import attachments as attachment_storage


class EmailConfigError(Exception):
    """A problem with configuration rather than the mail server, so retrying won't help."""


class StrictSMTPBackend(SMTPBackend):
    """Django's SMTP backend, except that a partial recipient refusal raises instead of passing silently.

    smtplib's sendmail() only raises when every recipient is refused; otherwise it returns the refused ones, which
    Django's backend drops. Same EMAIL_* settings as the default backend.
    """

    def _send(self, email_message):
        if not email_message.recipients():
            return False
        encoding = email_message.encoding or settings.DEFAULT_CHARSET
        from_email = sanitize_address(email_message.from_email, encoding)
        recipients = [sanitize_address(address, encoding) for address in email_message.recipients()]
        refused = self.connection.sendmail(from_email, recipients, email_message.message().as_bytes(linesep="\r\n"))
        if refused:
            # The others did get it, so a retry duplicates their copy; better than one recipient silently missing it.
            raise smtplib.SMTPRecipientsRefused(refused)
        return True


def get_intake_connection():
    """The strict SMTP backend when the default backend is SMTP (production); otherwise the default (console, locmem)."""
    if settings.EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend":
        return get_connection("basket.contact.backends.intake_email.StrictSMTPBackend")
    return get_connection()


def _one_line(value):
    # Header values: no line breaks or other control characters.
    return "".join(" " if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") else char for char in str(value)).strip()


def _as_text(value):
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    return "" if value is None else str(value)


def _reply_to(data, field):
    address = _one_line(data.get(field, "")) if field else ""
    if not address:
        return []
    try:
        validate_email(address)
    except ValidationError:
        return []
    return [address]


def build_body(submission, destination):
    data = submission.payload.get("data") or {}
    field_map = destination.field_map or {field: field for field in data}
    lines = []
    for field, label in field_map.items():
        value = _as_text(data.get(field, "")).strip()
        if "\n" in value:
            lines.append(f"{label}:")
            lines.extend(f"    {line}" for line in value.splitlines())
        else:
            lines.append(f"{label}: {value}")

    files = list(submission.attachments.all())
    if files:
        mode = destination.config.get("attachments", "attach")
        lines.append("")
        if mode == "attach":
            lines.append(f"Attachments: {len(files)}, attached to this email.")
        elif mode == "link":
            lines.append("Attachments (Basket admin login required):")
            lines.extend(f"    {file.position}. {file.file_type}, {file.size} bytes: {admin_attachment_url(file)}" for file in files)
        else:
            lines.append(f"Attachments: {len(files)}, available in the Basket admin.")

    route = submission.route
    lines += [
        "",
        "--",
        f"Form: {route.name} ({route.form_id})",
        f"Submission: {submission.pk}",
        f"Request ID: {submission.request_id or '-'}",
        f"Received: {submission.received_at:%Y-%m-%d %H:%M:%S} UTC",
        f"Source: {submission.source_url or '-'}",
    ]
    return "\n".join(lines) + "\n"


def admin_attachment_url(attachment):
    path = reverse("admin:contact_formsubmission_attachment", args=[attachment.submission_id, attachment.position])
    return settings.INTAKE_ADMIN_BASE_URL.rstrip("/") + path


def build_message(submission, destination):
    if not settings.INTAKE_EMAIL_FROM:
        raise EmailConfigError("INTAKE_EMAIL_FROM is not set")
    config = destination.config
    # Short reference in the subject so replies and searches find the submission; the full ID is in the body.
    reference = str(submission.request_id)[:8] if submission.request_id else f"#{submission.pk}"
    message = EmailMessage(
        connection=get_intake_connection(),
        subject=f"{_one_line(config['subject'])} [{reference}]",
        body=build_body(submission, destination),
        from_email=settings.INTAKE_EMAIL_FROM,
        # Recipients only ever come from the destination's config, never from the submission.
        to=list(config["to"]),
        reply_to=_reply_to(submission.payload.get("data") or {}, config.get("reply_to_field")),
    )
    if config.get("attachments", "attach") == "attach":
        for file in submission.attachments.all():
            # A neutral name: the visitor's filename is never kept.
            name = f"attachment-{file.position}.{attachment_storage.extension_of(file.file_type)}"
            message.attach(name, attachment_storage.download(file.object_name), file.content_type)
    return message


def is_permanent_error(exc):
    """True when retrying the same message can't succeed: bad configuration, or the server rejected it outright (5xx)."""
    # NotFound: the stored attachment is gone (e.g. purged), so it can never be attached.
    if isinstance(exc, EmailConfigError | BadHeaderError | KeyError | TypeError | ValueError | NotFound):
        return True
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return all(code >= 500 for code, _message in exc.recipients.values())
    # Authentication failures (535) are a credentials problem that an infra fix resolves, so keep retrying those.
    if isinstance(exc, smtplib.SMTPSenderRefused | smtplib.SMTPDataError):
        return exc.smtp_code >= 500
    return False
