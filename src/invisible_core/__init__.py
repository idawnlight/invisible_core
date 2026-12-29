"""invisible_core - pure config for a patched Firefox stealth profile.

Zero Playwright dependency: seed -> fingerprint profile -> Firefox prefs,
binary download, proxy config, geo/timezone resolution. This is the shared
foundation used by invisible_playwright (the Playwright automation wrapper).
(Until its 2026-08-18 deletion, invisible_firefox - the antidetect profile
manager, launching the binary directly - was a second consumer.)

Quickstart:

    from invisible_core import generate_profile, translate_profile_to_prefs, ensure_binary

    profile = generate_profile(seed=42)
    prefs   = translate_profile_to_prefs(profile)   # dict for firefox user prefs
    binary  = ensure_binary()                        # path to the patched Firefox
"""
from ._fpforge import (
    AudioProfile,
    CodecProfile,
    GPUProfile,
    HardwareProfile,
    Profile,
    ScreenProfile,
    WebGLProfile,
    WINDOWS_VERSIONS,
    generate_profile,
    usable_viewport_for_panel,
    validate_viewport_dict,
    validate_viewport_for_screen,
    validate_windows_version,
)
from ._webgl_personas import (
    forced_gpu_class,
    gpu_media_capabilities,
    render_noise_seed,
    select_persona,
)
from .prefs import (
    COMPOSER_STAMP_PREF,
    CURRENT_COMPOSER_STAMP,
    context_geometry,
    ComposedPrefs,
    compose_session_prefs,
    humanize_prefs,
    translate_profile_to_prefs,
    validate_composed_prefs_stamp,
)
from .download import ensure_binary
from ._geoip_db import ensure_geoip_mmdb
from ._security_state import ensure_security_state, update_security_state
# Compatibility name ONLY: the wrapper's current CLI imports `update_intermediates`. It goes when the wrapper calls `update_security_state`.
update_intermediates = update_security_state
from ._geo import (
    GeoTimezoneError,
    SessionGeo,
    discover_egress_ip,
    ip_to_timezone,
    prepare_session_geo,
    resolve_session_timezone,
    timezone_to_country,
)
from ._locale import SessionLocale, decide_session_locale
from ._cookies import persona_cookies
from ._headless import DESKTOP_ENV, make_virtual_display
from ._proxy import (
    ProxyEndpoint,
    configure_proxy,
    parse_proxy,
    probe_http_port80_connect,
    probe_proxy_capabilities,
    probe_socks5_connect_by_name,
)
from ._windows_tz import validate_windows_timezone, windows_timezone_name
from ._paths import MAX_PROFILE_DIR_LENGTH, validate_profile_dir
from ._live_persona import (
    LIVE_PERSONA_FIELDS,
    PERSONA_FILENAME,
    STARTUP_ONLY_FIELDS,
    LivePersonaPatch,
    initial_persona_snapshot,
    validate_live_persona_update,
    write_persona_file,
)
from .config import get_default_args, get_default_stealth_prefs
from .session_seed import record_session_seed, resolve_session_seed
from .constants import BINARY_VERSION, FIREFOX_UPSTREAM_VERSION
# The engine identity. Every consumer imports these three from
# `invisible_core.seal` already; naming them here makes the package's declared
# surface match what it actually promises - `seal` has no underscore, so it
# reads as public, and nothing in __all__ said so.
from .seal import EngineMismatch, active_seal, verify_engine
from .launch import LaunchPlan, build_launch_env, build_launch_plan, write_user_js
# The host network a session declares to the engine (both env builders call it).
from ._webrtc_network import network_to_declare

# One headline version, and it is the honest one.
#
# `__version__` is declared in this package's _version.py, so it describes the
# Python code that is about to run independently of its default engine. That
# is the number to put in a bug report, and the number every consumer pins with
# `invisible-core==`.
#
# `__install_record_version__` is a different fact: what the installer wrote into
# the .dist-info when the distribution was put there. It can disagree - measured
# in this tree: record 0.1.0, files 18.0.0 - and when it does, the record is the
# stale one while the files are what executes. It is kept because `pip`, `pip
# check` and the doctor's "STALE RECORD" line all read it, and diagnosing that
# skew needs both numbers. It is named so it cannot be mistaken for the version.
from ._version import __version__

from importlib.metadata import PackageNotFoundError, version as _pkg_version

try:
    __install_record_version__ = _pkg_version("invisible-core")
except PackageNotFoundError:
    # Running from a source checkout with no install record at all.
    __install_record_version__ = ""

# `InputLatency` is public but loaded on first use (PEP 562). Its module sits in
# the Juggler client, and importing that package pulls in asyncio and the whole
# client (55 modules); `import invisible_core` stays as light as it was.
# `invisible_core.InputLatency` is the very object `juggler._behaviour` defines.
def __getattr__(name):
    if name == "InputLatency":
        from .juggler import InputLatency
        return InputLatency
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "record_session_seed",
    "resolve_session_seed",
    # fingerprint generation
    "generate_profile",
    "Profile",
    "GPUProfile",
    "ScreenProfile",
    "HardwareProfile",
    "AudioProfile",
    "CodecProfile",
    "WebGLProfile",
    "WINDOWS_VERSIONS",
    "usable_viewport_for_panel",
    "validate_viewport_dict",
    "validate_viewport_for_screen",
    "validate_windows_version",
    # webgl personas
    "forced_gpu_class",
    "gpu_media_capabilities",
    "select_persona",
    "render_noise_seed",
    # prefs
    "translate_profile_to_prefs",
    "compose_session_prefs",
    "COMPOSER_STAMP_PREF",
    "CURRENT_COMPOSER_STAMP",
    "validate_composed_prefs_stamp",
    "context_geometry",
    "ComposedPrefs",
    "humanize_prefs",
    "get_default_stealth_prefs",
    "get_default_args",
    # binary + geoip
    "ensure_binary",
    "ensure_geoip_mmdb",
    # the security state (intermediates, OneCRL, CRLite) the core has the engine generate and every launch copies into its profile
    "ensure_security_state",
    "update_security_state",
    # the name the wrapper's `fetch` imports today: it goes when the wrapper calls `update_security_state`
    "update_intermediates",
    # geo / timezone / language: ONE decision, read by every consumer
    "prepare_session_geo",
    "resolve_session_timezone",
    "SessionGeo",
    "SessionLocale",
    "decide_session_locale",
    # the cookies a persona already has, as data (the consumer hands them to
    # its own driver)
    "persona_cookies",
    "discover_egress_ip",
    "ip_to_timezone",
    "timezone_to_country",
    "validate_windows_timezone",
    "windows_timezone_name",
    "GeoTimezoneError",
    # proxy + headless helpers
    "configure_proxy",
    "parse_proxy",
    "ProxyEndpoint",
    "probe_socks5_connect_by_name",
    "probe_http_port80_connect",
    "probe_proxy_capabilities",
    # profile path validation & live persona (S12 / S13)
    "MAX_PROFILE_DIR_LENGTH",
    "validate_profile_dir",
    "PERSONA_FILENAME",
    "LIVE_PERSONA_FIELDS",
    "STARTUP_ONLY_FIELDS",
    "LivePersonaPatch",
    "initial_persona_snapshot",
    "write_persona_file",
    "validate_live_persona_update",
    "DESKTOP_ENV",
    "make_virtual_display",
    # direct-launch helpers (used by the wrapper; used by the profile manager
    # until its 2026-08-18 deletion)
    "build_launch_plan",
    "LaunchPlan",
    "build_launch_env",
    "network_to_declare",
    "EngineMismatch",
    "active_seal",
    "verify_engine",
    "write_user_js",
    # the delay between an input event's birth and its arrival at a page's handler, drawn from the session seed
    "InputLatency",
    # constants
    "BINARY_VERSION",
    "FIREFOX_UPSTREAM_VERSION",
    "__version__",
    "__install_record_version__",
]
