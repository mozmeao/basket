from django.test import RequestFactory

import pytest

from basket.base.utils import get_client_ip


def _request(remote_addr="10.0.0.1", xff=None):
    headers = {"REMOTE_ADDR": remote_addr}
    if xff is not None:
        headers["HTTP_X_FORWARDED_FOR"] = xff
    return RequestFactory().post("/", **headers)


def test_uses_remote_addr_by_default(settings):
    settings.TRUSTED_PROXY_COUNT = 0
    assert get_client_ip(_request(xff="203.0.113.9, 10.0.0.1")) == "10.0.0.1"


@pytest.mark.parametrize(
    "xff, expected",
    [
        # Google load balancer: "<client>, <lb>"
        ("203.0.113.9, 35.191.0.1", "203.0.113.9"),
        # Entries to the left of the client are client-supplied and ignored, so a spoofed one can't win.
        ("1.2.3.4, 203.0.113.9, 35.191.0.1", "203.0.113.9"),
        (" 203.0.113.9 ,35.191.0.1 ", "203.0.113.9"),
        ("2001:db8::1, 35.191.0.1", "2001:db8::1"),
    ],
)
def test_reads_x_forwarded_for_from_the_right(settings, xff, expected):
    settings.TRUSTED_PROXY_COUNT = 1
    assert get_client_ip(_request(xff=xff)) == expected


@pytest.mark.parametrize("xff", [None, "", "35.191.0.1", "not-an-ip, 35.191.0.1", ",,"])
def test_falls_back_to_remote_addr_when_header_unusable(settings, xff):
    settings.TRUSTED_PROXY_COUNT = 1
    assert get_client_ip(_request(xff=xff)) == "10.0.0.1"


def test_two_trusted_proxies(settings):
    settings.TRUSTED_PROXY_COUNT = 2
    assert get_client_ip(_request(xff="1.2.3.4, 203.0.113.9, 151.101.1.1, 35.191.0.1")) == "203.0.113.9"
