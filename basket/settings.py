import logging
import os
import platform
import re
import socket
import struct
import sys
from pathlib import Path
from urllib.parse import urlparse

import dj_database_url
import django_cache_url
import markus
import sentry_sdk
from corsheaders.defaults import default_headers
from everett.manager import ChoiceOf, ConfigManager, ConfigurationMissingError, ListOf
from sentry_processor import DesensitizationProcessor
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.logging import LoggingIntegration, ignore_logger_for_events
from sentry_sdk.integrations.redis import RedisIntegration
from sentry_sdk.integrations.rq import RqIntegration

# The `basic_config` manager searches in this order:
#   1. environment variables
#   2. .env file
#   3. `default` keyword argument
config = ConfigManager.basic_config()

# Application version.
VERSION = (0, 1)

# ROOT path of the project. A pathlib.Path object.
ROOT_PATH = Path(__file__).resolve().parents[1]
ROOT = str(ROOT_PATH)


def path(*args):
    return str(ROOT_PATH.joinpath(*args))


LOCAL_DEV = config("LOCAL_DEV", parser=bool, default="false")
DEBUG = config("DEBUG", parser=bool, default="false")
UNITTEST = config("UNITTEST", parser=bool, default="false")

# If we forget to set a `UNITTEST` env var by are running `pytest`, set it.
if sys.argv[0].endswith(("py.test", "pytest")):
    UNITTEST = True

ADMINS = (
    # ('Your Name', 'your_email@domain.com'),
)

MANAGERS = ADMINS
# avoids a warning from django
TEST_RUNNER = "django.test.runner.DiscoverRunner"

# Production uses MySQL, but Sqlite should be sufficient for local development.
# Our CI server tests against MySQL.
db_default_url = config("DATABASE_URL", default="sqlite:///basket.db")
DATABASES = {
    "default": dj_database_url.parse(db_default_url),
}
if DATABASES["default"]["ENGINE"] == "django.db.backends.mysql":
    DATABASES["default"]["OPTIONS"] = {
        "init_command": "SET sql_mode='STRICT_TRANS_TABLES'",
    }
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

# CACHE_URL and RQ_URL are derived from REDIS_URL.
REDIS_URL = config("REDIS_URL", default="")
if REDIS_URL:
    REDIS_URL = REDIS_URL.rstrip("/0")
    # Use Redis for cache and rq.
    # Note: We save the URL in the environment so `config` can pull from it below.
    os.environ["CACHE_URL"] = f"{REDIS_URL}/{config('REDIS_CACHE_DB', default='1')}"
    RQ_URL = f"{REDIS_URL}/{config('REDIS_RQ_DB', default='2')}"

CACHES = {
    "default": config("CACHE_URL", parser=django_cache_url.parse, default="locmem://"),
    "bad_message_ids": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "TIMEOUT": 12 * 60 * 60,  # 12 hours
    },
    "email_block_list": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "TIMEOUT": 60 * 60,  # 1 hour
    },
    "product_details": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
}

default_email_backend = "django.core.mail.backends.console.EmailBackend" if DEBUG else "django.core.mail.backends.smtp.EmailBackend"
EMAIL_BACKEND = config("EMAIL_BACKEND", default=default_email_backend)
EMAIL_HOST = config("EMAIL_HOST", default="localhost")
EMAIL_PORT = config("EMAIL_PORT", parser=int, default="25")
EMAIL_USE_TLS = config("EMAIL_USE_TLS", parser=bool, default="false")
EMAIL_SUBJECT_PREFIX = config("EMAIL_SUBJECT_PREFIX", default="[basket] ")
EMAIL_HOST_USER = config("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = config("EMAIL_HOST_PASSWORD", default="")

ALLOWED_HOSTS = config(
    "ALLOWED_HOSTS",
    parser=ListOf(str, allow_empty=False),
    default="basket-dev.allizom.org,basket.allizom.org,basket.mozilla.org",
)
ALLOWED_CIDR_NETS = config(
    "ALLOWED_CIDR_NETS",
    parser=ListOf(str, allow_empty=False),
    default="",
)
USE_X_FORWARDED_HOST = True

SESSION_COOKIE_SECURE = config("SESSION_COOKIE_SECURE", parser=bool, default=str(not DEBUG))
SESSION_ENGINE = config("SESSION_ENGINE", default="django.contrib.sessions.backends.cache")
CSRF_COOKIE_SECURE = config("CSRF_COOKIE_SECURE", parser=bool, default=str(not DEBUG))

TIME_ZONE = "UTC"
USE_TZ = True
SITE_ID = 1
USE_I18N = False

SITE_URL = config("SITE_URL", default="https://basket.mozilla.org")

STATIC_ROOT = path("static")
STATIC_URL = "/static/"
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        if (DEBUG or UNITTEST)
        else "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

try:
    # Make this unique, and don't share it with anybody.
    SECRET_KEY = config("SECRET_KEY")
except ConfigurationMissingError as exc:
    raise ValueError(
        "The SECRET_KEY environment variable is required. Move env-dist to .env if you want the defaults.",
    ) from exc

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": ["templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.contrib.auth.context_processors.auth",
                "django.template.context_processors.request",
                "django.contrib.messages.context_processors.messages",
                "basket.news.context_processors.settings",
            ],
        },
    },
]

MIDDLEWARE = (
    "allow_cidr.middleware.AllowCIDRMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "basket.base.middleware.HostnameMiddleware",
    "django.middleware.common.CommonMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "basket.base.middleware.MetricsViewTimingMiddleware",
    "django_ratelimit.middleware.RatelimitMiddleware",
)

ROOT_URLCONF = "basket.urls"

INSTALLED_APPS = (
    "basket.base",
    "basket.news",
    "basket.contact",
    "corsheaders",
    "product_details",
    "mozilla_django_oidc",
    "watchman",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.sites",
    "django.contrib.messages",
    "basket.apps.BasketAdminConfig",
    "django.contrib.staticfiles",
)

# SecurityMiddleware settings
SECURE_HSTS_SECONDS = config("SECURE_HSTS_SECONDS", parser=int, default="0")
SECURE_HSTS_INCLUDE_SUBDOMAINS = False
SECURE_BROWSER_XSS_FILTER = config("SECURE_BROWSER_XSS_FILTER", parser=bool, default="true")
SECURE_CONTENT_TYPE_NOSNIFF = config("SECURE_CONTENT_TYPE_NOSNIFF", parser=bool, default="true")
SECURE_SSL_REDIRECT = config("SECURE_SSL_REDIRECT", parser=bool, default="false")
SECURE_REDIRECT_EXEMPT = [
    r"^healthz/$",
    r"^readiness/$",
]
if config("USE_SECURE_PROXY_HEADER", parser=bool, default=str(SECURE_SSL_REDIRECT)):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# watchman
WATCHMAN_DISABLE_APM = True
WATCHMAN_CHECKS = (
    "watchman.checks.caches",
    "watchman.checks.databases",
)

# Send confirmation messages
SEND_CONFIRM_MESSAGES = config("SEND_CONFIRM_MESSAGES", parser=bool, default="false")

# Used for transactional emails
BRAZE_API_KEY = config("BRAZE_API_KEY", default="")
# Used for everything else
BRAZE_NEWSLETTER_API_KEY = config("BRAZE_NEWSLETTER_API_KEY", default="")

BRAZE_BASE_API_URL = config("BRAZE_BASE_API_URL", default="https://rest.iad-05.braze.com")
# Map of Braze message IDs to the actual message IDs.
# This is intended for older messages that are hard to change.
BRAZE_MESSAGE_ID_MAP = {
    "download-firefox-mobile-whatsnew": "download-firefox-mobile",
    "firefox-mobile-welcome": "download-firefox-mobile",
}

CORS_ALLOW_ALL_ORIGINS = True
CORS_ALLOW_HEADERS = (*default_headers, "x-api-key")
# The public intake endpoint sets its own CORS headers, for each route's allowed origins only.
CORS_URLS_REGEX = r"^/(api/(?!v1/intake/public/)|news/|subscribe)"

# view rate limiting
RATELIMIT_VIEW = "basket.news.views.ratelimited"
# How many X-Forwarded-For entries, counted from the right, our own infrastructure appends after the
# client IP (1 behind the Google load balancer). 0 means use REMOTE_ADDR. See basket.base.utils.get_client_ip.
TRUSTED_PROXY_COUNT = config("TRUSTED_PROXY_COUNT", parser=int, default="0")
RATELIMIT_IP_META_KEY = "basket.base.utils.get_client_ip"
EMAIL_SUBSCRIBE_RATE_LIMIT = config("EMAIL_SUBSCRIBE_RATE_LIMIT", default="4/5m")
# Inbound `/users/assign/` webhook: per-identifier rate limit.
ASSIGN_RATE_LIMIT = config("ASSIGN_RATE_LIMIT", default="4/5m")
# Endpoint-wide backstop; size to total expected Braze volume. Tune via env.
ASSIGN_GLOBAL_RATE_LIMIT = config("ASSIGN_GLOBAL_RATE_LIMIT", default="1000/m")
CONTACT_ENTERPRISE_RATE_LIMIT = config("CONTACT_ENTERPRISE_RATE_LIMIT", default="5/h")
INTAKE_SIGNATURE_TOLERANCE_SECONDS = config("INTAKE_SIGNATURE_TOLERANCE_SECONDS", parser=int, default="300")
# Per-partner (X-Api-Key), not per-IP -- this is authenticated server-to-server traffic.
INTAKE_RATE_LIMIT = config("INTAKE_RATE_LIMIT", default="60/m")
# Upper bound for FormRoute.retention_days; purge_intake_submissions deletes stored submissions after that.
INTAKE_MAX_RETENTION_DAYS = config("INTAKE_MAX_RETENTION_DAYS", parser=int, default="365")
# Public (browser) intake: per-route settings fall back to these defaults and are capped by the maximums.
INTAKE_PUBLIC_RATE_LIMIT = config("INTAKE_PUBLIC_RATE_LIMIT", default="10/h")
INTAKE_PUBLIC_MAX_RATE_LIMIT = config("INTAKE_PUBLIC_MAX_RATE_LIMIT", default="60/h")
INTAKE_PUBLIC_DAILY_CAP = config("INTAKE_PUBLIC_DAILY_CAP", parser=int, default="500")
INTAKE_PUBLIC_MAX_DAILY_CAP = config("INTAKE_PUBLIC_MAX_DAILY_CAP", parser=int, default="10000")
# Request body limit for routes without attachments.
INTAKE_PUBLIC_MAX_BODY_BYTES = config("INTAKE_PUBLIC_MAX_BODY_BYTES", parser=int, default=str(64 * 1024))
# Default and ceiling for a field's max_length in a route's schema.
INTAKE_PUBLIC_MAX_FIELD_LENGTH = config("INTAKE_PUBLIC_MAX_FIELD_LENGTH", parser=int, default="10000")
# Email destination: sent through the default email backend (EMAIL_HOST etc., the SES SMTP endpoint in production).
# The sender must be verified in SES. Recipients are limited to these domains, matching the SES IAM policy.
INTAKE_EMAIL_FROM = config("INTAKE_EMAIL_FROM", default="")
INTAKE_EMAIL_ALLOWED_RECIPIENT_DOMAINS = config("INTAKE_EMAIL_ALLOWED_RECIPIENT_DOMAINS", parser=ListOf(str), default="mozilla.com")
# Attachments on public intake: a private GCS bucket, and ceilings for each route's own limits.
INTAKE_ATTACHMENTS_BUCKET = config("INTAKE_ATTACHMENTS_BUCKET", default="")
INTAKE_ATTACHMENT_MAX_FILES = config("INTAKE_ATTACHMENT_MAX_FILES", parser=int, default="4")
INTAKE_ATTACHMENT_MAX_FILE_BYTES = config("INTAKE_ATTACHMENT_MAX_FILE_BYTES", parser=int, default=str(5 * 1024 * 1024))
INTAKE_ATTACHMENT_MAX_TOTAL_BYTES = config("INTAKE_ATTACHMENT_MAX_TOTAL_BYTES", parser=int, default=str(10 * 1024 * 1024))
# Base URL for admin links in intake emails (the admin may be served from a different host than the API).
INTAKE_ADMIN_BASE_URL = config("INTAKE_ADMIN_BASE_URL", default=SITE_URL)
# Honour each route's dev_origins (e.g. http://localhost:8000). Keep off in production.
INTAKE_ALLOW_DEV_ORIGINS = config("INTAKE_ALLOW_DEV_ORIGINS", parser=bool, default="false")
ENTERPRISE_CONTACT_SINK = config("ENTERPRISE_CONTACT_SINK", default="google_sheets")
GOOGLE_SHEETS_CONTACT_SPREADSHEET_ID = config("GOOGLE_SHEETS_CONTACT_SPREADSHEET_ID", default="")
GOOGLE_SHEETS_CONTACT_CREDENTIALS_JSON = config("GOOGLE_SHEETS_CONTACT_CREDENTIALS_JSON", default="")
# Salesforce My Domain URL ending in .my.salesforce.com (not -setup or lightning hosts).
SALESFORCE_DOMAIN_URL = config("SALESFORCE_DOMAIN_URL", default="")
SALESFORCE_CLIENT_ID = config("SALESFORCE_CLIENT_ID", default="")
SALESFORCE_CLIENT_SECRET = config("SALESFORCE_CLIENT_SECRET", default="")
SALESFORCE_API_VERSION = config("SALESFORCE_API_VERSION", default="68.0")
SALESFORCE_TOKEN_CACHE_SECONDS = config("SALESFORCE_TOKEN_CACHE_SECONDS", parser=int, default="1800")

# RQ configuration.
RQ_RESULT_TTL = config("RQ_RESULT_TTL", parser=int, default="0")  # Ignore results.
RQ_MAX_RETRY_DELAY = config("RQ_MAX_RETRY_DELAY", parser=int, default=str(34 * 60 * 60))  # 34 hours in seconds.
RQ_MAX_RETRIES = 0 if UNITTEST else config("RQ_MAX_RETRIES", parser=int, default="12")
RQ_EXCEPTION_HANDLERS = ["basket.base.rq.store_task_exception_handler"]
RQ_IS_ASYNC = False if UNITTEST else config("RQ_IS_ASYNC", parser=bool, default="true")
RQ_DEFAULT_QUEUE = "testqueue" if UNITTEST else config("RQ_DEFAULT_QUEUE", default="") or None

SNITCH_ID = config("SNITCH_ID", default="")


# via http://stackoverflow.com/a/6556951/107114
def get_default_gateway_linux():
    """Read the default gateway directly from /proc."""
    try:
        with open("/proc/net/route") as fh:
            for line in fh:
                fields = line.strip().split()
                if fields[1] != "00000000" or not int(fields[3], 16) & 2:
                    continue

                return socket.inet_ntoa(struct.pack("<L", int(fields[2], 16)))
    except OSError:
        return "localhost"


HOSTNAME = platform.node()
CLUSTER_NAME = config("CLUSTER_NAME", default="")
K8S_NAMESPACE = config("K8S_NAMESPACE", default="")
K8S_POD_NAME = config("K8S_POD_NAME", default="")

# Data scrubbing before Sentry
# https://github.com/laiyongtao/sentry-processor
# Keep these lowercase: sentry_processor lowercases the field name but not these terms.
SENSITIVE_FIELDS_TO_MASK_ENTIRELY = [
    "amo_id",
    "api-key",
    "company",
    "country",
    "countrycode",
    "custom_id",
    "email",
    "first_name",
    "firstname",
    "fxa_id",
    "ip_address",
    "job_title",
    "last_name",
    "lastname",
    "lead_fields",
    "mobile_number",
    "payee_id",
    "payload",
    "phone",
    "primary_email",
    "remote_addr",
    "remoteaddresschain",
    "task_fields",
    "token",
    "uid",
    "user",
    "x-forwarded-for",
    "x-real-ip",
]

SENSITIVE_FIELDS_TO_MASK_PARTIALLY = []

# Masked by exact key in request bodies only: the list above matches substrings, which would also hide message_id.
SENSITIVE_REQUEST_FIELDS = {"description", "message"}

# Request bodies on these paths are masked whole, apart from form_id.
SENTRY_BODY_MASKED_FOR = ("/api/v1/intake/",)
# Public intake takes the form ID from the URL, so a form_id in the body is just visitor data: mask all of it.
SENTRY_BODY_MASKED_WHOLLY_FOR = ("/api/v1/intake/public/",)

# Locals here hold submitted form data and Salesforce credentials, which key-based masking can't catch.
SENTRY_FRAME_VARS_DROPPED_FOR = ("basket.contact.",)


_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def _mask_emails(value, mask):
    # By value, for text that key-based masking can't see: exception messages, renamed locals, breadcrumbs.
    if isinstance(value, str):
        return _EMAIL_RE.sub(mask, value)
    if isinstance(value, dict):
        return {key: _mask_emails(item, mask) for key, item in value.items()}
    if isinstance(value, list):
        return [_mask_emails(item, mask) for item in value]
    return value


def _mask_request_fields(value, mask):
    # Recursive, since intake requests nest the form fields under "data".
    if isinstance(value, dict):
        return {key: mask if str(key).lower() in SENSITIVE_REQUEST_FIELDS else _mask_request_fields(item, mask) for key, item in value.items()}
    if isinstance(value, list):
        return [_mask_request_fields(item, mask) for item in value]
    return value


def _scrub_event(event, mask):
    if event is None:
        return None
    request = event.get("request")
    if isinstance(request, dict) and "data" in request:
        path = urlparse(request.get("url") or "").path
        if path.startswith(SENTRY_BODY_MASKED_WHOLLY_FOR):
            request["data"] = mask
        elif path.startswith(SENTRY_BODY_MASKED_FOR):
            # Intake data takes any key a CMS form sends, so no field list can cover it; keep only form_id.
            body = request["data"]
            request["data"] = {"form_id": body.get("form_id"), "data": mask} if isinstance(body, dict) else mask
        else:
            request["data"] = _mask_request_fields(request["data"], mask)

    rq_job = (event.get("extra") or {}).get("rq-job")
    if isinstance(rq_job, dict):
        rq_job.pop("description", None)

    values = (event.get("exception") or {}).get("values") or []
    frames = [frame for value in values for frame in (value.get("stacktrace") or {}).get("frames") or []]
    if any((frame.get("module") or "").startswith(SENTRY_FRAME_VARS_DROPPED_FOR) for frame in frames):
        for frame in frames:
            frame.pop("vars", None)
    for frame in frames:
        if (frame.get("module") or "").startswith("rq."):
            frame.pop("vars", None)
        elif "vars" in frame:
            frame["vars"] = _mask_emails(frame["vars"], mask)
    for value in values:
        if "value" in value:
            value["value"] = _mask_emails(value["value"], mask)

    breadcrumbs = event.get("breadcrumbs")
    if isinstance(breadcrumbs, dict) and "values" in breadcrumbs:
        breadcrumbs["values"] = _mask_emails(breadcrumbs["values"], mask)
    return event


SENTRY_IGNORE_ERRORS = (
    BrokenPipeError,
    ConnectionResetError,
)


def before_send(event, hint):
    if hint and "exc_info" in hint:
        exc_type, exc_value, tb = hint["exc_info"]
        if isinstance(exc_value, SENTRY_IGNORE_ERRORS):
            return None

    processor = DesensitizationProcessor(
        with_default_keys=True,
        sensitive_keys=SENSITIVE_FIELDS_TO_MASK_ENTIRELY,
        # partial_keys=SENSITIVE_FIELDS_TO_MASK_PARTIALLY,
        # mask_position=POSITION.LEFT,  # import from sentry_processor if you need it
        # off_set=3,
    )
    event = processor.process(event, hint)
    return _scrub_event(event, processor.MASK)


_SENTRY_DENYLIST = {"mode": "denylist", "terms": SENSITIVE_FIELDS_TO_MASK_ENTIRELY}

SENTRY_INIT_OPTIONS = {
    "release": config("GIT_SHA", default=""),
    "server_name": ".".join(x for x in [K8S_NAMESPACE, CLUSTER_NAME, HOSTNAME] if x),
    "integrations": [
        DjangoIntegration(signals_spans=False),
        RedisIntegration(),
        RqIntegration(),
        LoggingIntegration(level=None, event_level=logging.ERROR),
    ],
    "data_collection": {
        "user_info": False,
        "cookies": {"mode": "off"},
        "http_headers": {"request": _SENTRY_DENYLIST},
        "http_bodies": ["incoming_request"],
        "url_query_params": _SENTRY_DENYLIST,
        "database_query_data": False,
        "queues": False,
        "stack_frame_variables": {"mode": "denylist", "terms": [*SENSITIVE_FIELDS_TO_MASK_ENTIRELY, "request"]},
    },
    "attach_stacktrace": False,
    "before_send": before_send,
}

if not UNITTEST:
    sentry_sdk.init(dsn=config("SENTRY_DSN", default=""), **SENTRY_INIT_OPTIONS)

_processor = DesensitizationProcessor(
    with_default_keys=True,
    sensitive_keys=SENSITIVE_FIELDS_TO_MASK_ENTIRELY,
)

_keys = "|".join(re.escape(k) for k in SENSITIVE_FIELDS_TO_MASK_ENTIRELY)
_kv = re.compile(
    rf"""(['"](?:{_keys})['"]\s*:\s*)(?:'[^']*'|"[^"]*"|[^,}}\]]+)""",
    re.IGNORECASE,
)


def scrub_function(record):
    if record.args:
        if isinstance(record.args, dict):
            record.args = _processor.filter_extra(record.args)
        else:
            record.args = tuple(_processor.filter_extra(a) for a in record.args)
    message = _kv.sub(lambda m: m.group(1) + f"'{_processor.MASK}'", record.getMessage())
    record.msg = _EMAIL_RE.sub(_processor.MASK, message)
    record.args = None
    return True


STATSD_HOST = config("STATSD_HOST", default=get_default_gateway_linux())
STATSD_PORT = config("STATSD_PORT", parser=int, default="8125")
STATSD_PREFIX = config("STATSD_PREFIX", default=K8S_NAMESPACE)

if LOCAL_DEV:
    MARKUS_BACKENDS = [
        {"class": "markus.backends.logging.LoggingMetrics", "options": {"logger_name": "metrics"}},
    ]
else:
    MARKUS_BACKENDS = [
        {
            "class": "markus.backends.datadog.DatadogMetrics",
            "options": {
                "statsd_host": STATSD_HOST,
                "statsd_port": STATSD_PORT,
                "statsd_namespace": STATSD_PREFIX,
            },
        },
    ]

markus.configure(backends=MARKUS_BACKENDS)

LOG_LEVEL = config(
    "DJANGO_LOG_LEVEL",
    parser=ChoiceOf(
        str,
        ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    ),
    default="WARNING",
)
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "root": {
        "level": LOG_LEVEL,
        "handlers": ["console"],
    },
    "formatters": {
        "verbose": {"format": "%(levelname)s %(asctime)s %(module)s %(message)s"},
    },
    "filters": {
        "std_scrub": {"()": lambda: scrub_function},
    },
    "handlers": {
        "console": {
            "level": "DEBUG",
            "class": "logging.StreamHandler",
            "formatter": "verbose",
            "filters": ["std_scrub"],
        },
        "null": {"class": "logging.NullHandler"},
    },
    "loggers": {
        "django.db.backends": {
            "level": "ERROR",
            "handlers": ["console"],
            "propagate": False,
        },
        "suds.client": {"level": "ERROR", "handlers": ["console"], "propagate": False},
    },
}

# DisallowedHost gets a lot of action thanks to scans/bots/scripts,
# but we need not take any action because it's already HTTP 400-ed.
# Note that we ignore at the Sentry client level

ignore_logger_for_events("django.security.DisallowedHost")

PROD_DETAILS_CACHE_NAME = "product_details"
PROD_DETAILS_CACHE_TIMEOUT = None

# language codes that we support and send through to backend
# regardless of their existence in the DB
EXTRA_SUPPORTED_LANGS = config(
    "EXTRA_SUPPORTED_LANGS",
    parser=ListOf(str, allow_empty=False),
    default="",
)

if UNITTEST:
    TESTING_EMAIL_DOMAINS = []
else:
    TESTING_EMAIL_DOMAINS = config(
        "TESTING_EMAIL_DOMAINS",
        parser=ListOf(str, allow_empty=False),
        default="restmail.net,example.com",
    )

# FIXME: MAINTENANCE_MODE is considered broken and needs to be fixed before use.
MAINTENANCE_MODE = config("MAINTENANCE_MODE", parser=bool, default="false")
QUEUE_BATCH_SIZE = config("QUEUE_BATCH_SIZE", parser=int, default="500")
# can we read user data in maintenance mode
MAINTENANCE_READ_ONLY = config("MAINTENANCE_READ_ONLY", parser=bool, default="false")

USE_SANDBOX_BACKEND = config("USE_SANDBOX_BACKEND", parser=bool, default="false")

FXA_EVENTS_QUEUE_ENABLE = config("FXA_EVENTS_QUEUE_ENABLE", parser=bool, default="false")
FXA_EVENTS_QUEUE_IGNORE_MODE = config("FXA_EVENTS_QUEUE_IGNORE_MODE", parser=bool, default="false")
FXA_EVENTS_ACCESS_KEY_ID = config("FXA_EVENTS_ACCESS_KEY_ID", default="")
FXA_EVENTS_SECRET_ACCESS_KEY = config("FXA_EVENTS_SECRET_ACCESS_KEY", default="")
FXA_EVENTS_QUEUE_REGION = config("FXA_EVENTS_QUEUE_REGION", default="")
FXA_EVENTS_QUEUE_URL = config("FXA_EVENTS_QUEUE_URL", default="")
FXA_EVENTS_QUEUE_WAIT_TIME = config("FXA_EVENTS_QUEUE_WAIT_TIME", parser=int, default="10")
FXA_EVENTS_SNITCH_ID = config("FXA_EVENTS_SNITCH_ID", default="")
FXA_EVENTS_ENDPOINT_URL = config("FXA_EVENTS_ENDPOINT_URL", default="") or None

# stage or production
# https://github.com/mozilla/PyFxA/blob/main/fxa/constants.py
FXA_OAUTH_SERVER_ENV = config("FXA_OAUTH_SERVER_ENV", default="production")
FXA_CLIENT_ID = config("FXA_CLIENT_ID", default="")
FXA_CLIENT_SECRET = config("FXA_CLIENT_SECRET", default="")
FXA_OAUTH_TOKEN_TTL = config("FXA_OAUTH_TOKEN_TTL", parser=int, default="300")  # 5 minutes

FXA_EMAIL_PREFS_DOMAIN = config("FXA_EMAIL_PREFS_DOMAIN", default="www.mozilla.org")
FXA_REGISTER_NEWSLETTER = config("FXA_REGISTER_NEWSLETTER", default="firefox-accounts-journey")
FXA_REGISTER_SOURCE_URL = config("FXA_REGISTER_SOURCE_URL", default="https://accounts.firefox.com/")
FXA_EMAIL_PREFS_URL = f"https://{FXA_EMAIL_PREFS_DOMAIN}/newsletter/existing"
# TODO move this to the DB
FXA_LOGIN_CAMPAIGNS = {
    "fxa-embedded-form-moz": "mozilla-welcome",
    "fxa-embedded-form-fx": "firefox-welcome",
    "membership-idealo": "member-idealo",
    "membership-comm": "member-comm",
    "membership-tech": "member-tech",
    "membership-tk": "member-tk",
}

COMMON_VOICE_NEWSLETTER = config("COMMON_VOICE_NEWSLETTER", default="common-voice")

LOGIN_URL = "/admin/"
LOGIN_REDIRECT_URL = "/admin/"

OIDC_ENABLE = config("OIDC_ENABLE", parser=bool, default="false")
if OIDC_ENABLE:
    AUTHENTICATION_BACKENDS = ("basket.base.authentication.OIDCModelBackend",)
    OIDC_OP_AUTHORIZATION_ENDPOINT = config("OIDC_OP_AUTHORIZATION_ENDPOINT", default="")
    OIDC_OP_TOKEN_ENDPOINT = config("OIDC_OP_TOKEN_ENDPOINT", default="")
    OIDC_OP_USER_ENDPOINT = config("OIDC_OP_USER_ENDPOINT", default="")

    OIDC_RP_CLIENT_ID = config("OIDC_RP_CLIENT_ID", default="")
    OIDC_RP_CLIENT_SECRET = config("OIDC_RP_CLIENT_SECRET", default="")
    OIDC_CREATE_USER = config("OIDC_CREATE_USER", parser=bool, default="false")
    OIDC_EXEMPT_URLS = [
        "/",
        "/fxa/",
        "/fxa/callback/",
        re.compile(r"^/news/*"),
        "/subscribe/",
        "/subscribe.json",
        # API
        re.compile(r"^/api/*"),
        # Health checks.
        "/healthz/",
        "/readiness/",
        "/watchman/",
    ]
