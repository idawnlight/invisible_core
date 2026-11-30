"""page-08: every session declares the shader language `essl`.

`zoom.stealth.webgl.shader_output_language` is the one pref that decides which
language `getTranslatedShaderSource` shows a page. ANGLE never emits desktop
GLSL, so a page that read `#version 450` from a browser whose renderer says
ANGLE would see a contradiction inside one page. The pref is a fact of every
Windows machine, so it is declared in the baseline and never depends on the
seed, the host or the persona.

The prefs are the ones the core emits, built by the public composition
(`compose_session_prefs`), not a copy of it. The negative controls change the
state the composition reads and prove the check goes red, then put it back.
"""
from __future__ import annotations

import pytest

from invisible_core import prefs as prefs_module
from invisible_core._fpforge import generate_profile
from invisible_core.prefs import compose_session_prefs

pytestmark = pytest.mark.unit

KEY = "zoom.stealth.webgl.shader_output_language"
VALUE = "essl"
SEEDS = (1, 2, 3, 42, 777, 123456)


def emitted(seed: int, **kw) -> dict:
    return dict(compose_session_prefs(
        generate_profile(seed), locale="en-US", timezone="America/New_York", **kw).prefs)


def violations(prefs: dict) -> list[str]:
    """What is wrong with the shader language in `prefs`, one line each."""
    if KEY not in prefs:
        return [f"{KEY} is not emitted. Declare it in _BASELINE of prefs.py as {VALUE!r}."]
    if prefs[KEY] != VALUE or type(prefs[KEY]) is not str:
        return [f"{KEY} is {prefs[KEY]!r}, expected the string {VALUE!r}. Fix it in "
                f"_BASELINE of prefs.py; a page must never be shown desktop GLSL."]
    return []


@pytest.mark.parametrize("seed", SEEDS)
def test_every_session_declares_the_shader_language_essl(seed):
    assert violations(emitted(seed)) == []


@pytest.mark.parametrize("flags", [
    {"virtual_display": True},
    {"humanize": True, "survive_hard_kill": True},
    {"preload_newtab": False},
], ids=lambda f: ",".join(f))
def test_no_layer_above_the_fingerprint_changes_it(flags):
    assert violations(emitted(7, **flags)) == []


def test_a_prefs_dict_without_the_key_is_red():
    prefs = emitted(1)
    del prefs[KEY]
    assert len(violations(prefs)) == 1 and "not emitted" in violations(prefs)[0]


@pytest.mark.parametrize("wrong", ["glsl", "", "ESSL", True, None])
def test_a_prefs_dict_with_another_value_is_red(wrong):
    prefs = emitted(1)
    prefs[KEY] = wrong
    assert len(violations(prefs)) == 1 and "expected the string 'essl'" in violations(prefs)[0]


def test_the_composition_goes_red_when_the_baseline_loses_the_declaration(monkeypatch):
    monkeypatch.delitem(prefs_module._BASELINE, KEY)
    assert "not emitted" in " ".join(violations(emitted(1)))


def test_the_composition_goes_red_when_the_baseline_declares_another_language(monkeypatch):
    monkeypatch.setitem(prefs_module._BASELINE, KEY, "glsl")
    assert "expected the string 'essl'" in " ".join(violations(emitted(1)))
