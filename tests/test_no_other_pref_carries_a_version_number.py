"""page-01: no other pref carries a version number.

The version a page can read comes from the seal, through the User-Agent. A
second pref carrying a version is a second copy that moves on its own, and a
browser that declares one version and shows another is the most serious
mismatch there is. So the prefs the core emits are scanned for values that look
like a version (`<digits>.<digits>`), and every one that is found must be on
`ALLOWED`, with its reason. Nothing else may.

The prefs are the ones the core emits, built by `compose_session_prefs`, for a
spread of seeds. The negative controls add a version-looking value to a copy,
and make the composition emit one.
"""
from __future__ import annotations

import re

import pytest

from invisible_core import prefs as prefs_module
from invisible_core._fpforge import generate_profile
from invisible_core.prefs import compose_session_prefs

pytestmark = pytest.mark.unit

_VERSIONISH = re.compile(r"\d+\.\d+")

#: Prefs whose value looks like a version and is not a second copy of one, each
#: with the reason. A new row is a decision, made here, with page-01.
ALLOWED = {
    "general.useragent.override":
        "the declared version itself, derived from the seal (FIREFOX_UPSTREAM_VERSION): "
        "the one place a page reads it",
    "general.appversion.override":
        "'5.0 (Windows)': the fixed compatibility token every Firefox reports, not the "
        "engine version",
    "general.oscpu.override":
        "'Windows NT 10.0': the Windows version the persona claims, not the engine's",
    "layout.css.devPixelsPerPx":
        "a scale ratio such as '1.25', not a version",
    "network.trr.bootstrapAddr":
        "an IPv4 address, the bootstrap of the declared DNS provider",
    "stealthfox.humanize.maxTime":
        "a duration in seconds (the humanize cap, for example '1.5')",
    "zoom.stealth.fonts.manifest":
        "the font table text: metric numbers and the format revision of its own header",
    "zoom.stealth.os.windows_version":
        "the seed-derived Windows NT build string ('10.0.<build>.<ubr>') the persona claims, not the engine version",
}
SEEDS = tuple(range(1, 31)) + (777, 123456, 2_000_000_001)


def emitted(seed: int, **kw) -> dict:
    return dict(compose_session_prefs(
        generate_profile(seed), locale="en-US", timezone="America/New_York", **kw).prefs)


def version_like(prefs: dict) -> dict:
    """`{name: value}` of every pref whose value looks like a version."""
    return {k: v for k, v in prefs.items()
            if isinstance(v, (str, float)) and _VERSIONISH.search(str(v))}


def unexplained(prefs: dict) -> list[str]:
    return [f"{name} = {str(value)[:60]!r} looks like a version number and is not on "
            f"ALLOWED. The version a page reads comes from the seal; remove the pref, "
            f"or add it to ALLOWED of this file with the reason it is not one."
            for name, value in sorted(version_like(prefs).items())
            if name not in ALLOWED]


@pytest.mark.parametrize("flags", [{}, {"humanize": True, "survive_hard_kill": True},
                                   {"virtual_display": True}],
                         ids=lambda f: ",".join(f) or "plain")
def test_no_pref_outside_the_allowed_ones_looks_like_a_version(flags):
    for seed in SEEDS:
        assert unexplained(emitted(seed, **flags)) == [], f"seed {seed}"


def test_every_allowed_row_is_still_in_use():
    """A row nothing needs any more hides the next pref that would fit it."""
    used = set()
    for seed in SEEDS:
        used |= set(version_like(emitted(seed, humanize=True)))
    assert set(ALLOWED) <= used, f"ALLOWED rows no seed emits: {sorted(set(ALLOWED) - used)}"


def test_every_allowed_row_has_a_reason():
    assert all(len(reason) > 20 for reason in ALLOWED.values())


@pytest.mark.parametrize("value", ["150.0", "Firefox/159.0", "v1.2", 1.5])
def test_a_new_pref_carrying_a_version_is_red(value):
    prefs = emitted(1)
    prefs["browser.something.version"] = value
    assert [m.split(" =")[0] for m in unexplained(prefs)] == ["browser.something.version"]


def test_a_version_in_an_allowed_pref_is_not_flagged_but_one_elsewhere_is():
    prefs = emitted(1)
    assert unexplained(prefs) == []
    prefs["general.useragent.override"] = "Mozilla/5.0 rv:159.0"
    assert unexplained(prefs) == []
    prefs["general.useragent.extra"] = "Gecko/159.0"
    assert len(unexplained(prefs)) == 1


def test_the_composition_goes_red_when_the_baseline_carries_a_version(monkeypatch):
    monkeypatch.setitem(prefs_module._BASELINE, "app.update.lastVersion", "159.0")
    assert [m.split(" =")[0] for m in unexplained(emitted(1))] == ["app.update.lastVersion"]
