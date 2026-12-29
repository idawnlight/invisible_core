"""Direct-launch helpers shared by the Playwright wrapper and the profile
manager: write a user.js from a prefs dict, and build the subprocess env the
patched binary reads at startup. No Playwright, no Qt."""
from __future__ import annotations

import json
import hashlib
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import _engine_env
from . import environment
from ._headless import DESKTOP_ENV
from ._paths import validate_profile_dir
from ._webrtc_network import network_to_declare

_TOU_ACCEPTED_DATE_KEY = "termsofuse.acceptedDate"
_TOU_REFRESH_BUCKET_S = 3600


def _fresh_tou_accepted_date(value: Any) -> Any:
    """Keep the core's baseline Terms-of-Use acceptance date fresh at launch.

    Mozilla's live Nimbus privacy-notice rollouts gate an animated 40 px infobar
    on ``termsofuse.acceptedDate < <cutoff_ms>`` (for example
    ``updated-privacy-notice-notification-dec-2026`` at ``1797249600000``).
    Pure pref composition stays 100% deterministic by emitting the static
    baseline value; when writing ``user.js``, if the pref still holds that exact
    baseline string (not overridden by caller ``extra_prefs``), advance it to at
    least the start of the current UTC hour so profiles never age out behind
    future date-gated rollouts while sequential writes stay byte-identical.
    """
    from .prefs import _BASELINE

    declared = _BASELINE.get(_TOU_ACCEPTED_DATE_KEY)
    if not (isinstance(value, str) and isinstance(declared, str) and value == declared):
        return value
    hour_ms = (int(time.time()) // _TOU_REFRESH_BUCKET_S) * _TOU_REFRESH_BUCKET_S * 1000
    return str(max(int(declared), hour_ms))


def _pref_literal(name: str, v: Any) -> str:
    """Serialize a pref value the way Firefox's prefs parser accepts it.

    Firefox prefs are int / bool / string only - there is no float pref type;
    a fractional value (e.g. device-pixel-ratio) is stored as a STRING and the
    float pref parses it back. ``json.dumps`` would emit a bare ``1.25``, which
    Firefox rejects with ``prefs parse error: unexpected character`` and which
    invalidates every ``user_pref`` line after it. That is not hypothetical:
    ``ui.textScaleFactor`` written as a number once killed the browser on the
    second context, and the failure looked nothing like a prefs problem.

    ⛔ ANY OTHER TYPE IS REFUSED HERE, not written. ``None`` or a list came out
    as ``null`` / ``[...]``, the same parse error, and the Juggler client's own
    writer turned them into the string ``"None"`` instead - a pref that exists
    with a value nobody asked for. Neither occurs in what the core composes
    (bool, int and str over 300 seeds, measured when the writers became one);
    a caller's pref of another type is a mistake to say, at its birth.
    """
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, (float, str)):
        return json.dumps(str(v))
    raise TypeError("pref %r is a %s; Firefox prefs are bool, int or string "
                    "(a fraction is written as a string)" % (name, type(v).__name__))


def write_user_js(profile_dir: "str | os.PathLike[str]", prefs: Dict[str, Any], *, engine: "Optional[str | os.PathLike[str]]" = None,
                  engine_argv: Optional[Sequence[str]] = None) -> Path:
    """Write ``prefs`` as ``user_pref(...)`` lines into ``<profile_dir>/user.js``.

    Creates ``profile_dir`` if missing; overwrites any existing ``user.js``.

    ⛔ THE ONE WRITER, since 38.34.0. The Juggler client carried its own
    (`_write_user_js`), which every wrapper's launch went through, while this
    one served the direct launch: they agreed on the lines and differed on the
    bytes, because this one wrote in text mode and Windows turned every newline
    into CRLF. They became one when the client moved here (decision D85).

    ⛔ THE PREFS ARE WRITTEN, NOT SENT, and BEFORE the browser starts. Our fork
    removed prefs from the protocol - `Browser.enable` does not accept them -
    because a browser configured on the second launch was wrong on the first.
    The Python path once threw `firefoxUserPrefs` away and started Firefox on
    an empty profile: everything worked, every test was green, and every
    stealth declaration was absent. A closed shadow root made it visible, since
    the patch that reaches inside one is gated on a pref.

    ⛔ INSERTION ORDER, NO HEADER, LF ONLY, and the reason is one: the file has
    to match what Playwright's driver writes BYTE FOR BYTE (its `defaultArgs`
    uses `Object.keys()` and writes no comment), and the wrapper's
    `tests/gates/prefs_byte_parity.py` is the judge. Sorting produces a file
    that is equally correct and not identical, which that gate caught on its
    first real run. Bytes, not text: a text-mode write on Windows translates
    every newline, and a prefs file is read by the browser, not by git.
    """
    d = validate_profile_dir(profile_dir)
    d.mkdir(parents=True, exist_ok=True)
    out = d / "user.js"
    lines = [
        f"user_pref({json.dumps(k)}, {_pref_literal(k, _fresh_tou_accepted_date(v) if k == _TOU_ACCEPTED_DATE_KEY else v)});"
        for k, v in prefs.items()
        if not k.startswith("invisible.server.")
    ]
    out.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    # ⛔ THE SECURITY STATE (the intermediates, OneCRL and the CRLite filters a retail Firefox has in `cert_storage` from its first second) IS PLACED HERE, AND ONLY
    # HERE: this is the one writer, so every launch of the core and of the wrapper passes through it exactly once, and the directory has one author. It is COPIED
    # into the profile (`<profile>/security_state/`, generated once by the engine and kept in the cache), never linked: the engine rewrites those files in place, and a
    # link would write into the cache and into every other profile. NO PREF carries it: the engine finds the directory where cert_storage always looks. A warm cache
    # is answered with no request and no thread, whatever its age (a newer state is looked for only by `fetch`, `_security_state.update_security_state`); a cold
    # cache, or an engine the cache has no generation for, generates in line; with nothing to copy and no network there is NO directory, one warning is said once, and
    # the browser starts like a retail one with a new profile (`_security_state.place_security_state`). `engine` is the binary this launch will run, when the caller
    # chose it; `engine_argv` is its launch line without the profile (None: the invisible one, `[engine, -headless, -no-remote]`).
    from ._security_state import place_security_state

    place_security_state(d, engine=engine, engine_argv=engine_argv)
    return out


def build_launch_env(
    prefs: Dict[str, Any],
    *,
    #: The host network to DECLARE (`_webrtc_network.network_to_declare`); every
    #: session declares it, with or without a proxy. None only for a caller that builds
    #: an environment by hand.
    #: A value already in base_env wins.
    network_declared: Optional[str] = None,
    manifest_path: "Optional[str | os.PathLike[str]]" = None,
    base_env: Optional[Dict[str, str]] = None,
    #: What the session's hidden surface wants in the browser's environment
    #: (`make_virtual_display().launch_env()`), or nothing. A value of `None`
    #: names a variable the browser must NOT carry (the Wayland ones an Xvfb
    #: session drops). Applied LAST and over a cleared slot: the surface is a
    #: fact of THIS session, and a headed session opened while a hidden one is
    #: still alive in the same process must not inherit the hidden one's
    #: desktop or display through `os.environ`; `INVPW_DESKTOP` is removed
    #: unconditionally first for the same reason.
    display_env: Optional[Dict[str, Optional[str]]] = None,
) -> Dict[str, str]:
    """Subprocess env for the patched binary - the ONE place that composes it.

    The wrapper's `_session.build_env` delegates here after verifying the font
    manifest against the executable; until 34.26.0 it was a twin of this body,
    and the hidden-surface half of the contract lived only in the twin, so a
    consumer on this builder could not express a removal at all.

    STEALTHFOX_WEBRTC_NETWORK is the one WebRTC variable: the host network a
    session declares, proxied or not (``network_declared``); an already-set value in
    base_env wins.

    No ``TZ``: the engine takes the session's zone from the prefs
    (``juggler.timezone.override``) in every realm.

    STEALTHFOX_FONT_MANIFEST points the engine at the font manifest THIS package
    declares, and it has to be an env var rather than the pref of the same name:
    the font list is built during app startup, inside
    InitSharedFontListForPlatform, and on the Juggler path the caller's prefs
    never reach the profile at all - they travel over the wire and are applied
    by JS once the browser is already running. Measured 2026-08-08: removing a
    family from this package's copy changed nothing, because the pref read empty
    and the engine's own file won. An env var is set at process creation and
    inherited by every content process.

    It carries a PATH. The manifest is ~20 KB and an environment block is not
    the place for it. `manifest_path=None` writes no variable, which leaves the
    engine on its packaged copy - the floor a browser launched without this
    package still has to stand on.
    """
    env = _engine_env.without_the_hosts(dict(os.environ if base_env is None else base_env))
    if manifest_path is not None:
        # An already-set value in base_env wins, same rule as the network declaration:
        # an A/B harness has to be able to point this somewhere else.
        env.setdefault(environment.FONT_MANIFEST, str(manifest_path))
    if network_declared:
        env.setdefault(environment.WEBRTC_NETWORK, network_declared)
    env.update(_engine_env.declared(prefs.get("intl.locale.requested")))
    _engine_env.ensure_writable_home(env)
    env.pop(DESKTOP_ENV, None)
    for k, v in (display_env or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


class FontManifestMismatch(RuntimeError):
    """The manifest this package declares describes faces the engine lacks."""


def verify_font_manifest(manifest: str,
                         binary: "str | os.PathLike[str]") -> "Optional[List[str]]":
    """Face files `manifest` names that the engine lacks, or None if unchecked.

    THREE outcomes, not two, and collapsing the last two is the trap:
      * `[]`   - checked, every face is present. Safe.
      * `[...]`- checked, these are missing. The caller should refuse.
      * `None` - could NOT check: the engine has no `fonts/` directory beside
                 it, so it is not a bundle-only layout this can inspect.

    `None` is not a pass and must not be treated as `[]`. It is returned rather
    than an empty list for the same reason `download.py` prints "an absent
    check is not a passed check" when an asset carries no omni.ja digest. What
    the caller may reasonably do with it is proceed anyway: an engine with no
    bundled fonts of its own cannot be made worse by a manifest it will read
    against files it does not have either way, and refusing would break every
    layout that is not ours - including every test fixture, which is how this
    distinction got written.

    This is the check that makes handing our manifest to the engine safe, and
    it deliberately is NOT "the two manifests are equal". They are supposed to
    diverge: the whole point of carrying one here is that this package can move
    ahead of a published engine. What must hold is narrower and is the thing
    that fails silently - every `f|` record gives vertical metrics for a named
    FILE, and metrics for a file the engine does not have are not an error, they
    are text laid out a few pixels wrong on a page nobody is measuring.

    Empty result means safe. The caller decides what a non-empty one costs: at
    launch it is worth refusing over, because the alternative is shipping a
    wrong layout to every session, whereas a browser that will not start is at
    least loud.

    An engine with no fonts directory at all returns every file as missing
    rather than an empty list - an absent check must never read like a passed
    one.
    """
    fonts_dir = Path(binary).parent / "fonts"
    referenced = []
    for line in manifest.splitlines():
        if line.startswith("f|"):
            parts = line.split("|")
            if len(parts) > 1 and parts[1]:
                referenced.append(parts[1])
    if not referenced:
        return []
    if not fonts_dir.is_dir():
        return None
    have = {p.name for p in fonts_dir.iterdir()}
    return sorted({f for f in referenced if f not in have})


def cached_font_manifest_path(manifest: str) -> "Path | None":
    """Materialise `manifest` somewhere the engine can read it, once per content.

    The Playwright path does not own the profile directory - Playwright creates
    it - so the file cannot simply live beside the profile. Addressing it by the
    sha256 of its own bytes gives a stable path per manifest: launching a
    thousand sessions with the same core writes one file, and a session with a
    pinned manifest gets its own without disturbing the others. Nothing has to
    be cleaned up on teardown, which is the failure mode a per-session temp dir
    would introduce.

    Returns None for an empty manifest: the engine reads that as "use my own
    copy", and writing an empty file would say the same thing while looking
    like a configured one.
    """
    if not manifest:
        return None
    raw = manifest.encode("ascii")
    digest = hashlib.sha256(raw).hexdigest()[:16]
    d = state_dir("fonts")
    d.mkdir(parents=True, exist_ok=True)
    out = d / f"bundle-fonts-{digest}.list"
    if not out.is_file() or out.stat().st_size != len(raw):
        assert bytes([13, 10]) not in raw, "il manifest ha terminazioni CRLF"
        # The file is addressed by the hash of its own bytes, so an existing one is the same file: it is never replaced
        # and never read, because on Windows another session's browser holds it open. The temporary name is unique per
        # process and per call; os.link creates `out` whole in one step or fails with FileExistsError.
        tmp = out.with_name(f"{out.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(raw)
        try:
            try:
                os.link(tmp, out)
            except FileExistsError:
                pass
            except OSError:
                # No hard links on this file system: fall back to a rename, which Windows may refuse while a
                # browser holds the existing file; that is accepted when the file there has the right size.
                try:
                    os.replace(tmp, out)
                except PermissionError:
                    pass
            if out.stat().st_size != len(raw):
                raise OSError(
                    f"{out} exists with {out.stat().st_size} bytes, expected {len(raw)}: "
                    "the font manifest cache file does not match its own hash"
                )
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    return out


# Imported here rather than at module scope: download.py imports seal.py,
# and pulling that chain in at import time would make launch.py the heavy
# module in a package whose consumers import it first.
from .download import state_dir

from .process import SessionToken


@dataclass
class LaunchPlan:
    """Everything needed to spawn the patched Firefox for one identity."""
    binary: str
    profile_dir: Path
    argv: List[str]
    env: Dict[str, str]
    #: Identity for the process tree this plan will start. Already stamped into
    #: ``env``, so every process in the tree inherits it; the caller keeps it to
    #: bind a lifetime guard and to reap by positive identification rather than
    #: by guessing which firefox is theirs. Defaulted so that anything
    #: constructing a LaunchPlan positionally keeps working.
    session_token: SessionToken = field(default_factory=SessionToken)
    #: The position this session declares, as the ``geolocation`` object of
    #: ``Browser.setGeolocationOverride`` (exactly latitude, longitude, accuracy),
    #: or None when the exit has no point. This path launches the binary with
    #: subprocess and holds no protocol connection, so it cannot send the
    #: command: the consumer that drives the browser sends it for every context
    #: it creates (the wrapper does, from ``SessionGeo.geolocation_override``).
    geolocation: Optional[Dict[str, float]] = None


def build_launch_plan(
    seed: int,
    *,
    profile_dir: "str | os.PathLike[str]",
    proxy: Optional[Dict[str, str]] = None,
    timezone: str = "auto",
    locale: str = "auto",
    pin: Optional[Dict[str, Any]] = None,
    binary_ver: Optional[str] = None,
    # <M> THE BINARY THE CALLER ALREADY HAS. Without this parameter the function
    # ALWAYS resolves an engine - `ensure_binary()` - even when the caller is
    # holding the binary and wants this plan only for the prefs and the
    # environment. That is wasted work in the best case and a refusal in the real
    # one: with a LOCAL seal there is nothing to download, so `ensure_binary()`
    # raises and takes every caller with it, including the e2e tests that hand
    # the binary in two lines below. Measured 2026-08-28: 21 reds on the e2e,
    # identical on both transports, all of them this.
    binary_path: Optional[str] = None,
    extra_args: Optional[List[str]] = None,
    # ⛔ THE DEFAULT WAS "about:blank", REMOVED 2026-08-20 WITH THE NEWTAB REVERT.
    # A URL on the command line TAKES PRECEDENCE over the startup page, so while
    # it was there the direct launch did not open about:home even with the five
    # source files restored to upstream and the newtab prefs gone: it was the
    # second suppression, independent of `browser.startup.page`.
    #
    # And it closes another one, measured 2026-08-20: an initial URL silences the
    # calls to `accounts.firefox.com` and `addons.mozilla.org` that retail makes
    # at startup (2/2 without a URL, 0/2 with). On Playwright that argument is
    # imposed by the library and is not ours; HERE it was ours, and it was a
    # choice.
    #
    # The parameter stays public: anyone who wants a page passes one explicitly.
    url: str = "",
    # ⛔ The direct launch must be able to switch this on too, or the function
    # exists only for whoever comes through the wrapper. The default is False as
    # it is over there: the point is the default, not the switch.
    show_cursor: Optional[bool] = None,
    # Whether the engine uses the libraries this project rebuilt: True (the default) or False, written as the one pref
    # `zoom.stealth.libraries.enabled`. A non-bool is refused before anything is resolved.
    invisible_libraries: bool = True,
    # Where a SOCKS5 proxy's UDP exit is measured from (`"ip:port"` IPv4 literals; None = the two public defaults).
    # Python only: nothing of it reaches the browser. (This path takes no proxy; the keyword is validated all the same.)
    udp_stun_servers: Optional[List[str]] = None,
    # The engine's launch line WITHOUT the profile (`[binary, ...]`; the core appends `-profile <work profile>`). Used only when the core must GENERATE the security state
    # (a changed engine and no cached generation for it); None is invisible's own launch line, `[binary, -headless, -no-remote]`.
    engine_argv: Optional[List[str]] = None,
    # Optional launch viewport constraint ``{"width": int, "height": int}``: forces screen sampling to fit or rejects impossible sizes.
    viewport: Optional[Dict[str, int]] = None,
) -> LaunchPlan:
    """The single direct-launch entry point (no Playwright, no Qt).

    Give it a ``seed`` and a ``profile_dir`` (plus optionally a concrete
    ``proxy`` dict, ``timezone``/``locale`` - both default to ``"auto"`` and are
    resolved from the proxy egress - a ``pin`` and a ``binary_ver``); it resolves
    geo, generates the fingerprint profile, translates it to prefs, writes
    ``user.js`` into ``profile_dir``, and returns the binary path + argv + env.
    Any direct-launch consumer uses this so the session-setup logic lives in
    one place (mirrors the wrapper's __aenter__) - the profile manager did,
    until its 2026-08-18 deletion.
    ``proxy`` must already be a concrete endpoint dict (SOCKS/HTTP), not an intent.
    """
    # Lazy imports keep launch.py free of import-order coupling with the rest of
    # the package (this module is imported near the end of invisible_core/__init__).
    from .download import ensure_binary
    from ._fpforge import generate_profile
    from ._geo import prepare_session_geo
    from .prefs import compose_session_prefs, invisible_libraries_prefs

    # ⛔ THIS PATH HAS NO PROXY, AND IT SAYS SO BEFORE DOING ANYTHING ELSE. It
    # launches the binary with subprocess, so it holds no protocol connection and
    # cannot send `Browser.setBrowserProxy`, which since 2026-08-30 is the only
    # road. There used to be three, and this one wrote routing prefs of its own:
    # that duplication is what produced the defect, so it was deleted rather than
    # repaired.
    #
    # The refusal sits HERE, above `prepare_session_geo`, and that is not a
    # detail: that line resolves timezone and locale THROUGH the proxy. Refusing
    # afterwards would mean half a session had already been built on the proxy's
    # country.
    if proxy and (proxy.get("server") or "").strip().lower() not in ("", "direct://"):
        raise ValueError(
            "build_launch_plan() cannot take a proxy: it starts the binary "
            "directly, so there is no protocol connection to send the engine's "
            "proxy command on, and a browser launched without the proxy it was "
            "given announces one country and connects from another. Drive the "
            "proxy through invisible_playwright, which holds the connection.")

    # Refused here too, above the binary and the geo: a wrong type must not cost a download or a network call.
    invisible_libraries_prefs(invisible_libraries)

    # <M> Resolved only when it is needed. `ensure_binary` checks the engine
    # against the seal, which is right when we are the ones choosing the engine;
    # when the caller chooses it, the caller does that check - and the place it
    # does it is `conn.launch`, not here.
    if binary_path:
        binary = str(binary_path)
    else:
        binary = str(ensure_binary(binary_ver) if binary_ver else ensure_binary())
    # Resolves timezone="auto" from the egress, discovers the egress IP and
    # decides the language, in one call; raises behind a dead proxy
    # (fail-early, by design). No "auto" branch of its own here: the language
    # is the geo decision's, like the timezone.
    geo = prepare_session_geo(timezone, proxy, locale, seed=seed,
                               udp_stun_servers=udp_stun_servers)
    if viewport is not None:
        fp = generate_profile(seed=seed, pin=pin, viewport=viewport)
    else:
        fp = generate_profile(seed=seed, pin=pin)
    # One composition for all three entry points (prefs.py). This path takes the
    # proxy layer and the hard-kill layer; it does NOT write the humanize prefs,
    # which is what humanize=None means - see compose_session_prefs.
    prefs = compose_session_prefs(
        fp, locale=geo.locale, timezone=geo.timezone,
        proxy=proxy, survive_hard_kill=True,
        show_cursor=show_cursor,
        invisible_libraries=invisible_libraries,
        # This path starts no display of its own (`build_launch_env` below gets no `display_env`): the browser opens on
        # the host's, so the core's display is not the one in use.
        virtual_display=False,
    ).prefs
    pdir = Path(profile_dir)
    write_user_js(pdir, prefs, engine=binary, engine_argv=engine_argv)
    env = build_launch_env(prefs, network_declared=network_to_declare(seed))
    argv = [binary, "-no-remote", "-profile", str(pdir)]
    argv += list(extra_args or [])
    if url:
        argv.append(url)
    # Mint the identity here rather than in each consumer: the manager had none
    # at all and leaked its whole tree on every kill, and a token that is not
    # part of the plan is a token somebody has to remember to add to the env.
    token = SessionToken.mint()
    return LaunchPlan(binary=binary, profile_dir=pdir, argv=argv,
                      env=token.stamp(env), session_token=token,
                      geolocation=geo.geolocation_override())
