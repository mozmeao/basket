import hashlib
import hmac
import time

from django.core.cache import cache

import pytest


@pytest.fixture(autouse=True)
def clear_ratelimit_cache():
    # django-ratelimit counters live in the (redis) default cache and outlive the
    # test run, so a stale count from a previous test leaks into the next one.
    cache.clear()
    yield


def sign_intake_body(user, body, timestamp=None):
    """Sign `body` the way IntakeAuth expects: t=<timestamp>,v1=<hmac-sha256 hex>."""
    ts = timestamp if timestamp is not None else int(time.time())
    sig = hmac.new(user.hmac_secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return ts, sig


@pytest.fixture
def fake_gcs(mocker, settings):
    """In-memory stand-in for the attachments bucket: {object name: (bytes, content type)}."""
    from google.api_core.exceptions import NotFound

    settings.INTAKE_ATTACHMENTS_BUCKET = "test-intake-attachments"
    store = {}

    def upload(name, data, content_type):
        assert name not in store, "objects are never overwritten"
        store[name] = (data, content_type)

    def download(name):
        if name not in store:
            raise NotFound(name)
        return store[name][0]

    mocker.patch("basket.contact.attachments.upload", side_effect=upload)
    mocker.patch("basket.contact.attachments.download", side_effect=download)
    mocker.patch("basket.contact.attachments.delete", side_effect=lambda name: store.pop(name, None))
    return store
