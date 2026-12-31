.. This Source Code Form is subject to the terms of the Mozilla Public
.. License, v. 2.0. If a copy of the MPL was not distributed with this
.. file, You can obtain one at http://mozilla.org/MPL/2.0/.

.. _intake-public:

==========================
 Public form intake
==========================

Static sites can post forms straight from the browser to Basket. Basket checks the
submission, stores it, and delivers it to the route's destinations: email, Google
Sheets or Salesforce. Forms are configured as a **Form route** in the Django admin.

The signed partner endpoint (``POST /api/v1/intake/``, HMAC-signed JSON) is separate
and doesn't change. One route can accept signed posts, public posts or both.

Endpoint
========

::

    POST /api/v1/intake/public/<form_id>/
    Content-Type: multipart/form-data  or  application/x-www-form-urlencoded

The form ID is the route's ``form_id``. The request body is the form's fields, as a
browser sends them for ``<form>`` or ``fetch(url, {method: "POST", body: new FormData(form)})``.
JSON bodies aren't accepted.

Without JavaScript::

    <form action="https://basket.mozilla.org/api/v1/intake/public/trademark-misuse-report/"
          method="post" enctype="multipart/form-data">

With JavaScript, send ``Accept: application/json`` and read the JSON response.

HTML or JSON
------------

* ``Sec-Fetch-Mode: navigate`` (a plain form post) gets HTML. Page scripts can't
  set this header.
* Otherwise, if ``Accept`` prefers ``text/html``, the response is HTML.
* Otherwise the response is JSON.

HTML responses are a ``303 See Other`` to the route's success or error page, with
``?status=<code>&request_id=<id>`` added. If the route has no page for that outcome,
or for ``not_found``, the response is a minimal unbranded page.

JSON responses look like this::

    {"status": "ok", "request_id": "…"}
    {"status": "error", "error": "<code>", "message": "…", "request_id": "…", …}

Every response has an ``X-Request-Id`` header. The same ID is stored on the
submission and appears in Basket's logs. Show it to visitors so support can find
their submission.

A success means the submission was **accepted**. Delivery happens afterwards, and
delivery failures are never reported to the visitor.

Error codes
-----------

These codes are a stable contract. Sites can map them to their own wording and
translations.

.. list-table::
   :header-rows: 1
   :widths: 25 8 67

   * - Code
     - Status
     - Meaning and extra JSON keys
   * - ``not_found``
     - 404
     - The form isn't available: unknown, inactive or not public, or the page's origin isn't allowed for it. No detail is given.
   * - ``method_not_allowed``
     - 405
     - Only ``POST`` (and ``OPTIONS`` for CORS) are accepted.
   * - ``invalid_fields``
     - 400
     - ``fields``: a list of ``{"field", "code"}``. Field codes are ``required``, ``invalid_email``, ``invalid_url``, ``too_long``, ``invalid_choice`` and ``unknown_field`` (with ``field: null``, since unknown names aren't echoed back).
   * - ``payload_too_large``
     - 413
     - ``limit`` in bytes, when known.
   * - ``file_too_large``
     - 413
     - ``attachment`` (1-based position) and ``limit`` in bytes.
   * - ``too_many_files``
     - 413
     - ``limit``.
   * - ``file_type_not_allowed``
     - 415
     - ``attachment`` (1-based position). The type is checked by content, not by the filename.
   * - ``unsupported_media_type``
     - 415
     - The body isn't ``multipart/form-data`` or ``application/x-www-form-urlencoded``.
   * - ``rate_limited``
     - 429
     - A ``Retry-After`` header, in seconds.
   * - ``temporarily_unavailable``
     - 503
     - Try again later.

Nothing from the request (field values, filenames, origins or form IDs) is echoed back.

Abuse controls
==============

Origin
    The request's ``Origin`` must be one of the route's ``allowed_origins``. It is
    checked before the body is read. The page's origin is the protection here, not
    CORS, because multipart posts are sent without a preflight. CORS headers are
    sent only to allowed origins.

Honeypot
    If the route's ``honeypot_field`` is filled in, the response looks like a success
    and nothing is stored.

Per-IP rate limit
    Set by the route's ``rate_limit`` (e.g. ``5/h``), or ``INTAKE_PUBLIC_RATE_LIMIT``
    when blank. Only accepted and honeypot submissions count, so a visitor fixing a
    validation error isn't locked out. The client IP comes from ``REMOTE_ADDR``, or
    from ``X-Forwarded-For`` read from the right when ``TRUSTED_PROXY_COUNT`` is set
    (see Settings below).

Daily cap
    Accepted submissions per route per UTC day: ``daily_cap``, or
    ``INTAKE_PUBLIC_DAILY_CAP`` when blank.

Size limits
    ``INTAKE_PUBLIC_MAX_BODY_BYTES`` for the form fields. Multipart bodies on routes
    with attachments also get the route's attachment total. Uploads are stopped as soon
    as a file or count limit is crossed.

Route configuration
===================

In the admin, under **Form routes**:

``public``
    Accept posts on the public endpoint.
``allowed_origins``
    Exact origins, e.g. ``["https://www.mozilla.org"]``: ``https`` only, no path,
    lower case.
``dev_origins``
    Extra origins for local development (``http`` allowed). These are only honoured
    when ``INTAKE_ALLOW_DEV_ORIGINS`` is on, so keep that off in production.
``fields``
    The field schema. Each field has a ``name`` and a ``type``: ``text``, ``email``,
    ``url``, ``choice`` or ``multichoice``. Fields can also set ``required``,
    ``max_length``, and ``choices`` (for the two choice types). Fields not in the
    schema are rejected. Control characters are stripped, and only ``text`` keeps
    line breaks.
``honeypot_field``
    The name of a hidden field that people leave empty.
``redirect_success``, ``redirect_error``
    Pages for plain form posts. They must be on an allowed origin.
``rate_limit``, ``daily_cap``
    See Abuse controls above.
``attachments``
    ``{}`` for no uploads. Otherwise ``enabled``, ``field`` (default ``attachment``),
    ``required``, ``max_files``, ``max_file_bytes``, ``max_total_bytes`` and
    ``allowed_types`` (from ``png``, ``jpeg``, ``gif``, ``webp`` and ``pdf``).
``retention_days``
    How long stored submissions are kept (see Retention below). This applies to
    signed routes too.

Example: the trademark misuse report::

    form_id:          trademark-misuse-report
    public:           true
    allowed_origins:  ["https://www.mozilla.org"]
    honeypot_field:   office_fax
    redirect_success: https://www.mozilla.org/en-US/about/legal/defend-mozilla-trademarks/thanks/
    redirect_error:   https://www.mozilla.org/en-US/about/legal/defend-mozilla-trademarks/error/
    rate_limit:       5/h
    daily_cap:        200
    fields:
      [{"name": "url", "type": "url", "required": true, "max_length": 2000},
       {"name": "category", "type": "multichoice", "required": true,
        "choices": ["charging", "personal-info", "domain", "logo", "modified-firefox"]},
       {"name": "product", "type": "choice", "required": true,
        "choices": ["firefox", "seamonkey", "thunderbird", "other"]},
       {"name": "product_other", "type": "text", "max_length": 200},
       {"name": "details", "type": "text", "max_length": 5000},
       {"name": "attachment_description", "type": "text", "max_length": 500},
       {"name": "email", "type": "email", "max_length": 255}]
    attachments:
      {"enabled": true, "max_files": 1, "max_file_bytes": 5242880,
       "allowed_types": ["png", "jpeg", "gif", "webp"]}
    retention_days:   90

Email destination
-----------------

Add a destination of type ``email`` to the route:

``config``
    ``{"to": ["trademarks@mozilla.com"], "subject": "Trademark misuse report",
    "reply_to_field": "email", "attachments": "attach"}``.

    * Recipients must be in ``INTAKE_EMAIL_ALLOWED_RECIPIENT_DOMAINS``, and only ever
      come from this config.
    * ``reply_to_field`` (optional) must be an ``email`` field in the schema.
    * ``attachments`` is ``attach`` (the default), ``link`` (a staff-only admin
      download link) or ``omit`` (a note that files are in the admin).
``field_map``
    Submission field to the label shown in the email, in order, e.g.
    ``{"url": "Website URL", "details": "Details"}``. ``{}`` lists every submitted field
    under its own name.

Messages are plain text, sent through Django's email backend (the SES SMTP endpoint in
production) from ``INTAKE_EMAIL_FROM``. The subject ends with the first 8 characters of
the request ID. Use the **Send a test submission** admin action to check a route; it
sends a real email.

Attachments
===========

* Files are checked by content and stored in the private ``INTAKE_ATTACHMENTS_BUCKET``
  as ``clean/<form_id>/<request_id>/<uuid>``. The visitor's filename is never stored.
* Staff can download files from the submission's admin page. Downloads are always
  served as file downloads, never shown inline.
* Files are not virus scanned yet (``scan_status: not_scanned``). Optional ClamAV
  scanning is tracked in WT-2070.
* Google Sheets and Salesforce destinations don't receive files.

Retention
=========

``./manage.py purge_intake_submissions`` deletes stored submissions older than their
route's ``retention_days``, once every delivery has finished. A delivery has finished
when it was delivered, or when it failed and RQ's whole retry window (about 7 days by
default) has passed since its last status change. It also deletes their attachments,
after the rows. A file that fails to delete is left for the bucket's lifecycle rule. Submissions past retention that still have queued
deliveries are kept and reported to Sentry. ``--dry-run`` shows what would be deleted.
Run it daily.

Destinations keep their own copies: sheets, Salesforce and mailboxes have their own
retention.

Settings
========

.. list-table::
   :header-rows: 1
   :widths: 40 15 45

   * - Setting
     - Default
     - Purpose
   * - ``TRUSTED_PROXY_COUNT``
     - ``0``
     - ``X-Forwarded-For`` entries our own infrastructure appends after the client IP (``1`` behind the Google load balancer). ``0`` uses ``REMOTE_ADDR``. This applies to all per-IP limits.
   * - ``INTAKE_MAX_RETENTION_DAYS``
     - ``365``
     - Ceiling for ``retention_days``.
   * - ``INTAKE_PUBLIC_RATE_LIMIT``
     - ``10/h``
     - Default per-IP limit.
   * - ``INTAKE_PUBLIC_MAX_RATE_LIMIT``
     - ``60/h``
     - Ceiling for a route's ``rate_limit``.
   * - ``INTAKE_PUBLIC_DAILY_CAP``
     - ``500``
     - Default daily cap.
   * - ``INTAKE_PUBLIC_MAX_DAILY_CAP``
     - ``10000``
     - Ceiling for a route's ``daily_cap``.
   * - ``INTAKE_PUBLIC_MAX_BODY_BYTES``
     - ``65536``
     - Body limit, not counting attachments.
   * - ``INTAKE_PUBLIC_MAX_FIELD_LENGTH``
     - ``10000``
     - Default and ceiling for a field's ``max_length``.
   * - ``INTAKE_ALLOW_DEV_ORIGINS``
     - ``false``
     - Honour ``dev_origins``.
   * - ``INTAKE_EMAIL_FROM``
     - (none)
     - Sender for email destinations; verified in SES.
   * - ``INTAKE_EMAIL_ALLOWED_RECIPIENT_DOMAINS``
     - ``mozilla.com``
     - Comma-separated recipient domains.
   * - ``INTAKE_ATTACHMENTS_BUCKET``
     - (none)
     - GCS bucket for attachments.
   * - ``INTAKE_ATTACHMENT_MAX_FILES``
     - ``4``
     - Ceiling for ``max_files``.
   * - ``INTAKE_ATTACHMENT_MAX_FILE_BYTES``
     - ``5242880``
     - Ceiling for ``max_file_bytes``.
   * - ``INTAKE_ATTACHMENT_MAX_TOTAL_BYTES``
     - ``10485760``
     - Ceiling for ``max_total_bytes``.
   * - ``INTAKE_ADMIN_BASE_URL``
     - ``SITE_URL``
     - Base for admin links in emails.

The existing ``EMAIL_*`` settings configure the SMTP connection.

Deployment prerequisites
------------------------

These are tracked in WT-2069:

* A private GCS bucket per environment, with lifecycle deletion after the longest
  retention plus a buffer. Basket's service account needs object read, write and
  delete on it only. Set ``INTAKE_ATTACHMENTS_BUCKET``.
* A daily CronJob running ``purge_intake_submissions``.
* ``INTAKE_EMAIL_FROM``, a sender verified in SES.
* An ingress request body limit above the largest route's attachments plus 64 KB.
* ``TRUSTED_PROXY_COUNT``, set once the ``X-Forwarded-For`` layout in front of Basket
  is confirmed.
