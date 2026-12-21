"""Unit tests for _geo proxy URL parsing, TLS verify plumbing, and probe_egress."""
from __future__ import annotations

import warnings

import pytest
import requests
from urllib3.exceptions import InsecureRequestWarning

from invisible_core import _geo, _udp_exit
from invisible_core._geo import (
    GeoTimezoneError,
    _proxies_for_requests,
    discover_egress_ip,
    prepare_session_geo,
)

pytestmark = pytest.mark.unit

_REAL_HTTP_GET = _geo._http_get


class _FakeResp:
    def __init__(self, text: str = "203.0.113.7") -> None:
        self.text = text

    def raise_for_status(self) -> None:
        pass


# ──────────────────────────────────────────────────────────────────────
#  _proxies_for_requests delegated to _proxy.parse_proxy
# ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "proxy,expected",
    [
        ({"server": "http://proxy.example"}, "http://proxy.example:80"),
        ({"server": "https://proxy.example"}, "https://proxy.example:443"),
        ({"server": "socks5://proxy.example"}, "socks5h://proxy.example:1080"),
        ({"server": "socks5h://proxy.example"}, "socks5h://proxy.example:1080"),
        ({"server": "socks4://proxy.example"}, "socks4a://proxy.example:1080"),
        ({"server": "socks4a://proxy.example"}, "socks4a://proxy.example:1080"),
        ({"server": "http://u:p@proxy.example:8080"}, "http://u:p@proxy.example:8080"),
        ({"server": "http://u:p@proxy.example"}, "http://u:p@proxy.example:80"),
        (
            {"server": "socks5://a%40b:p%3Aw%2Fd@proxy.example:1080"},
            "socks5h://a%40b:p%3Aw%2Fd@proxy.example:1080",
        ),
        (
            {"server": "socks5://[2001:db8::1]:1080"},
            "socks5h://[2001:db8::1]:1080",
        ),
    ],
)
def test_proxies_for_requests_accepts_default_ports_and_embedded_credentials(proxy, expected):
    out = _proxies_for_requests(proxy)
    assert out == {"http": expected, "https": expected}


@pytest.mark.parametrize(
    "proxy",
    [
        {},
        {"server": ""},
        {"server": "direct://"},
        {"server": "ftp://proxy.example:21"},
        {"server": "http://:80"},
        {"server": "http://proxy.example:abc"},
        {"server": "http://proxy.example:0"},
        {"server": "http://proxy.example:99999"},
        {"server": "http://u:p@proxy.example:8080", "username": "other"},
        {"server": "http://u:p@proxy.example:8080", "password": "other"},
    ],
)
def test_proxies_for_requests_rejects_invalid_proxy_urls(proxy):
    with pytest.raises(ValueError):
        _proxies_for_requests(proxy)


def test_embedded_proxy_credentials_are_scrubbed_from_diagnosis(monkeypatch):
    proxy = {"server": "http://alice:s3cr%40t@proxy.example:8080"}

    def fake_get(url, proxies=None, timeout=None):
        raise requests.exceptions.SSLError(
            f"handshake failed through {proxies['https']} (raw s3cr@t)"
        )

    monkeypatch.setattr(_geo, "_http_get", fake_get)
    with pytest.raises(GeoTimezoneError) as excinfo:
        discover_egress_ip(proxy)
    text = str(excinfo.value)
    assert "s3cr@t" not in text
    assert "s3cr%40t" not in text
    assert "alice:" not in text
    assert "http://***@proxy.example:8080" in text


# ──────────────────────────────────────────────────────────────────────
#  TLS verify plumbing
# ──────────────────────────────────────────────────────────────────────


def test_verify_false_forwards_to_requests_get_and_suppresses_warning_locally(monkeypatch):
    seen = []

    def fake_requests_get(url, **kw):
        seen.append((url, kw))
        warnings.warn("unverified HTTPS request", InsecureRequestWarning)
        return _FakeResp("203.0.113.7")

    monkeypatch.setattr(_geo, "_http_get", _REAL_HTTP_GET)
    monkeypatch.setattr(_geo.requests, "get", fake_requests_get)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ip = discover_egress_ip({"server": "http://proxy.example:8080"}, verify=False)
        assert ip == "203.0.113.7"
        assert len(caught) == 0
        # Outside _http_get, InsecureRequestWarning is still recorded normally.
        warnings.warn("outside", InsecureRequestWarning)
        assert len(caught) == 1

    assert len(seen) == 1
    assert seen[0][1]["verify"] is False


def test_verify_custom_ca_path_forwards_through_prepare_session_geo(monkeypatch):
    seen = []

    def fake_requests_get(url, **kw):
        seen.append((url, kw))
        return _FakeResp("203.0.113.7")

    monkeypatch.setattr(_geo, "_http_get", _REAL_HTTP_GET)
    monkeypatch.setattr(_geo.requests, "get", fake_requests_get)
    monkeypatch.setattr(_geo, "ensure_geoip_mmdb", lambda *a, **k: "fake.mmdb")
    monkeypatch.setattr(_geo, "ip_to_timezone", lambda ip, mmdb: "Europe/Rome")
    monkeypatch.setattr(_geo, "ip_to_country", lambda ip, mmdb: "IT")

    geo = prepare_session_geo(
        "auto",
        {"server": "http://proxy.example:8080"},
        locale="it-IT",
        verify="/tmp/custom-ca.pem",
    )
    assert geo.timezone == "Europe/Rome"
    assert geo.egress_ip == "203.0.113.7"
    assert len(seen) == 1
    assert seen[0][1]["verify"] == "/tmp/custom-ca.pem"


def test_default_verify_true_stays_fail_closed_with_tls_failed(monkeypatch):
    seen = []

    def fake_requests_get(url, **kw):
        seen.append(kw.get("verify"))
        raise requests.exceptions.SSLError("certificate verify failed: self signed certificate")

    monkeypatch.setattr(_geo, "_http_get", _REAL_HTTP_GET)
    monkeypatch.setattr(_geo.requests, "get", fake_requests_get)

    with pytest.raises(GeoTimezoneError) as excinfo:
        prepare_session_geo("auto", {"server": "http://proxy.example:8080"})
    assert excinfo.value.kind == "tls_failed"
    assert seen and all(v is True for v in seen)


def test_direct_verify_forwards_to_session_get(monkeypatch):
    seen = []

    def fake_session_get(self, url, **kw):
        seen.append(kw.get("verify"))
        return _FakeResp("198.51.100.4")

    monkeypatch.setattr(_geo, "_http_get", _REAL_HTTP_GET)
    monkeypatch.setattr(requests.Session, "get", fake_session_get)

    assert discover_egress_ip(None, verify="/tmp/corp-ca.pem") == "198.51.100.4"
    assert seen == ["/tmp/corp-ca.pem"]


# ──────────────────────────────────────────────────────────────────────
#  probe_egress=False on prepare_session_geo
# ──────────────────────────────────────────────────────────────────────


def test_probe_egress_false_skips_network_when_timezone_is_explicit(monkeypatch):
    calls = {"tcp": 0, "udp": 0}

    def fail_discover(*a, **kw):
        calls["tcp"] += 1
        raise AssertionError("discover_egress_ip must not be called")

    def fail_udp(*a, **kw):
        calls["udp"] += 1
        raise AssertionError("_udp_exit.start_measurement must not be called")

    monkeypatch.setattr(_geo, "discover_egress_ip", fail_discover)
    monkeypatch.setattr(_udp_exit, "start_measurement", fail_udp)

    proxy = {"server": "socks5://198.51.100.9:1080"}
    geo = prepare_session_geo("Asia/Tokyo", proxy, locale="ja-JP", probe_egress=False)
    assert geo.timezone == "Asia/Tokyo"
    assert geo.egress_ip is None
    assert geo.locale.primary == "ja-JP"
    assert geo.udp_exit is None
    assert calls == {"tcp": 0, "udp": 0}


@pytest.mark.parametrize("tz", ["", "auto", "AUTO"])
def test_probe_egress_false_still_probes_and_fails_closed_for_auto_timezone(monkeypatch, tz):
    calls = {"tcp": 0}

    def fail_discover(proxy=None, **kw):
        calls["tcp"] += 1
        raise GeoTimezoneError("dead proxy", kind="connect_failed")

    monkeypatch.setattr(_geo, "discover_egress_ip", fail_discover)

    with pytest.raises(GeoTimezoneError) as excinfo:
        prepare_session_geo(tz, {"server": "http://proxy.example:8080"}, probe_egress=False)
    assert excinfo.value.kind == "connect_failed"
    assert calls["tcp"] == 1
