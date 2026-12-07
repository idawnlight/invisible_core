"""The core declares how each pref it emits varies across seeds, and every varying pref is held to the declaration.

The declaration is invisible_core/pref_classification.py: a pref that varies across seeds is a member of a dimension, is
derived from one by a function the core holds, or is excluded with its reason. The rule is classification_problems; these
tests run it over the real sample of seeds and, with translate_profile_to_prefs altered, show that each way of breaking
it is red and names the pref.
"""
from __future__ import annotations

import functools
import importlib

import pytest

SMALL = range(300)  # a pref that varies at all varies here; the stale rules need the whole sample


def _pc():
    return importlib.import_module("invisible_core.pref_classification")


@functools.lru_cache(maxsize=None)
def _real_sample():
    pc = _pc()
    return tuple(pc.sample(pc.SAMPLE_SEEDS))


def _alter(monkeypatch, change):
    """translate_profile_to_prefs with ``change(profile, prefs)`` applied to its result: the alteration is a function of
    the seed through the profile."""
    import invisible_core.prefs as prefs

    real = prefs.translate_profile_to_prefs

    def altered(profile, **kwargs):
        out = real(profile, **kwargs)
        change(profile, out)
        return out

    monkeypatch.setattr(prefs, "translate_profile_to_prefs", altered)


def _sample_of_the_real_profiles():
    """The whole sample, translated by translate_profile_to_prefs as it is now (altered or not), from the profiles
    that the real sample generated once."""
    import invisible_core.prefs as prefs

    pc = _pc()
    return [pc.SeedSample(s.seed, s.profile,
                          prefs.translate_profile_to_prefs(s.profile, locale=pc.SAMPLE_LOCALE, timezone=pc.SAMPLE_ZONE))
            for s in _real_sample()]


def test_the_core_declares_how_every_varying_pref_varies():
    pc = _pc()
    for name in ("DIMENSIONS", "DERIVED", "EXCLUDED", "PROFILE_DIMENSIONS", "DIMENSION_PREFIXES", "classify",
                 "classification_problems", "sample", "SAMPLE_SEEDS"):
        assert hasattr(pc, name), name
    assert pc.classification_problems(list(_real_sample())) == []
    # every varying pref has a classification, by name
    varying = {k for k in _real_sample()[0].prefs
               if len({repr(s.prefs.get(k)) for s in _real_sample()}) > 1}
    assert varying, "the sample must show prefs that vary"
    assert [k for k in varying if pc.classify(k) is None] == []


def test_a_varying_pref_that_is_not_classified_is_red_naming_it(monkeypatch):
    pc = _pc()
    name = "zoom.stealth.a_pref_a_later_change_adds"
    _alter(monkeypatch, lambda profile, prefs: prefs.__setitem__(name, profile.screen.width % 3))
    problems = pc.classification_problems(pc.sample(SMALL))
    named = [p for p in problems if p.startswith(name + " varies across seeds")]
    assert len(named) == 1 and "belongs to no dimension" in named[0], problems


def test_a_pref_that_does_not_vary_needs_no_classification(monkeypatch):
    pc = _pc()
    _alter(monkeypatch, lambda profile, prefs: prefs.__setitem__("zoom.stealth.a_constant_pref", 7))
    assert not [p for p in pc.classification_problems(pc.sample(SMALL)) if "a_constant_pref" in p]


def test_a_derived_pref_with_two_values_for_one_dimension_value_is_red(monkeypatch):
    pc = _pc()
    pref = "zoom.stealth.screen.maximized_ui"

    def two_values_per_panel(profile, prefs):
        # the same panel (width, height, work area, scale), a different bar for the seeds whose gpu differs
        prefs[pref] += 1 if profile.gpu.device and len(profile.gpu.device) % 2 else 0

    _alter(monkeypatch, two_values_per_panel)
    problems = pc.classification_problems(pc.sample(SMALL))
    assert [p for p in problems
            if p.startswith("the derived pref %s is not a function of the dimension screen_panel" % pref)], problems


def test_a_derived_pref_that_is_not_the_cores_own_derivation_is_red(monkeypatch):
    pc = _pc()
    pref = "zoom.stealth.screen.maximized_ui"
    _alter(monkeypatch, lambda profile, prefs: prefs.__setitem__(pref, prefs[pref] + 1))
    problems = pc.classification_problems(pc.sample(SMALL))
    assert [p for p in problems if p.startswith("the derived pref %s of seed" % pref)
            and "the core's own derivation gives" in p], problems


@pytest.mark.parametrize("pref", [
    "zoom.stealth.media.enumeration_ms",   # excluded
    "zoom.stealth.screen.maximized_ui",    # derived
    "zoom.stealth.hw_concurrency",         # a member of a dimension
])
def test_a_classified_pref_that_no_longer_varies_is_red(monkeypatch, pref):
    pc = _pc()
    _alter(monkeypatch, lambda profile, prefs: prefs.__setitem__(pref, 1))
    problems = pc.classification_problems(_sample_of_the_real_profiles())
    assert [p for p in problems if p.startswith(pref + " ") and "no longer varies" in p], problems


def test_the_webgl_prefs_are_a_function_of_the_renderer(monkeypatch):
    pc = _pc()
    name = "zoom.stealth.webgl.vendor"
    _alter(monkeypatch, lambda profile, prefs: prefs.__setitem__(name, "%s/%d" % (prefs[name], prefs["zoom.stealth.hw_concurrency"] % 2)))
    problems = pc.classification_problems(pc.sample(SMALL))
    assert [p for p in problems if p.startswith("the prefs under zoom.stealth.webgl. are not a function of the dimension "
                                                "webgl_renderer") and name in p], problems


def test_the_declaration_is_consistent():
    pc = _pc()
    assert not set(pc.DERIVED) & {k for keys in pc.DIMENSIONS.values() for k in keys}
    assert not set(pc.EXCLUDED) & (set(pc.DERIVED) | {k for keys in pc.DIMENSIONS.values() for k in keys})
    assert not set(pc.DIMENSIONS) & set(pc.PROFILE_DIMENSIONS)
    assert all(d.dimension in pc.DIMENSIONS or d.dimension in pc.PROFILE_DIMENSIONS for d in pc.DERIVED.values())
    assert set(pc.DIMENSION_PREFIXES) <= set(pc.DIMENSIONS)
    assert all(pc.EXCLUDED[k] for k in pc.EXCLUDED) and all(d.reason for d in pc.DERIVED.values())
    assert pc.classify("zoom.stealth.webgl.int_params").dimensions == ("webgl_renderer",)
    assert pc.classify("layout.css.devPixelsPerPx").dimensions == ("screen_panel", "dpr")
    assert pc.classify("zoom.stealth.not_a_pref") is None
