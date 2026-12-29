"""Comprehensive unit tests for Slices S8d, S7-S11, S12, and S13 in invisible_core."""
from __future__ import annotations

import base64
import copy
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import invisible_core
from invisible_core import (
    COMPOSER_STAMP_PREF,
    CURRENT_COMPOSER_STAMP,
    LIVE_PERSONA_FIELDS,
    MAX_PROFILE_DIR_LENGTH,
    PERSONA_FILENAME,
    ProxyEndpoint,
    WINDOWS_VERSIONS,
    _geo,
    _udp_exit,
    build_launch_plan,
    compose_session_prefs,
    decide_session_locale,
    generate_profile,
    get_default_stealth_prefs,
    gpu_media_capabilities,
    initial_persona_snapshot,
    parse_proxy,
    prepare_session_geo,
    probe_http_port80_connect,
    probe_proxy_capabilities,
    probe_socks5_connect_by_name,
    record_session_seed,
    render_noise_seed,
    resolve_session_seed,
    timezone_to_country,
    translate_profile_to_prefs,
    usable_viewport_for_panel,
    validate_composed_prefs_stamp,
    validate_live_persona_update,
    validate_profile_dir,
    validate_viewport_dict,
    validate_viewport_for_screen,
    validate_windows_timezone,
    validate_windows_version,
    write_persona_file,
    write_user_js,
)
from invisible_core._fpforge._sampler import (
    _CPT_SCREEN,
    derive_audio_output_latency_frames,
    derive_windows_version,
    sample as sample_raw,
)
from invisible_core._locale import _country_build
from invisible_core._webgl_personas import _gpu_pool
from invisible_core.juggler import SessionFiles
from invisible_core.juggler._behaviour import InputLatency, PageActs
from invisible_core.juggler.connection import ProtocolError
from invisible_core.juggler.keyboard import Keyboard
from invisible_core.juggler.protocol import COMMANDS
from invisible_core import process as P

pytestmark = pytest.mark.unit


# =============================================================================
#  S8d — Timezone -> country locale fallback
# =============================================================================

@pytest.mark.parametrize("tz,expected", [
    ("Europe/Berlin", "DE"),
    ("Europe/Amsterdam", "NL"),
    ("Asia/Tokyo", "JP"),
    ("America/New_York", "US"),
    ("Australia/Sydney", "AU"),
    ("Europe/Kyiv", "UA"),
    ("Asia/Kolkata", "IN"),
    # Legacy IANA links
    ("Asia/Calcutta", "IN"),
    ("Europe/Kiev", "UA"),
    ("America/Buenos_Aires", "AR"),
    ("Asia/Saigon", "VN"),
    # Non-geographical / unknown zones -> None
    ("UTC", None),
    ("GMT", None),
    ("Etc/UTC", None),
    ("Etc/GMT+5", None),
    ("", None),
    (None, None),
    ("Mars/Phobos", None),
])
def test_s8d_timezone_to_country_mapping(tz, expected):
    assert timezone_to_country(tz) == expected


def test_s8d_country_build_handles_empty_and_non_ip():
    assert _country_build("DE", "") == "de"
    assert _country_build("JP", "not-an-ip") == "ja"
    assert _country_build("FR", "   ") == "fr"


def test_s8d_locale_falls_back_to_timezone_country_without_warning(capsys):
    sock_proxy = {"server": "socks5://gw.example:1080"}
    loc = decide_session_locale("auto", egress_ip=None, proxy=sock_proxy, timezone="Europe/Berlin")
    assert loc.region == "DE"
    assert loc.primary == "de"
    assert capsys.readouterr().err == ""


def test_s8d_prepare_session_geo_uses_timezone_fallback_when_probe_skipped_or_missing_country(
    monkeypatch, capsys
):
    sock_proxy = {"server": "socks5://gw.example:1080"}
    geo = prepare_session_geo("Europe/Berlin", sock_proxy, "auto", probe_egress=False)
    assert geo.timezone == "Europe/Berlin"
    assert geo.egress_ip is None
    assert geo.locale.region == "DE"
    assert geo.locale.primary == "de"
    assert capsys.readouterr().err == ""

    monkeypatch.setattr(_geo, "discover_egress_ip", lambda *a, **kw: "203.0.113.9")
    monkeypatch.setattr(_geo, "ip_to_country", lambda ip, mmdb: None)
    monkeypatch.setattr(_geo, "ip_to_coordinates", lambda ip, mmdb: (_ for _ in ()).throw(KeyError("none")))
    monkeypatch.setattr(_geo, "ensure_geoip_mmdb", lambda *a, **kw: "fake.mmdb")
    geo2 = prepare_session_geo("Asia/Tokyo", sock_proxy, "auto")
    assert geo2.locale.region == "JP"
    assert geo2.locale.primary == "ja"
    assert capsys.readouterr().err == ""


def test_s8d_utc_timezone_still_warns_when_egress_unavailable(capsys):
    sock_proxy = {"server": "socks5://gw.example:1080"}
    loc = decide_session_locale("auto", egress_ip=None, proxy=sock_proxy, timezone="UTC")
    assert loc.primary == "en-US"
    assert "could not resolve the session locale" in capsys.readouterr().err


# =============================================================================
#  S8d — Single-family UDP probe early exit + cancellation
# =============================================================================

def test_s8d_has_matching_family():
    v4_servers = (("192.0.2.1", 3478),)
    v6_servers = (("2001:db8::1", 3478),)
    assert _udp_exit._has_matching_family("203.0.113.7", v4_servers) is True
    assert _udp_exit._has_matching_family("2001:db8::7", v4_servers) is False
    assert _udp_exit._has_matching_family("2001:db8::7", v6_servers) is True
    assert _udp_exit._has_matching_family(None, v4_servers) is True
    assert _udp_exit._has_matching_family("", v4_servers) is True


def test_s8d_measure_udp_exit_ipv6_exits_immediately_with_zero_sockets(monkeypatch):
    def must_not_probe(*a, **kw):
        raise AssertionError("probe_udp_exit must not be called when IP family mismatches")

    monkeypatch.setattr(_udp_exit, "probe_udp_exit", must_not_probe)
    t0 = time.monotonic()
    verdict = _udp_exit.measure_udp_exit(
        {"server": "socks5://127.0.0.1:1080"},
        "2001:db8::42",
        udp_stun_servers=["192.0.2.1:3478"],
    )
    elapsed = time.monotonic() - t0
    assert verdict == _udp_exit.NO
    assert elapsed < 0.1


def test_s8d_pending_measurement_cancels_promptly_on_ipv6_exit():
    from _udp_gateway import UdpGateway

    with UdpGateway() as gw:
        # Silent STUN target (unanswered loopback port) with long 11s budget.
        silent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        silent.bind(("127.0.0.1", 0))
        port = silent.getsockname()[1]
        try:
            pending = _udp_exit.PendingMeasurement(
                parse_proxy(gw.proxy),
                [("127.0.0.1", port)],
                budget=11.1,
                schedule=(0.0, 0.5, 1.5, 3.5),
            )
            assert pending is not None
            t0 = time.monotonic()
            verdict = pending.verdict_for("2001:db8::99")
            dt = time.monotonic() - t0
            assert verdict.final is True
            assert verdict.value == _udp_exit.NO
            assert dt < 0.15
            assert pending._cancel.is_set()
            pending._thread.join(timeout=1.5)
            assert not pending._thread.is_alive(), "background probe thread did not stop on cancel"
        finally:
            silent.close()


# =============================================================================
#  S8d — Proxy capability probes (SOCKS5 connect-by-name & HTTP port-80 CONNECT)
# =============================================================================

class _MockTcpServer:
    """Minimal loopback TCP server running one handler per accepted connection."""

    def __init__(self, handler):
        self._handler = handler
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(5)
        self.host, self.port = self._sock.getsockname()
        self.seen = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self._sock.settimeout(0.05)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(2.0)
                self._handler(conn, self.seen)
            finally:
                conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


@pytest.mark.parametrize("rep,expected", [(0x00, False), (0x02, True), (0x08, True), (0x01, True), (0x05, False)])
def test_s8d_probe_socks5_connect_by_name_with_and_without_auth(rep, expected):
    def handle(conn, seen):
        ver, nmethods = conn.recv(2)
        methods = conn.recv(nmethods)
        assert ver == 5
        if 0x02 in methods:
            conn.sendall(b"\x05\x02")
            aver = conn.recv(1)[0]
            ulen = conn.recv(1)[0]
            user = conn.recv(ulen).decode("utf-8")
            plen = conn.recv(1)[0]
            pwd = conn.recv(plen).decode("utf-8")
            seen.append(("auth", aver, user, pwd))
            conn.sendall(b"\x01\x00")
        else:
            conn.sendall(b"\x05\x00")
        req = conn.recv(10)
        seen.append(("req", req))
        conn.sendall(bytes([5, rep, 0, 1, 0, 0, 0, 0, 0, 0]))

    with _MockTcpServer(handle) as srv:
        proxy_dict = {"server": f"socks5://127.0.0.1:{srv.port}", "username": "alice", "password": "secret"}
        assert probe_socks5_connect_by_name(proxy_dict, timeout=2.0) is expected
        assert ("auth", 1, "alice", "secret") in srv.seen
        expected_req = b"\x05\x01\x00\x01" + socket.inet_aton("162.159.61.4") + struct.pack("!H", 443)
        assert ("req", expected_req) in srv.seen

    assert probe_socks5_connect_by_name({"server": "http://127.0.0.1:8080"}) is False


@pytest.mark.parametrize("status_line,expected", [
    ("HTTP/1.1 200 Connection Established", True),
    ("HTTP/1.1 403 Forbidden", False),
    ("HTTP/1.1 407 Proxy Authentication Required", False),
])
def test_s8d_probe_http_port80_connect(status_line, expected):
    def handle(conn, seen):
        data = conn.recv(4096).decode("latin-1")
        seen.append(data)
        conn.sendall(f"{status_line}\r\n\r\n".encode("ascii"))

    with _MockTcpServer(handle) as srv:
        proxy = {"server": f"http://127.0.0.1:{srv.port}", "username": "bob", "password": "pw"}
        assert probe_http_port80_connect(proxy, timeout=2.0) is expected
        assert srv.seen
        req_text = srv.seen[0]
        assert req_text.startswith("CONNECT api.ipify.org:80 HTTP/1.1\r\n")
        expected_b64 = base64.b64encode(b"bob:pw").decode("ascii")
        assert f"Proxy-Authorization: Basic {expected_b64}\r\n" in req_text

    assert probe_http_port80_connect({"server": "socks5://127.0.0.1:1080"}) is False


def test_s8d_proxy_endpoint_optional_capability_fields():
    ep = parse_proxy({"server": "socks5://10.0.0.1:1080"})
    assert ep is not None
    assert ep.connect_by_name is None and ep.port80_connect is None
    cmd_plain = ep.as_engine_command()
    assert "connectByName" not in cmd_plain and "port80Connect" not in cmd_plain

    ep_caps = ep._replace(udp="coherent", connect_by_name=True, port80_connect=False)
    cmd_caps = ep_caps.as_engine_command()
    assert cmd_caps["connectByName"] is True
    assert cmd_caps["port80Connect"] is False

    cmd_launch = _udp_exit.launch_proxy_command(
        {"server": "http://10.0.0.2:8080"}, port80_connect=True
    )
    assert cmd_launch["port80Connect"] is True


# =============================================================================
#  S7-S11 — Engine Prefs & Protocol Alignment
# =============================================================================

def test_s7_s11_full_31bit_hw_seed_and_draw_noise():
    seeds = [render_noise_seed(s) for s in range(2000)]
    assert all(type(v) is int and 1 <= v <= 0x7FFFFFFF for v in seeds)
    assert len(set(seeds)) >= 1995
    assert render_noise_seed(42) == render_noise_seed(42)
    prefs = translate_profile_to_prefs(generate_profile(42), timezone="America/New_York")
    assert prefs["zoom.stealth.fpp.hw_seed"] == render_noise_seed(42)
    assert prefs["zoom.stealth.webgl.draw_noise"] is True


def test_s7_s11_per_gpu_media_capabilities_av1_hw_decode():
    for entry in _gpu_pool():
        for k in ("hw_av1_decode", "hw_vp9_decode", "hw_h264_decode", "hw_hevc_decode"):
            assert type(entry[k]) is bool, (entry["key"], k)

    # Pre-AV1 GPUs -> hw_av1_decode=False
    for rend, dev in (
        ("ANGLE (AMD, Radeon R9 200 Series Direct3D11 vs_5_0 ps_5_0, D3D11)", "rx580_21925"),
        ("ANGLE (AMD, Radeon R9 200 Series Direct3D11 vs_5_0 ps_5_0, D3D11)", "renoir_21925"),
        ("ANGLE (AMD, Radeon R9 200 Series Direct3D11 vs_5_0 ps_5_0, D3D11)", ""),
        ("ANGLE (NVIDIA, NVIDIA GeForce GTX 980 Direct3D11 vs_5_0 ps_5_0, D3D11)", "gtx1650_62101"),
        ("ANGLE (NVIDIA, NVIDIA GeForce GTX 1060 Direct3D11 vs_5_0 ps_5_0, D3D11)", ""),
        ("ANGLE (NVIDIA, NVIDIA GeForce RTX 2070 Direct3D11 vs_5_0 ps_5_0, D3D11)", ""),
        ("ANGLE (Intel, Intel(R) HD Graphics 400 Direct3D11 vs_5_0 ps_5_0, D3D11)", "uhd620_2145"),
        ("ANGLE (Intel, Intel(R) HD Graphics 400 Direct3D11 vs_5_0 ps_5_0, D3D11)", "uhd630_2145"),
    ):
        assert gpu_media_capabilities(rend, dev)["hw_av1_decode"] is False, (rend, dev)

    # AV1-capable GPUs -> hw_av1_decode=True
    for rend, dev in (
        ("ANGLE (Intel, Intel(R) Arc(TM) A750 Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)", ""),
        ("ANGLE (NVIDIA, NVIDIA GeForce GTX 980 Direct3D11 vs_5_0 ps_5_0, D3D11)", "rtx3060_62101"),
        ("ANGLE (NVIDIA, NVIDIA GeForce GTX 980 Direct3D11 vs_5_0 ps_5_0, D3D11)", "rtx4060_62101"),
        ("ANGLE (NVIDIA, NVIDIA GeForce GTX 980 Direct3D11 vs_5_0 ps_5_0, D3D11)", "rtx5070_62101"),
        ("ANGLE (AMD, Radeon R9 200 Series Direct3D11 vs_5_0 ps_5_0, D3D11)", "rx6600_32015"),
        ("ANGLE (AMD, Radeon R9 200 Series Direct3D11 vs_5_0 ps_5_0, D3D11)", "rx7600_32015"),
        ("ANGLE (Intel, Intel(R) HD Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)", "irisxe_7085"),
    ):
        assert gpu_media_capabilities(rend, dev)["hw_av1_decode"] is True, (rend, dev)

    # Verify emitted prefs reflect both branches across real profiles
    seen_codes = set()
    for s in range(60):
        p = generate_profile(s)
        prefs = translate_profile_to_prefs(p, timezone="America/New_York")
        info = dict(l.rsplit("|", 1) for l in prefs["zoom.stealth.media.decoding_info"].split("\n"))
        supp = dict(l.split("|", 1) for l in prefs["zoom.stealth.media.decode_support"].split("\n"))
        has_hw = gpu_media_capabilities(p.gpu.renderer, p.gpu.device)["hw_av1_decode"]
        assert info["video/mp4|av01"] == ("111" if has_hw else "110")
        assert info["video/webm|av01"] == ("111" if has_hw else "110")
        if p.codec.av1_enabled:
            assert supp["video/av1"] == ("swhw" if has_hw else "sw")
        else:
            assert supp["video/av1"] == "no"
        seen_codes.add(info["video/mp4|av01"])
    assert seen_codes == {"110", "111"}


def test_s7_s11_wasapi_audio_latency_frames_and_new_prefs():
    p = generate_profile(42)
    assert type(p.audio.output_latency_frames) is int and p.audio.output_latency_frames > 0
    assert p.audio.output_latency_frames == derive_audio_output_latency_frames(
        42, p.audio.sample_rate, p.audio.output_latency_ms
    )
    # Coherent with sample_rate & latency_ms
    ratio_ms = (p.audio.output_latency_frames / p.audio.sample_rate) * 1000.0
    assert p.audio.output_latency_ms <= ratio_ms <= p.audio.output_latency_ms + 15.0

    # Re-derived when sample_rate pinned, or directly pinnable
    p_96k = generate_profile(42, pin={"audio.sample_rate": 96000})
    assert p_96k.audio.output_latency_frames == derive_audio_output_latency_frames(
        42, 96000, p_96k.audio.output_latency_ms
    )
    p_pinned_frames = generate_profile(42, pin={"audio.output_latency_frames": 1024})
    assert p_pinned_frames.audio.output_latency_frames == 1024

    prefs = compose_session_prefs(p, locale="en-US", timezone="America/New_York").prefs
    assert prefs["zoom.stealth.audio.output_latency_frames"] == p.audio.output_latency_frames
    assert prefs["zoom.stealth.vsync.grid_lock"] is True
    assert prefs["zoom.stealth.sensors.suppress_host"] is True
    assert prefs["zoom.stealth.audio.headless_sink_fallback"] is True
    assert prefs["zoom.stealth.eme.declared_key_systems"] == (
        "com.microsoft.playready.recommendation,"
        "com.microsoft.playready.recommendation.3000,"
        "com.microsoft.playready.recommendation.3000.clearlead"
    )


def test_s7_s11_seed_derived_windows_version_and_validation():
    versions = {generate_profile(s).windows_version for s in range(100)}
    assert len(versions) > 1
    assert versions <= set(WINDOWS_VERSIONS)
    assert generate_profile(42).windows_version == derive_windows_version(42)

    prefs = translate_profile_to_prefs(generate_profile(42), timezone="America/New_York")
    assert prefs["zoom.stealth.os.windows_version"] == derive_windows_version(42)

    pinned = generate_profile(42, pin={"desktop.windows_version": "10.0.26100.3476"})
    assert pinned.windows_version == "10.0.26100.3476"
    assert translate_profile_to_prefs(pinned, timezone="America/New_York")[
        "zoom.stealth.os.windows_version"
    ] == "10.0.26100.3476"

    for bad in ("", "9.0.26100.1", "10.1.26100.1", "10.0.18363.1", "10.0.26100", "10.0.abc.1", 26100, True):
        with pytest.raises(ValueError):
            validate_windows_version(bad)
        with pytest.raises(ValueError):
            generate_profile(42, pin={"desktop.windows_version": bad})


def test_s7_s11_protocol_mirror_and_keyboard_insert_text_timing_and_fallback():
    for cmd in ("Browser.applyLivePersona", "Page.addScriptTag", "Page.addStyleTag"):
        assert cmd in COMMANDS
    assert "box" in COMMANDS["Page.getContentQuads"]["params"]["fields"]
    insert_fields = COMMANDS["Page.insertText"]["params"]["fields"]
    assert {"text", "latency", "stroke", "at"} <= set(insert_fields)

    class _RecordingConn:
        def __init__(self, reject_timing=False):
            self.sent = []
            self.reject_timing = reject_timing

        def send(self, method, params, **kw):
            self.sent.append((method, dict(params)))
            if self.reject_timing and method == "Page.insertText" and set(params) != {"text"}:
                raise ProtocolError("Unexpected properties: stroke, at, latency")
            return {}

    conn = _RecordingConn()
    kb = Keyboard(conn, "S", acts=PageActs(1), latency=InputLatency.from_seed(7))
    kb.insert_text("é")
    assert len(conn.sent) == 1
    method, params = conn.sent[0]
    assert method == "Page.insertText"
    assert params["text"] == "é"
    assert "stroke" in params and "at" in params and 2.0 <= params["latency"] <= 30.0

    # Legacy binary fallback: rejects extra keys once, retries with {"text": text}, remembers legacy mode.
    old_conn = _RecordingConn(reject_timing=True)
    old_kb = Keyboard(old_conn, "S", acts=PageActs(1), latency=InputLatency.from_seed(7))
    old_kb.insert_text("é")
    assert len(old_conn.sent) == 2
    assert old_conn.sent[-1] == ("Page.insertText", {"text": "é"})
    old_kb.insert_text("ü")
    assert old_conn.sent[-1] == ("Page.insertText", {"text": "ü"})
    assert len(old_conn.sent) == 3  # no extra failed attempt once legacy mode recorded


# =============================================================================
#  S12 — Launch viewport= constraint
# =============================================================================

def test_s12_usable_viewport_matches_screen_profile_across_cpt():
    seen = set()
    for rows in _CPT_SCREEN.values():
        for row in rows:
            v = row["value"]
            key = (int(v["w"]), int(v["h"]), float(v["dpr"]))
            if key in seen:
                continue
            seen.add(key)
            p = generate_profile(7, pin={"screen.width": key[0], "screen.height": key[1], "screen.dpr": key[2]})
            assert usable_viewport_for_panel(*key) == p.screen.viewport


@pytest.mark.parametrize("bad_vp", [
    None,
    [1280, 720],
    "1280x720",
    {"width": 1280},
    {"height": 720},
    {"width": True, "height": 720},
    {"width": 1280, "height": False},
    {"width": 1280.5, "height": 720},
    {"width": "1280", "height": 720},
    {"width": 0, "height": 720},
    {"width": 1280, "height": -1},
])
def test_s12_validate_viewport_dict_rejects_bad_inputs(bad_vp):
    with pytest.raises(ValueError):
        validate_viewport_dict(bad_vp)


def test_s12_viewport_constraint_sampling_widening_pinned_and_determinism(tmp_path, monkeypatch):
    # Determinism: viewport=None must be identical to omitted viewport
    assert sample_raw(42) == sample_raw(42, viewport=None)
    assert generate_profile(42) == generate_profile(42, viewport=None)

    # Unpinned screen: large viewport widens across CPT to fit
    req = {"width": 2500, "height": 1300}
    for seed in (0, 1, 7, 42, 1234):
        p = generate_profile(seed, viewport=req)
        assert p.screen.viewport[0] >= 2500 and p.screen.viewport[1] >= 1300

    # Impossible viewport raises naming requested & max available usable viewport
    with pytest.raises(ValueError, match=r"9000x5000.*max available usable viewport"):
        generate_profile(42, viewport={"width": 9000, "height": 5000})

    # Pinned screen that fits succeeds; one that does not raises naming requested, usable, and screen
    ok = generate_profile(42, pin={"screen.width": 2560, "screen.height": 1440, "screen.dpr": 1.0},
                          viewport={"width": 1920, "height": 1080})
    assert ok.screen.width == 2560 and ok.screen.height == 1440
    with pytest.raises(ValueError, match=r"1920x1080.*usable viewport.*1920x1080"):
        generate_profile(42, pin={"screen.width": 1920, "screen.height": 1080, "screen.dpr": 1.0},
                         viewport={"width": 1920, "height": 1080})

    # validate_viewport_for_screen directly
    assert validate_viewport_for_screen({"width": 800, "height": 600}, (1920, 947), (1920, 1080)) == (800, 600)
    with pytest.raises(ValueError, match=r"2000x600.*1920x947.*1920x1080"):
        validate_viewport_for_screen({"width": 2000, "height": 600}, (1920, 947), (1920, 1080))

    # Threaded into get_default_stealth_prefs and build_launch_plan
    prefs = get_default_stealth_prefs(seed=42, timezone="America/New_York", locale="en-US",
                                      viewport={"width": 2500, "height": 1300})
    assert prefs["zoom.stealth.screen.width"] >= 2500
    assert prefs["zoom.stealth.screen.height"] >= 1300

    monkeypatch.setattr("invisible_core.download.ensure_binary", lambda ver=None: "/fake/firefox")
    monkeypatch.setattr(_geo, "prepare_session_geo", lambda *a, **kw: _geo.SessionGeo(
        "America/New_York", "198.51.100.4", locale=decide_session_locale("en-US")))
    plan = build_launch_plan(42, profile_dir=tmp_path / "vp_prof", timezone="America/New_York",
                             locale="en-US", viewport={"width": 2500, "height": 1300})
    user_js = (plan.profile_dir / "user.js").read_text(encoding="utf-8")
    assert COMPOSER_STAMP_PREF not in user_js


# =============================================================================
#  S12 — Windows timezone table validation
# =============================================================================

@pytest.mark.parametrize("tz,expected", [
    ("UTC", "UTC"),
    ("Etc/UTC", "Etc/UTC"),
    ("America/New_York", "America/New_York"),
    ("Europe/Berlin", "Europe/Berlin"),
    ("Asia/Kolkata", "Asia/Kolkata"),
    ("Europe/Kyiv", "Europe/Kyiv"),
    # Safe GeoIP link canonicalization
    ("Asia/Calcutta", "Asia/Kolkata"),
    ("Europe/Kiev", "Europe/Kyiv"),
    ("America/Buenos_Aires", "America/Argentina/Buenos_Aires"),
])
def test_s12_validate_windows_timezone_accepts_canonical_and_links(tz, expected):
    assert validate_windows_timezone(tz) == expected


@pytest.mark.parametrize("bad_tz", [
    "Etc/GMT+5",
    "Etc/GMT-3",
    "CET",
    "EST5EDT",
    "Factory",
    "Antarctica/Troll",
    "Mars/Phobos",
    "",
    "   ",
    "auto",
    None,
])
def test_s12_validate_windows_timezone_rejects_non_windows_zones(bad_tz):
    with pytest.raises(ValueError):
        validate_windows_timezone(bad_tz)
    with pytest.raises(ValueError):
        translate_profile_to_prefs(generate_profile(42), timezone=bad_tz)
    if bad_tz and str(bad_tz).strip() and str(bad_tz).strip().lower() != "auto":
        with pytest.raises(ValueError):
            prepare_session_geo(bad_tz, None, "en-US", probe_egress=False)


# =============================================================================
#  S12 — Profile dir validation
# =============================================================================

def test_s12_validate_profile_dir_rules_and_enforcement(tmp_path, monkeypatch):
    from invisible_core import _paths

    good = tmp_path / "valid_profile"
    assert validate_profile_dir(good) == good

    existing_file = tmp_path / "not_a_dir.txt"
    existing_file.write_text("hi", encoding="utf-8")

    too_long = tmp_path / ("a" * (MAX_PROFILE_DIR_LENGTH + 10))

    always_bad_paths = [
        "",
        "   ",
        None,
        123,
        str(tmp_path / ("bad" + chr(0) + "name")),  # explicit NUL test vector
        str(tmp_path / "bad\nname"),
        str(existing_file),
    ]
    for bad in always_bad_paths:
        with pytest.raises(ValueError):
            validate_profile_dir(bad)

    # P1-3: POSIX paths with colons or >208 chars are valid on non-Windows platforms.
    if sys.platform != "win32":
        posix_colon = tmp_path / "profile:2026-12-28"
        assert validate_profile_dir(posix_colon) == posix_colon
        assert validate_profile_dir(too_long) == too_long

    # Windows-specific rules enforced when check_windows_rules=True (or on win32).
    win_bad_paths = [
        str(too_long),
        str(tmp_path / "bad<name"),
        str(tmp_path / "bad>name"),
        str(tmp_path / 'bad"name'),
        str(tmp_path / "bad|name"),
        str(tmp_path / "bad?name"),
        str(tmp_path / "bad*name"),
        str(tmp_path / "bad:name"),
        str(tmp_path / "trailing_space "),
        str(tmp_path / "trailing_dot."),
        str(tmp_path / "CON"),
        str(tmp_path / "nul.profile"),
        str(tmp_path / "COM1"),
        str(tmp_path / "lpt9.dir"),
        str(tmp_path / "aux" / "sub"),
        r"\\?\C:\profiles\bad?name",
        r"\\?\C:\profiles\CON",
        r"\\?\UNC\server\share\NUL.txt",
    ]
    for bad in win_bad_paths:
        with pytest.raises(ValueError):
            validate_profile_dir(bad, check_windows_rules=True)

    # P1-3: Windows extended-length prefixes \\?\ and \\?\UNC\ do not falsely reject '?'.
    assert str(validate_profile_dir(r"\\?\C:\profiles\p1", check_windows_rules=True)) == r"\\?\C:\profiles\p1"
    assert (
        str(validate_profile_dir(r"\\?\UNC\server\share\p1", check_windows_rules=True))
        == r"\\?\UNC\server\share\p1"
    )

    # Enforced across resolve_session_seed, record_session_seed, write_user_js, SessionFiles
    # (cross-platform always, and Windows rules when running on win32).
    for bad_path in (str(existing_file), str(tmp_path / ("bad" + chr(0) + "dir"))):  # explicit NUL test vector
        with pytest.raises(ValueError):
            resolve_session_seed(42, bad_path)
        with pytest.raises(ValueError):
            record_session_seed(bad_path, 42)
        with pytest.raises(ValueError):
            write_user_js(bad_path, {"a.pref": 1})
        with pytest.raises(ValueError):
            SessionFiles(profile_dir=bad_path)

    monkeypatch.setattr(_paths.sys, "platform", "win32")
    for bad_path in (str(tmp_path / "CON"), str(too_long)):
        with pytest.raises(ValueError):
            resolve_session_seed(42, bad_path)
        with pytest.raises(ValueError):
            record_session_seed(bad_path, 42)
        with pytest.raises(ValueError):
            write_user_js(bad_path, {"a.pref": 1})
        with pytest.raises(ValueError):
            SessionFiles(profile_dir=bad_path)


# =============================================================================
#  S12 — Strict pin= value validation
# =============================================================================

@pytest.mark.parametrize("pin", [
    {"hardware.concurrency": 0},
    {"hardware.concurrency": 257},
    {"hardware.concurrency": True},
    {"hardware.concurrency": False},
    {"hardware.concurrency": 4.0},
    {"hardware.storage_quota_mb": 9},
    {"hardware.storage_quota_mb": True},
    {"hardware.disk_mb": 512},
    {"hardware.disk_mb": True},
    {"hardware.disk_gb": 0},
    {"hardware.disk_mb": 4096, "hardware.storage_quota_mb": 8192},
    {"hardware.disk_gb": 4, "hardware.storage_quota_mb": 5000},
    {"hardware.disk_mb": 4096, "hardware.disk_gb": 8},
    # Invalid (gamma, contrast) refused EVEN when font.alpha_ladder is pinned!
    {"font.cleartype_gamma": 2000, "font.alpha_ladder": "0,128,255"},
    {"font.cleartype_contrast": 77, "font.alpha_ladder": "0,128,255"},
    {"font.cleartype_level": -1},
    {"font.cleartype_level": 101},
    {"font.cleartype_level": True},
    {"font.cleartype_pixel_structure": 3},
    {"font.cleartype_pixel_structure": False},
    {"font.cleartype_rendering_mode": 6},
    {"font.cleartype_rendering_mode": -1},
    {"font.freetype_gamma": -1},
    {"font.freetype_gamma": 401},
    {"font.freetype_contrast": -1},
    {"font.freetype_contrast": 1001},
    {"font.system_text_quality": False},
    {"font.system_text_quality": True},
    {"font.system_text_quality": 3},
    {"font.ui_size": 0},
    {"font.ui_size": -5},
    {"font.ui_size": "NaN"},
    {"font.ui_size": "inf"},
    {"font.ui_size": True},
    {"font.ui_size": "bad"},
    {"font.monospace_size": 0},
    {"font.monospace_size": True},
    {"font.monospace_size": 12.5},
    {"desktop.text_scale": 99},
    {"desktop.text_scale": 226},
    {"desktop.text_scale": True},
    {"hardware.accessibility_overrides": 1},
    {"hardware.accessibility_overrides": "true"},
    {"screen.width": 319},
    {"screen.width": True},
    {"screen.height": 239},
    {"screen.taskbar_px": -1},
    {"screen.taskbar_px": 2000},
    {"screen.refresh_hz": 0},
    {"screen.color_depth": 16},
    {"screen.color_depth": True},
    {"hardware.max_touch_points": -1},
    {"hardware.max_touch_points": False},
    {"hardware.media_enumeration_ms": -1},
    {"audio.sample_rate": 4000},
    {"audio.output_latency_ms": 0},
    {"audio.output_latency_frames": 0},
    {"audio.max_channel_count": 0},
])
def test_s12_unhonorable_pin_values_are_rejected(pin):
    with pytest.raises(ValueError):
        generate_profile(42, pin=pin)


def test_s12_valid_disk_and_quota_pins_succeed():
    p = generate_profile(42, pin={"hardware.disk_mb": 16384, "hardware.storage_quota_mb": 8192})
    assert p.hardware.disk_mb == 16384
    assert p.hardware.disk_gb == 16
    assert p.hardware.storage_quota_mb == 8192

    p_gb = generate_profile(42, pin={"hardware.disk_gb": 8})
    assert p_gb.hardware.disk_mb == 8192
    assert p_gb.hardware.storage_quota_mb == 4096


# =============================================================================
#  S12 — Composer version stamp
# =============================================================================

def test_s12_composer_stamp_set_validated_and_stripped_on_write(tmp_path):
    composed = compose_session_prefs(generate_profile(42), locale="en-US", timezone="America/New_York").prefs
    assert composed[COMPOSER_STAMP_PREF] == CURRENT_COMPOSER_STAMP
    assert type(composed[COMPOSER_STAMP_PREF]) is int
    validate_composed_prefs_stamp(composed)

    for bad in ({}, {COMPOSER_STAMP_PREF: CURRENT_COMPOSER_STAMP + 1}, {COMPOSER_STAMP_PREF: True}, {COMPOSER_STAMP_PREF: "1"}):
        with pytest.raises(ValueError):
            validate_composed_prefs_stamp(bad)

    composed["invisible.server.extra_internal"] = "secret"
    out = write_user_js(tmp_path / "stamp_prof", composed)
    text = out.read_text(encoding="utf-8")
    assert COMPOSER_STAMP_PREF not in text
    assert "invisible.server." not in text
    assert "zoom.stealth.os.windows_version" in text


# =============================================================================
#  S12 — POSIX EngineTree reused-PID process identity guard
# =============================================================================

@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PGID reuse guard test")
def test_s12_posix_engine_tree_refuses_to_signal_reused_leader_pid(monkeypatch):
    signals = []
    monkeypatch.setattr(P.os, "killpg", lambda pgid, sig: signals.append((pgid, sig)) if sig != 0 else None)
    monkeypatch.setattr(P, "_pids_in_group", lambda pgid: [pgid])

    # Leader has already been reaped (poll returns 0), yet PID == self.pid is alive again -> reused!
    tree = P.EngineTree(43210, group=True, poll=lambda: 0, token=P.SessionToken("tok-abc"))
    assert tree._group_alive() is False
    assert tree._gone is True
    assert tree.end() == 0
    assert signals == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PGID reuse guard test")
def test_s12_posix_engine_tree_refuses_to_signal_mismatched_token_group(monkeypatch):
    signals = []
    monkeypatch.setattr(P.os, "killpg", lambda pgid, sig: signals.append((pgid, sig)) if sig != 0 else None)
    monkeypatch.setattr(P, "_pids_in_group", lambda pgid: [99991])
    monkeypatch.setattr(P, "_proc_has_token", lambda pid, tok: False)

    tree = P.EngineTree(43211, group=True, poll=lambda: 0, token=P.SessionToken("tok-ours"))
    assert tree._group_alive() is False
    assert tree._gone is True
    assert tree.end() == 0
    assert signals == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PGID reuse guard test")
def test_s12_posix_engine_tree_signals_verified_token_group_and_keys_kind_cache_by_start_time(
    tmp_path, monkeypatch
):
    # 1. Verify _kind cache keys on (pid, start_key), not bare pid
    current_start = [100]
    cmds = [["firefox", "-contentproc"]]
    monkeypatch.setattr(P, "_command_line_is_final", lambda: True)
    monkeypatch.setattr(P, "_proc_start_key", lambda pid: current_start[0])
    monkeypatch.setattr(P, "_command_line_of", lambda pid: cmds[0])

    t = P.EngineTree(os.getpid())
    assert t._survives(555) is False
    # Same PID reused with a new start_key and now a pingsender command line -> cache misses!
    current_start[0] = 200
    cmds[0] = ["pingsender", "ping"]
    assert t._survives(555) is True

    # 2. Real subprocess in its own PGID carrying our SessionToken
    monkeypatch.undo()
    token = P.SessionToken.mint()
    ready = tmp_path / "child_ready"
    script = (
        "import os, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', "
        "\"import sys, time; open(sys.argv[1], 'w').close(); time.sleep(30)\", sys.argv[1]])\n"
        "while not os.path.exists(sys.argv[1]): time.sleep(0.01)\n"
    )
    leader = subprocess.Popen(
        [sys.executable, "-c", script, str(ready)],
        process_group=0,
        env=token.stamp(dict(os.environ)),
    )
    try:
        leader.wait(timeout=10)
        assert ready.exists()
        tree = P.EngineTree(leader.pid, group=True, poll=leader.poll, token=token)
        assert tree._group_alive() is True
        assert tree.end(timeout=5.0) == 1
        assert tree._group_alive() is False
    finally:
        try:
            os.killpg(leader.pid, 9)
        except OSError:
            pass


# =============================================================================
#  S13 — Pure Persona File Format & Live-Update Validator
# =============================================================================

def test_s13_persona_snapshot_atomic_write_and_full_13_surface_live_update(tmp_path):
    assert PERSONA_FILENAME == "invisible-persona.json"
    assert len(LIVE_PERSONA_FIELDS) == 13

    profile = generate_profile(42, pin={"hardware.disk_mb": 65536})
    snap = initial_persona_snapshot(
        profile,
        timezone="America/New_York",
        locale="en-US",
        geolocation={"latitude": 40.7128, "longitude": -74.006, "accuracy": 20},
    )
    assert LIVE_PERSONA_FIELDS <= set(snap)

    written = write_persona_file(tmp_path / "p13", snap)
    assert written == tmp_path / "p13" / PERSONA_FILENAME
    assert json.loads(written.read_text(encoding="utf-8")) == snap
    # No leftover temporary files after atomic replace
    assert [p.name for p in (tmp_path / "p13").iterdir()] == [PERSONA_FILENAME]

    other_gpu = next(g for g in _gpu_pool() if g["renderer"] != profile.gpu.renderer)
    before = copy.deepcopy(snap)
    incoming = {
        "timezone": "Asia/Calcutta",  # link canonicalizes to Asia/Kolkata
        "locale": ["de-DE", "de", "en-US", "en"],  # alias for languages
        "ui_language": "de-DE",
        "keyboard_layout": "0407:00000407",
        "geolocation": {"latitude": 52.52, "longitude": 13.405, "accuracy": 25},
        "hardware_concurrency": 16 if snap["processors"] != 16 else 8,  # alias for processors
        "storage_quota_mb": 32768,
        "prefers_reduced_motion": True,
        "prefers_reduced_transparency": 1,
        "media_enumeration_ms": snap["media_enumeration_ms"] + 50,
        "speech_voices": "Microsoft Hedda - German (Germany)|de-DE|1|1",
        "noise_seed": 777777,
        "gpu": {"renderer": other_gpu["renderer"], "vendor": other_gpu["vendor"]},
        # Unchanged startup-only fields in a full-file reload must be allowed
        "screen": copy.deepcopy(snap["screen"]),
        "branding": snap["branding"],
        "windows_version": snap["windows_version"],
    }
    patch = validate_live_persona_update(snap, json.dumps(incoming))
    assert snap == before, "current_snapshot must never be mutated"
    assert set(patch.changed_fields) == LIVE_PERSONA_FIELDS
    assert patch.timezone == "Asia/Kolkata"
    assert patch.locale == "de-DE, de, en-US, en"
    assert patch.keyboard_layout == "0407:00000407"
    assert patch.has_geolocation is True
    assert patch.geolocation == {"latitude": 52.52, "longitude": 13.405, "accuracy": 25.0}

    jp = patch.juggler_payload
    assert jp["timezoneId"] == "Asia/Kolkata"
    assert jp["locale"] == "de-DE, de, en-US, en"
    assert jp["uiLocale"] == "de-DE"
    assert jp["geolocation"] == {"latitude": 52.52, "longitude": 13.405, "accuracy": 25.0}
    assert jp["hardwareConcurrency"] == incoming["hardware_concurrency"]
    assert jp["storageQuotaMb"] == 32768
    assert jp["prefersReducedMotion"] is True
    assert jp["prefersReducedTransparency"] is True
    assert jp["mediaEnumerationMs"] == incoming["media_enumeration_ms"]
    assert jp["voicesList"] == "Microsoft Hedda - German (Germany)|de-DE|1|1"
    assert jp["noiseSeed"] == 777777
    assert set(jp["webgl"]) == {
        "vendor", "renderer", "extensions", "webgl2Extensions",
        "intParams", "floatParams", "int2Params", "shaderPrecisions",
    }
    assert jp["webgl"]["renderer"] == other_gpu["renderer"]


@pytest.mark.parametrize("bad_incoming", [
    "{not valid json",
    [1, 2, 3],
    None,
    {"unknown_evil_key": 1},
    # Startup-only field edits refused
    {"screen": {"width": 3840, "height": 2160}},
    {"fonts": {"ui_family": "Arial"}},
    {"branding": "unofficial"},
    {"windows_version": "10.0.26100.1742"},
    {"audio": {"sample_rate": 96000}},
    {"audio.sample_rate": 96000},
    {"max_touch_points": 5},
    # Impossible machine values refused
    {"timezone": "Etc/GMT+5"},
    {"timezone": "Antarctica/Troll"},
    {"languages": "en-US, "},
    {"languages": ""},
    {"ui_language": "123"},
    {"keyboard_layout": "not-a-layout"},
    {"keyboard_layout": "0409:ZZZZZZZZ"},
    {"geolocation": {"latitude": 95.0, "longitude": 0.0}},
    {"geolocation": {"latitude": 0.0, "longitude": 181.0}},
    {"geolocation": {"latitude": 10.0, "longitude": 10.0, "accuracy": -1}},
    {"geolocation": {"latitude": 10.0, "longitude": 10.0, "altitude": 5}},
    {"processors": 0},
    {"processors": 257},
    {"processors": True},
    {"storage_quota_mb": 9},
    {"storage_quota_mb": 100000},  # > disk_mb (65536)
    {"storage_quota_mb": True},
    {"prefers_reduced_motion": 2},
    {"prefers_reduced_transparency": "yes"},
    {"media_enumeration_ms": -1},
    {"speech_voices": ""},
    {"speech_voices": "MalformedVoiceNoPipes"},
    {"speech_voices": "Name|en-US|2|1"},
    {"noise_seed": 0},
    {"noise_seed": -5},
    {"noise_seed": 1 << 31},
    {"noise_seed": True},
    {"gpu": "ANGLE (Fake, Nonexistent GPU 9999, D3D11)"},
    {"gpu": {"renderer": ""}},
])
def test_s13_validate_live_persona_update_refuses_bad_updates_without_mutating_snapshot(bad_incoming):
    profile = generate_profile(42, pin={"hardware.disk_mb": 65536})
    snap = initial_persona_snapshot(profile, timezone="America/New_York", locale="en-US")
    before = copy.deepcopy(snap)
    with pytest.raises(ValueError):
        validate_live_persona_update(snap, bad_incoming)
    assert snap == before


# =============================================================================
#  Wave B/C Review Regression Tests (P0-2, P1-1, P1-3, P1-4, P1-5)
# =============================================================================

@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PGID reuse guard test")
def test_p0_2_engine_tree_never_fails_open_on_unreadable_token_environ(monkeypatch):
    """P0-2(1): _proc_has_token returning None must be rejected (never fail open)."""
    killpg_calls = []
    kill_calls = []
    monkeypatch.setattr(P.os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)) if sig != 0 else None)
    monkeypatch.setattr(P.os, "kill", lambda pid, sig: kill_calls.append((pid, sig)))
    monkeypatch.setattr(P, "_pids_in_group", lambda pgid: [99991])
    monkeypatch.setattr(P, "_proc_has_token", lambda pid, tok: None)

    tree = P.EngineTree(43212, group=True, poll=lambda: 0, token=P.SessionToken("tok-ours"))
    assert tree._verified_group_pids() == []
    assert tree._gone is True
    assert tree.end(timeout=1.0) == 0
    assert killpg_calls == []
    assert kill_calls == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PGID reuse guard test")
def test_p0_2_engine_tree_tokenless_requires_observed_child_snapshot_and_uses_kill(monkeypatch):
    """P0-2(2)&(3): Without token, only children snapshotted while leader was alive are signalled via os.kill (never killpg)."""
    killpg_calls = []
    kill_calls = []
    leader_alive = [True]
    group_members = [[50000, 50001]]
    start_keys = {50000: 1000, 50001: 1005, 50002: 2000}

    monkeypatch.setattr(P, "_proc_start_key", lambda pid: start_keys.get(pid) if (pid != 50000 or leader_alive[0]) else None)
    monkeypatch.setattr(P, "_proc_state", lambda pid: b"S" if (pid != 50000 or leader_alive[0]) else None)
    monkeypatch.setattr(P, "_pids_in_group", lambda pgid: list(group_members[0]))
    monkeypatch.setattr(P.os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)) if sig != 0 else None)
    monkeypatch.setattr(P.os, "kill", lambda pid, sig: kill_calls.append((pid, sig)))

    # Construct while leader (50000) is provably alive -> snapshots (50001, 1005).
    tree = P.EngineTree(50000, group=True, poll=lambda: None if leader_alive[0] else 0, token=None)
    assert (50001, 1005) in tree._verified_children

    # Leader exits; PID 50002 appears with start_key 2000 > 1000 (simulating reused PGID member!).
    leader_alive[0] = False
    group_members[0] = [50002]
    assert tree._verified_group_pids() == []
    assert tree._gone is True
    assert tree._signal_group(15) is False
    assert killpg_calls == []
    assert kill_calls == []

    # Reset and verify our observed child (50001, 1005) IS signalled via os.kill, NEVER os.killpg!
    tree._gone = False
    group_members[0] = [50001, 50002]
    assert tree._signal_group(15) is True
    assert killpg_calls == []
    assert kill_calls == [(50001, 15)]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PGID reuse guard test")
def test_p0_2_engine_tree_eperm_reused_pgid_returns_false_immediately(monkeypatch):
    """P0-2(4): PermissionError from another user's reused PGID returns False/[] immediately without stalling."""
    def _eperm(pgid, sig):
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(P.os, "killpg", _eperm)
    monkeypatch.setattr(P, "_pids_in_group", lambda pgid: [88881])
    monkeypatch.setattr(P, "_proc_has_token", lambda pid, tok: None)

    tree = P.EngineTree(43213, group=True, poll=lambda: 0, token=P.SessionToken("tok-ours"))
    t0 = time.monotonic()
    assert tree._group_alive() is False
    assert tree._group_members() == []
    assert tree.end(timeout=10.0) == 0
    assert time.monotonic() - t0 < 0.5


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGCHLD=SIG_IGN test")
def test_p0_2_posix_process_poll_guards_sigchld_ign_echild_false_positive(monkeypatch):
    """P0-2(5): ECHILD from waitpid under SIGCHLD=SIG_IGN must NOT report exited while leader is still alive."""
    from invisible_core.juggler import connection as juggler_conn

    alive_state = [b"S"]
    monkeypatch.setattr(P, "_proc_start_key", lambda pid: 7777 if alive_state[0] is not None else None)
    monkeypatch.setattr(P, "_proc_state", lambda pid: alive_state[0])
    monkeypatch.setattr(juggler_conn.os, "waitpid", lambda pid, flags: (_ for _ in ()).throw(ChildProcessError("ECHILD")))

    proc = juggler_conn._PosixProcess(61234, stdout=None, token=P.SessionToken("tok"))
    # Leader still running (state='S', matching start_key) -> poll() MUST return None!
    assert proc.poll() is None
    assert proc.tree._leader_reaped() is False

    # Once leader becomes zombie or disappears -> poll() returns 0 and _leader_reaped() is True!
    alive_state[0] = b"Z"
    assert proc.poll() == 0
    assert proc.tree._leader_reaped() is True


def test_p1_1_keyboard_set_layout_thread_safe_under_concurrent_typing():
    """P1-1: Concurrent set_layout() + describe()/layout/type() never hits IndexError or KeyError."""
    sent = []

    class _FakeConn:
        def send(self, method, params, session=None, timeout=None):
            sent.append((method, params))
            return {}

    kb = Keyboard(_FakeConn(), "sess-1", acts=PageActs(), layout="0419:00000419;0409:00000409")
    stop = threading.Event()
    errors: list[BaseException] = []

    def _swapper():
        layouts = ("0419:00000419;0409:00000409", "0407:00000407", "us")
        idx = 0
        try:
            while not stop.is_set():
                kb.set_layout(layouts[idx % len(layouts)])
                idx += 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=_swapper, daemon=True)
    t.start()
    try:
        for _ in range(40):
            _ = kb.layout
            kb.describe("Enter")
            kb.type("abc123")
    finally:
        stop.set()
        t.join(timeout=2.0)
    assert errors == [], f"concurrent set_layout errors: {errors!r}"


def test_p1_3_translate_profile_to_prefs_emits_current_composer_stamp(tmp_path):
    """P1-3: translate_profile_to_prefs() carries CURRENT_COMPOSER_STAMP and write_user_js strips it."""
    profile = generate_profile(42)
    prefs = translate_profile_to_prefs(profile, timezone="America/New_York", locale="en-US")
    assert prefs[COMPOSER_STAMP_PREF] == CURRENT_COMPOSER_STAMP
    validate_composed_prefs_stamp(prefs)
    out = write_user_js(tmp_path / "stamped_prof", prefs)
    assert COMPOSER_STAMP_PREF not in out.read_text(encoding="utf-8")


def test_p1_4_http_port80_probe_closes_raw_socket_on_tls_wrap_error(monkeypatch):
    """P1-4: probe_http_port80_connect closes raw_sock when ssl.wrap_socket raises (no FD leak)."""
    closed = []

    class _FakeRawSock:
        def settimeout(self, _t):
            pass

        def close(self):
            closed.append(True)

    class _FailCtx:
        def wrap_socket(self, _raw, server_hostname=None):
            raise OSError("TLS handshake failed")

    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: _FakeRawSock())
    monkeypatch.setattr("invisible_core._proxy.ssl.create_default_context", lambda: _FailCtx())

    assert probe_http_port80_connect({"server": "https://127.0.0.1:4443"}, timeout=0.5) is False
    assert closed == [True], "raw_sock leaked when wrap_socket raised"


def test_p1_4_proxy_probes_enforce_total_wall_clock_deadline_against_tarpit():
    """P1-4: Both HTTP and SOCKS5 probes abort strictly at total wall-clock deadline against slow trickle servers."""
    stop = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    def _tarpit():
        srv.settimeout(0.05)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(0.1)
                try:
                    conn.recv(256)
                except OSError:
                    pass
                # Trickle 1 byte every 40ms with no CRLF -> would hang forever if timeout reset per recv!
                for _ in range(40):
                    if stop.is_set():
                        break
                    try:
                        conn.sendall(b"X")
                    except OSError:
                        break
                    stop.wait(0.04)
            finally:
                conn.close()

    t = threading.Thread(target=_tarpit, daemon=True)
    t.start()
    try:
        t0 = time.monotonic()
        assert probe_http_port80_connect({"server": f"http://127.0.0.1:{port}"}, timeout=0.25) is False
        assert time.monotonic() - t0 < 0.7

        t1 = time.monotonic()
        assert probe_socks5_connect_by_name({"server": f"socks5://127.0.0.1:{port}"}, timeout=0.25) is False
        assert time.monotonic() - t1 < 0.7
    finally:
        stop.set()
        srv.close()
        t.join(timeout=2.0)


def test_p1_4_probe_proxy_capabilities_wired_and_no_dead_global(monkeypatch):
    """P1-4: probe_proxy_capabilities replaces dead _PROXY_CAPABILITY_PROBES and supports socks5h/http."""
    assert not hasattr(_geo, "_PROXY_CAPABILITY_PROBES")
    assert probe_proxy_capabilities(None) is None

    monkeypatch.setattr("invisible_core._proxy.probe_socks5_connect_by_name", lambda ep, timeout=3.0: True)
    monkeypatch.setattr("invisible_core._proxy.probe_http_port80_connect", lambda ep, timeout=3.0: True)

    ep_socks = probe_proxy_capabilities({"server": "socks5h://127.0.0.1:1080"}, timeout=0.5)
    assert ep_socks is not None
    assert ep_socks.type == "socks"
    assert ep_socks.connect_by_name is True
    assert ep_socks.port80_connect is None

    ep_http = probe_proxy_capabilities({"server": "http://127.0.0.1:8080"}, timeout=0.5)
    assert ep_http is not None
    assert ep_http.type == "http"
    assert ep_http.port80_connect is True
    assert ep_http.connect_by_name is None

    monkeypatch.setattr(_geo, "discover_egress_ip", lambda *a, **k: "203.0.113.7")
    monkeypatch.setattr(_geo, "probe_proxy_capabilities", lambda px, timeout=3.0: ep_http)
    geo = prepare_session_geo(
        "America/New_York",
        {"server": "http://127.0.0.1:8080"},
        locale="en-US",
        probe_capabilities=True,
    )
    assert geo.proxy_capabilities == ep_http


def test_p1_5_udp_probe_cancels_fast_during_hanging_connect_and_associate(monkeypatch):
    """P1-5: Non-blocking connect + SOCKS5 _associate honor cancel.is_set() in < 200ms (not 11.1s)."""
    # 1. Cancel during silent SOCKS5 _associate (TCP accepted, server never replies).
    stop = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    accepted = []

    def _hang_accept():
        srv.settimeout(0.05)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
                accepted.append(conn)
            except socket.timeout:
                continue
            except OSError:
                break

    t = threading.Thread(target=_hang_accept, daemon=True)
    t.start()
    try:
        ep = parse_proxy({"server": f"socks5://127.0.0.1:{port}"})
        cancel = threading.Event()
        timer = threading.Timer(0.06, cancel.set)
        timer.start()
        t0 = time.monotonic()
        res = _udp_exit.probe_udp_exit(ep, [("127.0.0.1", 3478)], budget=11.1, cancel=cancel)
        dt = time.monotonic() - t0
        timer.cancel()
        assert res.outcome == "cancelled"
        assert dt < 0.4, f"cancel during _associate took {dt:.2f}s"

        # 2. prepare_session_geo('auto', dead_proxy) cancels PendingMeasurement promptly (< 0.5s).
        monkeypatch.setattr(
            _geo,
            "discover_egress_ip",
            lambda *a, **k: (_ for _ in ()).throw(_geo.GeoTimezoneError("proxy dead")),
        )
        t1 = time.monotonic()
        with pytest.raises(_geo.GeoTimezoneError):
            prepare_session_geo(
                "auto",
                {"server": f"socks5://127.0.0.1:{port}"},
                udp_stun_servers=["127.0.0.1:3478"],
            )
        dt_auto = time.monotonic() - t1
        assert dt_auto < 0.6, f"prepare_session_geo(auto) stalled {dt_auto:.2f}s on dead UDP probe"

        # 3. prepare_session_geo('Asia/Tokyo', hanging_proxy) fast-aborts (< 0.8s, not 11.1s).
        t2 = time.monotonic()
        geo_explicit = prepare_session_geo(
            "Asia/Tokyo",
            {"server": f"socks5://127.0.0.1:{port}"},
            locale="en-US",
            udp_stun_servers=["127.0.0.1:3478"],
        )
        dt_exp = time.monotonic() - t2
        assert geo_explicit.udp_exit == "unmeasured"
        assert dt_exp < 0.9, f"prepare_session_geo(explicit) stalled {dt_exp:.2f}s on dead UDP probe"

        # 4. Cancel during simulated EINPROGRESS non-blocking TCP connect.
        import errno as _errno

        class _StuckConnectSock:
            def __init__(self, *_a):
                self.closed = False

            def setblocking(self, _flag):
                pass

            def connect_ex(self, _sa):
                return _errno.EINPROGRESS

            def fileno(self):
                return 1

            def close(self):
                self.closed = True

        monkeypatch.setattr(_udp_exit.socket, "socket", _StuckConnectSock)
        monkeypatch.setattr(_udp_exit.select, "select", lambda r, w, e, timeout: (time.sleep(min(timeout, 0.02)), ([], [], []))[1])
        cancel2 = threading.Event()
        timer2 = threading.Timer(0.05, cancel2.set)
        timer2.start()
        t3 = time.monotonic()
        res2 = _udp_exit.probe_udp_exit(ep, [("127.0.0.1", 3478)], budget=11.1, cancel=cancel2)
        dt_conn = time.monotonic() - t3
        timer2.cancel()
        assert res2.outcome == "cancelled"
        assert dt_conn < 0.4, f"cancel during EINPROGRESS connect took {dt_conn:.2f}s"
    finally:
        stop.set()
        for c in accepted:
            try:
                c.close()
            except OSError:
                pass
        srv.close()
        t.join(timeout=2.0)
