"""`invisible_libraries` tells the engine whether to use the libraries this project rebuilt.

The core declares it, always, as the one pref `zoom.stealth.libraries.enabled`: true by default, false when the caller says False, and a value that is not
a bool is refused where the launch is asked for. Nothing else in the prefs moves with it. In this release nothing a page reads depends on the pref: the engine
reads it and only the engine's own gtest depends on it.
"""
from __future__ import annotations

import inspect

import pytest

import invisible_core._geo as _geo
import invisible_core.download as _dl
from invisible_core import get_default_stealth_prefs
from invisible_core._fpforge import generate_profile
from invisible_core._geo import SessionGeo
from invisible_core.launch import build_launch_plan
from invisible_core.prefs import compose_session_prefs

pytestmark = pytest.mark.unit

KEY = "zoom.stealth.libraries.enabled"
SEED = 4242
TZ = "America/New_York"


def _compose(**kw):
    return compose_session_prefs(generate_profile(seed=SEED), timezone=TZ, **kw).prefs


def _asks_for_the_option(function):
    assert "invisible_libraries" in inspect.signature(function).parameters, (
        "%s has no `invisible_libraries` option" % function.__name__)


@pytest.fixture
def no_network(monkeypatch):
    """What build_launch_plan reaches out for, and nothing else."""
    from invisible_core._locale import decide_session_locale

    monkeypatch.setattr(_dl, "ensure_binary", lambda ver=None: "/fake/firefox")
    monkeypatch.setattr(_geo, "prepare_session_geo",
                        lambda tz, proxy, locale="auto", **_kw: SessionGeo(
                            TZ, "198.51.100.4", locale=decide_session_locale(locale)))


def test_by_default_the_core_declares_the_libraries_on():
    assert _compose()[KEY] is True


def test_asked_for_false_the_core_declares_them_off():
    _asks_for_the_option(compose_session_prefs)
    assert _compose(invisible_libraries=False)[KEY] is False
    assert _compose(invisible_libraries=True)[KEY] is True


def test_the_option_changes_that_pref_and_nothing_else():
    _asks_for_the_option(compose_session_prefs)
    on, off = _compose(), _compose(invisible_libraries=False)
    assert on[KEY] is True and off[KEY] is False
    assert {k: v for k, v in on.items() if k != KEY} == {k: v for k, v in off.items() if k != KEY}


@pytest.mark.parametrize("asked", [0, 1, "false", "", None, 1.0, [True]])
def test_a_value_that_is_not_a_bool_is_refused_naming_the_option(asked):
    with pytest.raises(TypeError, match="invisible_libraries must be a bool"):
        _compose(invisible_libraries=asked)


def test_the_public_helper_and_the_direct_launch_take_the_option(tmp_path, no_network):
    _asks_for_the_option(get_default_stealth_prefs)
    _asks_for_the_option(build_launch_plan)
    helper = get_default_stealth_prefs(SEED, locale="en-US", timezone=TZ)
    assert helper[KEY] is True
    assert get_default_stealth_prefs(SEED, locale="en-US", timezone=TZ, invisible_libraries=False)[KEY] is False
    plan = build_launch_plan(SEED, profile_dir=tmp_path / "off", timezone=TZ, locale="en-US", invisible_libraries=False)
    written = (plan.profile_dir / "user.js").read_text(encoding="utf-8")
    assert 'user_pref("%s", false);' % KEY in written


@pytest.mark.parametrize("entry", ["helper", "direct"])
def test_both_launch_entries_refuse_a_non_bool_before_any_resolution(entry, tmp_path, monkeypatch):
    """The refusal comes before the engine and the geo are asked for: a wrong type costs no download and no network call."""
    def asked(*_a, **_kw):
        raise AssertionError("resolved before the option was checked")

    monkeypatch.setattr(_dl, "ensure_binary", asked)
    monkeypatch.setattr(_geo, "prepare_session_geo", asked)
    import invisible_core.config as _config
    monkeypatch.setattr(_config, "prepare_session_geo", asked)
    with pytest.raises(TypeError, match="invisible_libraries must be a bool"):
        if entry == "helper":
            get_default_stealth_prefs(SEED, locale="en-US", timezone=TZ, invisible_libraries="yes")
        else:
            build_launch_plan(SEED, profile_dir=tmp_path / "p", timezone=TZ, locale="en-US", invisible_libraries="yes")
