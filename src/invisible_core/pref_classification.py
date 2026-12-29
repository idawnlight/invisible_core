"""How each pref that ``translate_profile_to_prefs`` emits varies across seeds.

A page reads only what the prefs make it read, so the values a seed can make a page see are the values of the prefs
that VARY across seeds. This module is the one declaration of which prefs those are and how each varies. Every pref
that differs between two seeds is exactly one of:

  * a member of a DIMENSION: a named group of prefs that are read together (the renderer, the screen panel, the audio
    chain...). A dimension's value for a seed is the joint value of its prefs, and the values some seed produces are
    the persona space of that dimension. A pref may belong to more than one dimension (the scale is in the panel and
    in the window chrome). Every pref under a ``DIMENSION_PREFIXES`` prefix belongs to that dimension too, and the
    group must be a function of the dimension's own prefs (every ``zoom.stealth.webgl.*`` pref per renderer);
  * DERIVED from a dimension: a function of it that the core computes itself (``Derivation.value``, the code that
    fills the pref, never a copy of a table). It takes exactly one value per value of its dimension and is no
    part of the dimension's value;
  * EXCLUDED, with its reason: a pref whose values are too many to visit, no class of seeds to cover.

``PROFILE_DIMENSIONS`` are dimensions that are not prefs: a value of the profile that the prefs show only in part.

``classification_problems`` holds the rule and ``tests/test_pref_classification.py`` runs it over ``SAMPLE_SEEDS``:

  * a pref that varies and is classified nowhere is a problem, named, so a pref a later change adds cannot vary
    unclassified;
  * a derived pref takes one value per value of its dimension, and the value is the one the core's own function gives;
  * a classified pref that does not vary in the sample, an excluded one, a derived one or a member of a dimension, is a
    problem too: the entry no longer describes the core.

``SAMPLE_SEEDS`` is the first 2000 seeds. Every value of every dimension that seeds 0..99999 produce is reached within
the first 475 seeds (the last one, a value of the cores dimension, at seed 474; every other dimension by seed 193), so
the sample holds the whole space four times over and costs about three seconds. A client that wants more scans more seeds
with the same declaration and the same rule.

Usage::

    from invisible_core.pref_classification import SAMPLE_SEEDS, classification_problems, classify, sample

    assert classification_problems(sample(SAMPLE_SEEDS)) == []
    classify("zoom.stealth.hw_concurrency")   # Classification(kind="dimension", dimensions=("cores",), reason="")
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import prefs as _prefs
from ._fpforge.profile import Profile, generate_profile
from .constants import declared_maximized_ui

__all__ = [
    "DERIVED", "DIMENSIONS", "DIMENSION_PREFIXES", "EXCLUDED", "PROFILE_DIMENSIONS", "SAMPLE_LOCALE", "SAMPLE_SEEDS",
    "SAMPLE_ZONE", "Classification", "Derivation", "ProfileDimension", "SeedSample", "classification_problems",
    "classify", "dimension_key", "sample",
]

P = "zoom.stealth."


class Derivation(NamedTuple):
    """A pref that is a function of a dimension: ``value(profile)`` is the core's own computation of the pref."""

    dimension: str
    value: Callable[[Profile], Any]
    reason: str


class ProfileDimension(NamedTuple):
    """A dimension that is a value of the profile: ``value(profile)`` is a string, the label of the persona's part."""

    value: Callable[[Profile], str]
    reason: str


class Classification(NamedTuple):
    """``kind`` is "dimension", "derived" or "excluded"; ``dimensions`` the dimensions a pref is in (a derived pref: the
    one it is a function of; an excluded one: none); ``reason`` the reason of a derived or excluded pref."""

    kind: str
    dimensions: Tuple[str, ...]
    reason: str


class SeedSample(NamedTuple):
    """One seed, the profile it generates and the prefs of that profile."""

    seed: int
    profile: Profile
    prefs: Dict[str, Any]


#: dimension -> the prefs that are read together.
DIMENSIONS: Mapping[str, Tuple[str, ...]] = {
    "webgl_renderer": (P + "webgl.renderer",),
    "gfx_feature_status": (P + "gfx.feature_status",),
    "screen_panel": (P + "screen.width", P + "screen.height", P + "screen.avail_device_width",
                     P + "screen.avail_device_height", "layout.css.devPixelsPerPx"),
    "dpr": ("layout.css.devPixelsPerPx", P + "screen.frame_border", P + "screen.popup_ui",
            P + "screen.popup_client_top"),
    "cores": (P + "hw_concurrency",),
    "audio": (P + "audio.sample_rate", P + "audio.output_latency_ms",
              P + "audio.output_latency_frames", P + "audio.max_channel_count"),
    "codecs": ("media.av1.enabled", "media.encoder.webm.enabled", "media.mp4.enabled", "media.webm.enabled",
               P + "media.decode_support"),
    "dark_theme": ("ui.systemUsesDarkTheme", "layout.css.prefers-color-scheme.content-override"),
    "render_noise": (P + "fpp.hw_seed",),
    "windows_version": (P + "os.windows_version",),
}

#: dimension -> a prefix: every pref under it is a function of the dimension's own prefs, checked as one group.
DIMENSION_PREFIXES: Mapping[str, str] = {
    "webgl_renderer": P + "webgl.",
}

#: Dimensions that are not prefs: the label of the device the persona declares. The prefs carry only its blocklist
#: outcome (the ``gfx_feature_status`` dimension), which has fewer values than there are devices.
PROFILE_DIMENSIONS: Mapping[str, ProfileDimension] = {
    "gfx_device": ProfileDimension(
        lambda profile: profile.gpu.device or "<none>",
        "the device the persona declares; the prefs show only its blocklist outcome"),
}

#: Prefs that vary and are covered by no dimension, with the reason.
EXCLUDED: Mapping[str, str] = {
    P + "media.enumeration_ms": (
        "the time of the first enumerateDevices(): a draw from its own stream, hundreds of values, "
        "no class of seeds to cover"),
}

#: Prefs that are a function of a dimension. The window's maximized bar is of the panel because the core declares it
#: from the work area's height as well as from the scale (``declared_maximized_ui``: compact when the work area is short
#: in CSS pixels).
DERIVED: Mapping[str, Derivation] = {
    P + "screen.maximized_ui": Derivation(
        "screen_panel",
        lambda profile: declared_maximized_ui(profile.screen.frame, profile.screen.css_avail_height),
        "the bar of a maximized window follows the scale and the height of the work area, both of the panel"),
    P + "screen.device_width": Derivation(
        "screen_panel",
        lambda profile: profile.screen.device_width,
        "the width of the whole panel in device pixels: the panel's own width"),
    P + "screen.device_height": Derivation(
        "screen_panel",
        lambda profile: profile.screen.device_height,
        "the height of the whole panel in device pixels, the work area and the taskbar: the panel's own height"),
    P + "media.decoding_info": Derivation(
        "gfx_device",
        lambda profile: _prefs.decoding_info_for_profile(profile),
        "AV1 hardware-decode powerEfficient follows the persona's real GPU device"),
}

#: The locale and the zone are not seed dimensions (they come from the exit), so a sample uses one value of each.
SAMPLE_LOCALE = "en-US"
SAMPLE_ZONE = "America/New_York"
#: The seeds a coverage check scans; see the module documentation for the choice.
SAMPLE_SEEDS = range(2000)

_ABSENT = "<absent>"


def classify(pref: str) -> Optional[Classification]:
    """How ``pref`` is classified, or None when it is in no dimension, not derived and not excluded. A pref under a
    ``DIMENSION_PREFIXES`` prefix is a member of its dimension."""
    if pref in DERIVED:
        return Classification("derived", (DERIVED[pref].dimension,), DERIVED[pref].reason)
    if pref in EXCLUDED:
        return Classification("excluded", (), EXCLUDED[pref])
    dims = tuple(d for d, keys in DIMENSIONS.items() if pref in keys)
    dims += tuple(d for d, prefix in DIMENSION_PREFIXES.items() if pref.startswith(prefix) and d not in dims)
    return Classification("dimension", dims, "") if dims else None


def sample(seeds: Iterable[int] = SAMPLE_SEEDS, *, locale: str = SAMPLE_LOCALE, timezone: str = SAMPLE_ZONE
           ) -> List[SeedSample]:
    """The profile and the prefs of each seed. The prefs come from ``translate_profile_to_prefs`` as the module
    holds it at the call."""
    out = []
    for seed in seeds:
        profile = generate_profile(seed)
        out.append(SeedSample(seed, profile, _prefs.translate_profile_to_prefs(profile, locale=locale,
                                                                               timezone=timezone)))
    return out


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def dimension_key(dimension: str, profile: Profile, prefs: Mapping[str, Any]) -> str:
    """The value of ``dimension`` for one seed: the joint value of its prefs (JSON, ``<absent>`` for a pref the seed
    does not emit), or the value of the profile for a profile dimension."""
    if dimension in PROFILE_DIMENSIONS:
        return PROFILE_DIMENSIONS[dimension].value(profile)
    return "|".join(_json(prefs.get(k, _ABSENT)) for k in DIMENSIONS[dimension])


def _values(samples: Sequence[SeedSample], pref: str) -> Dict[str, int]:
    """{value as JSON: the first seed that has it}; ``<absent>`` stands for a seed without the pref."""
    seen: Dict[str, int] = {}
    for s in samples:
        seen.setdefault(_json(s.prefs[pref]) if pref in s.prefs else _ABSENT, s.seed)
    return seen


def classification_problems(samples: Sequence[SeedSample]) -> List[str]:
    """The ways the samples break the classification, as lines (empty when it holds)."""
    problems: List[str] = []
    prefs_seen = sorted({k for s in samples for k in s.prefs})
    values = {k: _values(samples, k) for k in prefs_seen}
    varying = {k for k, v in values.items() if len(v) > 1}

    for pref in sorted(varying):
        if classify(pref) is None:
            shown = ", ".join("%s (seed %d)" % (v[:40], seed) for v, seed in list(values[pref].items())[:3])
            problems.append(
                "%s varies across seeds (%s) and belongs to no dimension, is not derived and is not excluded: "
                "classify it in DIMENSIONS, DERIVED or EXCLUDED of invisible_core/pref_classification.py" % (pref, shown))

    for dim in PROFILE_DIMENSIONS:
        if len({dimension_key(dim, s.profile, s.prefs) for s in samples}) < 2:
            problems.append("the profile dimension %s no longer varies across the sample: remove it" % dim)
    for dim, keys in DIMENSIONS.items():
        for pref in keys:
            if pref not in varying:
                problems.append("%s of the dimension %s no longer varies across the sample: remove it from the dimension"
                                % (pref, dim))
    for pref in EXCLUDED:
        if pref not in varying:
            problems.append("%s is excluded and no longer varies across the sample: remove it from EXCLUDED" % pref)

    for pref, derivation in DERIVED.items():
        dim = derivation.dimension
        if dim not in DIMENSIONS and dim not in PROFILE_DIMENSIONS:
            problems.append("the derived pref %s names the dimension %s, which does not exist" % (pref, dim))
            continue
        if pref not in varying:
            problems.append("%s is derived and no longer varies across the sample: remove it from DERIVED" % pref)
        first: Dict[str, Tuple[str, int]] = {}
        for s in samples:
            value = _json(s.prefs[pref]) if pref in s.prefs else _ABSENT
            key = dimension_key(dim, s.profile, s.prefs)
            seen = first.setdefault(key, (value, s.seed))
            if seen[0] != value:
                problems.append(
                    "the derived pref %s is not a function of the dimension %s (seed %d: %s, seed %d: %s, both with "
                    "%s): it belongs to a wider dimension" % (pref, dim, seen[1], seen[0], s.seed, value, key))
                break
        for s in samples:
            if pref in s.prefs and s.prefs[pref] != derivation.value(s.profile):
                problems.append("the derived pref %s of seed %d is %r and the core's own derivation gives %r"
                                % (pref, s.seed, s.prefs[pref], derivation.value(s.profile)))
                break

    for dim, prefix in DIMENSION_PREFIXES.items():
        first = {}
        for s in samples:
            group = _json({k: v for k, v in s.prefs.items() if k.startswith(prefix)})
            key = dimension_key(dim, s.profile, s.prefs)
            seen = first.setdefault(key, (group, s.seed))
            if seen[0] != group:
                differing = sorted(k for k in s.prefs if k.startswith(prefix)
                                   and json.loads(seen[0]).get(k, _ABSENT) != s.prefs[k])
                problems.append(
                    "the prefs under %s are not a function of the dimension %s (seed %d and seed %d, both with %s, "
                    "differ in %s): split the dimension" % (prefix, dim, seen[1], s.seed, key, differing))
                break
    return problems
