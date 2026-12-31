"""Attachments for public intake: bounded upload parsing, type detection by content, and GCS storage."""

import hashlib
from io import BytesIO

from django.conf import settings
from django.core.files.uploadedfile import InMemoryUploadedFile
from django.core.files.uploadhandler import FileUploadHandler, StopUpload

from google.api_core.exceptions import NotFound
from google.cloud import storage

# type: (content type, file extension, signature check on the first bytes). The filename and the browser's
# Content-Type are never trusted.
FILE_TYPES = {
    "png": ("image/png", "png", lambda head: head.startswith(b"\x89PNG\r\n\x1a\n")),
    "jpeg": ("image/jpeg", "jpg", lambda head: head.startswith(b"\xff\xd8\xff")),
    "gif": ("image/gif", "gif", lambda head: head.startswith((b"GIF87a", b"GIF89a"))),
    "webp": ("image/webp", "webp", lambda head: head[:4] == b"RIFF" and head[8:12] == b"WEBP"),
    "pdf": ("application/pdf", "pdf", lambda head: head.startswith(b"%PDF-")),
}
HEAD_BYTES = 16


def detect_type(head):
    for file_type, (_content_type, _extension, matches) in FILE_TYPES.items():
        if matches(head):
            return file_type
    return None


def content_type_of(file_type):
    return FILE_TYPES[file_type][0]


def extension_of(file_type):
    return FILE_TYPES[file_type][1]


class LimitedUploadHandler(FileUploadHandler):
    """Keeps uploads in memory and stops parsing as soon as a limit is crossed, rather than reading the whole body.

    Only files in the route's attachment field are accepted (none when uploads are off). The total body was
    already capped by Content-Length, so memory use is bounded. After parsing, `error` is None or
    (code, extra) for the view to report.
    """

    def __init__(self, request, field=None, max_files=0, max_file_bytes=0):
        super().__init__(request)
        self.field = field
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self.count = 0
        self.error = None

    def _stop(self, code, **extra):
        self.error = (code, extra)
        # connection_reset=False: drain the rest of the body so the client still gets our response.
        raise StopUpload(connection_reset=False)

    def new_file(self, field_name, *args, **kwargs):
        super().new_file(field_name, *args, **kwargs)
        if field_name != self.field:
            self._stop("invalid_fields", fields=[{"field": None, "code": "unknown_field"}])
        self.count += 1
        if self.count > self.max_files:
            self._stop("too_many_files", limit=self.max_files)
        self.buffer = BytesIO()
        self.received = 0

    def receive_data_chunk(self, raw_data, start):
        self.received += len(raw_data)
        if self.received > self.max_file_bytes:
            self._stop("file_too_large", attachment=self.count, limit=self.max_file_bytes)
        self.buffer.write(raw_data)
        return None

    def file_complete(self, file_size):
        self.buffer.seek(0)
        return InMemoryUploadedFile(
            file=self.buffer,
            field_name=self.field_name,
            name="upload",  # the visitor's filename is never used
            content_type=self.content_type,
            size=file_size,
            charset=self.charset,
            content_type_extra=self.content_type_extra,
        )


def inspect(uploaded):
    """Read an uploaded file: returns (bytes, detected type or None, sha256 hex)."""
    uploaded.seek(0)
    data = uploaded.read()
    return data, detect_type(data[:HEAD_BYTES]), hashlib.sha256(data).hexdigest()


def object_name(form_id, request_id, attachment_id):
    # Never derived from anything the visitor sent. The clean/ prefix leaves room for pending/ and
    # quarantine/ once virus scanning exists.
    return f"clean/{form_id}/{request_id}/{attachment_id}"


_client = None


def _bucket():
    global _client
    if _client is None:
        _client = storage.Client()
    return _client.bucket(settings.INTAKE_ATTACHMENTS_BUCKET)


def upload(name, data, content_type):
    # if_generation_match=0: never overwrite an existing object.
    _bucket().blob(name).upload_from_string(data, content_type=content_type, if_generation_match=0)


def download(name):
    return _bucket().blob(name).download_as_bytes()


def delete(name):
    try:
        _bucket().blob(name).delete()
    except NotFound:
        pass
