"""page-09: the BFCache stays enabled.

Back and forward navigation must behave as in a user's browser, so no pref the
core emits turns the BFCache off. The switches, as Firefox reads them:

  * `browser.sessionhistory.max_total_viewers` = 0 keeps no page in the cache;
  * any pref naming `bfcache` (for example `fission.bfcacheInParent`) set to a
    false value.

Every emitted pref is scanned for those, in every shape of session the public
composition builds. The negative controls are prefs dicts that do turn it off,
and the composition itself with the baseline made to turn it off.
"""
from __future__ import annotations

import pytest

from invisible_core import prefs as prefs_module
from invisible_core._fpforge import generate_profile
from invisible_core.prefs import compose_session_prefs

pytestmark = pytest.mark.unit

VIEWERS = "browser.sessionhistory.max_total_viewers"
SEEDS = (1, 2, 3, 42, 777, 123456)
SHAPES = (
    {},
    {"virtual_display": True},
    {"humanize": True, "survive_hard_kill": True},
    {"proxy": {"server": "socks5://198.51.100.9:1080", "username": "u", "password": "p"}},
)
_OFF = (False, 0, "0", "false", "False", "")


def emitted(seed: int, **kw) -> dict:
    return dict(compose_session_prefs(
        generate_profile(seed), locale="en-US", timezone="America/New_York", **kw).prefs)


def switches_off(prefs: dict) -> list[str]:
    """The prefs in `prefs` that turn the BFCache off, one line each."""
    out = []
    if VIEWERS in prefs and prefs[VIEWERS] in (0, "0", False):
        out.append(f"{VIEWERS} = {prefs[VIEWERS]!r} keeps no page in the BFCache. "
                   f"Remove it from prefs.py; back and forward must behave as for a user.")
    for key, value in prefs.items():
        if "bfcache" in key.lower() and (value in _OFF or value is None):
            out.append(f"{key} = {value!r} turns the BFCache off. Remove it from "
                       f"prefs.py; back and forward must behave as for a user.")
    return out


@pytest.mark.parametrize("flags", SHAPES, ids=lambda f: ",".join(f) or "plain")
@pytest.mark.parametrize("seed", SEEDS)
def test_no_emitted_pref_turns_the_bfcache_off(seed, flags):
    assert switches_off(emitted(seed, **flags)) == []


def test_the_scan_sees_a_zero_viewer_count():
    assert len(switches_off({VIEWERS: 0})) == 1


@pytest.mark.parametrize("key", ["fission.bfcacheInParent", "browser.bfcache.enabled"])
@pytest.mark.parametrize("value", [False, 0, "false"])
def test_the_scan_sees_a_bfcache_pref_set_off(key, value):
    assert len(switches_off({key: value})) == 1


def test_the_scan_leaves_a_cache_that_is_on_alone():
    assert switches_off({VIEWERS: 8, "fission.bfcacheInParent": True}) == []


def test_the_composition_goes_red_when_the_baseline_zeroes_the_viewers(monkeypatch):
    monkeypatch.setitem(prefs_module._BASELINE, VIEWERS, 0)
    assert len(switches_off(emitted(1))) == 1


def test_the_composition_goes_red_when_the_baseline_turns_off_the_parent_cache(monkeypatch):
    monkeypatch.setitem(prefs_module._BASELINE, "fission.bfcacheInParent", False)
    assert len(switches_off(emitted(1))) == 1
