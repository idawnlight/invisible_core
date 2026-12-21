"""The first run's terms of use are the core's decision: already accepted, on every host.

On a new profile official Firefox opens the pre-onboarding modal (the terms of
use) over the page, and until someone accepts the page has no focus and gets no
mouse event. Every launch here is a new profile. The core
decides it, and by default nothing appears. Measured on official 159.0 with
coord/firstrun/first_run_probe.py (the reasons are next to the prefs in
prefs.py): `browser.preonboarding.enabled` false alone gives way to the legacy
data-reporting flow (a privacy tab, or a bar at 60 s that takes 40 px of
innerHeight); the two `termsofuse.accepted*` silence both flows.
"""
from __future__ import annotations

import datetime
import json
import re
import sys

import pytest

from invisible_core import launch
from invisible_core._fpforge import generate_profile
from invisible_core.launch import write_user_js
from invisible_core.prefs import _BASELINE, compose_session_prefs, translate_profile_to_prefs

from _engine_source import EngineSource

pytestmark = pytest.mark.unit
_SOURCE = EngineSource.pinned()

FIRST_RUN = {
    "browser.preonboarding.enabled": False,
    "termsofuse.acceptedVersion": 4,
    "termsofuse.acceptedDate": "1797840000000",
}

# Mozilla live Nimbus rollout `updated-privacy-notice-notification-dec-2026` cutoff (2026-12-14T12:00:00Z).
DEC_2026_PRIVACY_NOTICE_CUTOFF_MS = 1797249600000


@pytest.mark.parametrize("seed", [1, 7, 12, 29, 404])
@pytest.mark.parametrize("virtual_display", [False, True])
def test_always_emitted_and_equal_on_win32_and_linux(monkeypatch, seed, virtual_display):
    seen = {}
    for platform in ("win32", "linux"):
        monkeypatch.setattr(sys, "platform", platform)
        prefs = translate_profile_to_prefs(generate_profile(seed=seed), timezone="America/New_York",
                                           virtual_display=virtual_display)
        seen[platform] = {k: prefs.get(k, "<absent>") for k in FIRST_RUN}
    assert seen["win32"] == FIRST_RUN
    assert seen["linux"] == seen["win32"]


def test_declared_in_the_baseline_not_by_a_platform_table():
    for k, v in FIRST_RUN.items():
        assert _BASELINE.get(k) == v, k
        assert type(_BASELINE[k]) is type(v), k


def _firefox_js_int(text, name):
    m = re.search(r'^pref\("%s",\s*(\d+)\);' % re.escape(name), text, re.M)
    assert m, "%s not in firefox.js at %s" % (name, _SOURCE.commit)
    return int(m.group(1))


@pytest.mark.skipif(_SOURCE.unavailable() is not None, reason=_SOURCE.unavailable() or "")
def test_the_acceptance_is_still_valid_for_the_engines_firefox():
    """hasUserAcceptedCurrentTOU: a date from OLDEST_ALLOWED_TOU_ACCEPTANCE_YEAR
    on, and a version not below termsofuse.minimumVersion. A Firefox that raises
    the version fails here instead of bringing the modal back silently."""
    firefox_js = _SOURCE.show("browser/app/profile/firefox.js")
    policy = _SOURCE.show("toolkit/components/telemetry/app/TelemetryReportingPolicy.sys.mjs")
    assert firefox_js and policy, "sources not in %s" % _SOURCE.commit
    accepted = _BASELINE["termsofuse.acceptedVersion"]
    assert accepted >= _firefox_js_int(firefox_js, "termsofuse.minimumVersion")
    # the version a person who accepted the current terms holds, not a number above any
    assert accepted == _firefox_js_int(firefox_js, "termsofuse.currentVersion")
    oldest = int(re.search(r"OLDEST_ALLOWED_TOU_ACCEPTANCE_YEAR = (\d+);", policy).group(1))
    when = datetime.datetime.fromtimestamp(int(_BASELINE["termsofuse.acceptedDate"]) / 1000,
                                           datetime.timezone.utc)
    assert when.year >= oldest
    # the switch the pref drives is still read where the modal is decided
    assert 'getBoolPref("browser.preonboarding.enabled"' in policy


def test_accepted_date_is_past_the_dec_2026_privacy_notice_threshold_and_deterministic(monkeypatch):
    """Pure pref composition must clear the Dec 2026 Nimbus rollout cutoff and stay
    100% deterministic for the same seed and inputs even as wall-clock time advances."""
    assert int(_BASELINE["termsofuse.acceptedDate"]) >= DEC_2026_PRIVACY_NOTICE_CUTOFF_MS

    profile = generate_profile(seed=42)
    monkeypatch.setattr(launch.time, "time", lambda: 1797840600.0)
    t1 = translate_profile_to_prefs(profile, timezone="America/New_York")
    c1 = compose_session_prefs(profile, locale="en-US", timezone="America/New_York").prefs

    monkeypatch.setattr(launch.time, "time", lambda: 1828785900.0)
    t2 = translate_profile_to_prefs(profile, timezone="America/New_York")
    c2 = compose_session_prefs(profile, locale="en-US", timezone="America/New_York").prefs

    assert int(t1["termsofuse.acceptedDate"]) >= DEC_2026_PRIVACY_NOTICE_CUTOFF_MS
    assert int(c1["termsofuse.acceptedDate"]) >= DEC_2026_PRIVACY_NOTICE_CUTOFF_MS
    assert t1 == t2
    assert c1 == c2


def _read_user_js_value(user_js_path, key):
    prefix = f"user_pref({json.dumps(key)}, "
    for line in user_js_path.read_text(encoding="utf-8").splitlines():
        if line.startswith(prefix) and line.endswith(");"):
            return json.loads(line[len(prefix):-2])
    return None


def test_write_user_js_keeps_baseline_accepted_date_fresh_without_overwriting_overrides(tmp_path, monkeypatch):
    """An un-overridden baseline `termsofuse.acceptedDate` advances at profile-write time
    so releases cannot age out behind future Mozilla date-gated rollouts, while explicit
    caller overrides and minimal pref dicts without the key are left untouched."""
    baseline = _BASELINE["termsofuse.acceptedDate"]

    # Future date (2027-12-14T12:05:00Z): advances to start of UTC hour (2027-12-14T12:00:00Z),
    # staying <= now and >= a same-hour rollout cutoff, without mutating the caller's dict.
    future_hour_s = 1828785600
    monkeypatch.setattr(launch.time, "time", lambda: float(future_hour_s + 300))
    composed = compose_session_prefs(generate_profile(seed=7), locale="en-US", timezone="America/New_York").prefs
    out_future = write_user_js(tmp_path / "future", composed)
    written_future = _read_user_js_value(out_future, "termsofuse.acceptedDate")
    assert written_future == str(future_hour_s * 1000)
    assert composed["termsofuse.acceptedDate"] == baseline

    # Clock behind baseline (e.g. skewed VM clock in 2025): clamps at the declared baseline.
    monkeypatch.setattr(launch.time, "time", lambda: 1735689600.0)
    out_past = write_user_js(tmp_path / "past", composed)
    assert _read_user_js_value(out_past, "termsofuse.acceptedDate") == baseline

    # Explicit caller overrides via extra_prefs are preserved verbatim even in 2027.
    monkeypatch.setattr(launch.time, "time", lambda: float(future_hour_s + 300))
    for custom in ("1756684800000", "0"):
        overridden = compose_session_prefs(
            generate_profile(seed=7),
            locale="en-US",
            timezone="America/New_York",
            extra_prefs={"termsofuse.acceptedDate": custom},
        ).prefs
        out_custom = write_user_js(tmp_path / f"custom-{custom}", overridden)
        assert _read_user_js_value(out_custom, "termsofuse.acceptedDate") == custom

    # Minimal dicts without the key never have it injected.
    out_minimal = write_user_js(tmp_path / "minimal", {"a.pref": 1})
    assert out_minimal.read_bytes() == b'user_pref("a.pref", 1);\n'
