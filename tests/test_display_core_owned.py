"""The core declares whether the display the engine runs on is its own: `zoom.stealth.display.core_owned`.

True exactly when the session runs on the hidden display the core started (`virtual_display=True`), false for a headed session, for true headless and
for the direct launch, which starts no display. It is written on every platform, nothing else in the prefs moves with it, and a caller's `extra_prefs`
cannot override it: the core states a fact here, not a preference.
"""
from __future__ import annotations

import pytest

import invisible_core._geo as _geo
import invisible_core.download as _dl
from invisible_core import get_default_stealth_prefs
from invisible_core._fpforge import generate_profile
from invisible_core._geo import SessionGeo
from invisible_core.launch import build_launch_plan
from invisible_core.prefs import compose_session_prefs

pytestmark = pytest.mark.unit

KEY = "zoom.stealth.display.core_owned"
SEED = 4242
TZ = "America/New_York"


def _compose(**kw):
    return compose_session_prefs(generate_profile(seed=SEED), timezone=TZ, **kw).prefs


@pytest.fixture
def no_network(monkeypatch):
    """What build_launch_plan reaches out for, and nothing else."""
    from invisible_core._locale import decide_session_locale

    monkeypatch.setattr(_dl, "ensure_binary", lambda ver=None: "/fake/firefox")
    monkeypatch.setattr(_geo, "prepare_session_geo",
                        lambda tz, proxy, locale="auto", **_kw: SessionGeo(
                            TZ, "198.51.100.4", locale=decide_session_locale(locale)))


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_true_when_the_core_display_is_used(monkeypatch, platform):
    monkeypatch.setattr("sys.platform", platform)
    assert _compose(virtual_display=True).get(KEY) is True
    helper = get_default_stealth_prefs(SEED, locale="en-US", timezone=TZ, virtual_display=True)
    assert helper.get(KEY) is True


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_false_for_a_headed_session_and_for_true_headless(monkeypatch, platform):
    monkeypatch.setattr("sys.platform", platform)
    assert _compose().get(KEY) is False
    assert _compose(virtual_display=False).get(KEY) is False
    assert get_default_stealth_prefs(SEED, locale="en-US", timezone=TZ).get(KEY) is False


def test_the_direct_launch_starts_no_display_and_writes_false(tmp_path, no_network):
    plan = build_launch_plan(SEED, profile_dir=tmp_path / "p", timezone=TZ, locale="en-US")
    written = (plan.profile_dir / "user.js").read_text(encoding="utf-8")
    assert 'user_pref("%s", false);' % KEY in written


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_no_other_pref_changes_between_true_and_false(monkeypatch, platform):
    monkeypatch.setattr("sys.platform", platform)
    on, off = _compose(virtual_display=True), _compose(virtual_display=False)
    assert on.get(KEY) is True and off.get(KEY) is False
    # Nothing but the declaration differs, on every platform: the whole dicts, key by key. The hidden desktop is made to fit
    # the browser's own sandbox, so no platform table adds prefs for it (no security.sandbox.* key on either side).
    assert {k: v for k, v in on.items() if k != KEY} == {k: v for k, v in off.items() if k != KEY}
    assert not [k for k in on if k.startswith("security.sandbox.")]
    assert not [k for k in off if k.startswith("security.sandbox.")]


@pytest.mark.parametrize("virtual_display", [True, False])
@pytest.mark.parametrize("asked", [True, False, None, "yes"])
def test_an_extra_prefs_value_does_not_override_it(virtual_display, asked):
    prefs = _compose(virtual_display=virtual_display, extra_prefs={KEY: asked})
    assert prefs.get(KEY) is virtual_display
    helper = get_default_stealth_prefs(SEED, locale="en-US", timezone=TZ,
                                       virtual_display=virtual_display, extra_prefs={KEY: asked})
    assert helper.get(KEY) is virtual_display
