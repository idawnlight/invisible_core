"""The environment of the engine's process: what the host's does not carry, and what the core writes.

ONE composition, at the lowest place the environment of the process is born (`juggler.connection.launch`),
and again, idempotently, in `launch.build_launch_env` for the callers that start the binary themselves. A
caller that hands an environment to a launch (the served path, a persistent context, an A/B harness) hands
it as raw material: whatever it carries of the host's, `MOZ_*`, the GL and toolkit families, the zone and
the language, does not reach the engine, and what the core declares is written over it.

The lists are `environment`'s (`HOST_FAMILIES`, `HOST_NAMES`, `FAMILIES_PASSED`). What the core writes of the toolkit
(the theme, the input method, the configuration directories, the session bus) is `away_from_the_host`.
"""
from __future__ import annotations

import atexit
import os
import tempfile
from typing import Dict, Mapping, Optional

from . import _owned_dirs, environment

#: The display backend of EVERY session, hidden or headed (A9 of
#: 28-valori-dell-host.md). Until 49.46.0 only the hidden session's Xvfb
#: carried these two, so a headed Linux session inherited the host's: on a
#: Wayland desktop (WSLg, GNOME) the browser ran on Wayland, with a window
#: geometry, a scale and a clipboard of a different backend from the one every
#: other session declares. One declaration for both modes, here, where the
#: environment is composed; a headed X11 session draws through the desktop's
#: XWayland, as `DISPLAY` says. Written on every platform, not in a
#: `sys.platform` branch: the Windows build has no GTK and reads neither, and
#: one environment for both builds is the thing that cannot drift.
DISPLAY_BACKEND = {"MOZ_ENABLE_WAYLAND": "0", "GDK_BACKEND": "x11"}

#: The browser never opens its crash reporter. The engine refuses a launch whose declarations
#: are incomplete (StealthRefuse), and that refusal ends in an abort on purpose: with the reporter
#: on, Windows starts crashreporter.exe, which shows a "Crash Reporter" window on the desktop of
#: whoever runs the browser and waits there for a click (313 windows in one e2e run of the wrapper).
#: A crash of a headless session has no one to read the dialog and nothing to send, and the
#: reason of a refusal is in the browser's output, which the launcher already reads. Written
#: here, in the one place the environment is composed, so every launch carries it, and over
#: whatever the caller's environment says: a session that opens a dialog is not a session.
NO_CRASH_REPORTER = {"MOZ_CRASHREPORTER_DISABLE": "1"}


#: The theme and the input method GTK is given, over whatever the host's session says (`GTK_THEME` of a desktop,
#: `GTK_IM_MODULE=ibus`): Adwaita is the theme GTK has when nothing names another, and `gtk-im-context-none` is the
#: input method that loads no module and no `~/.XCompose`. Written on every platform for the reason of `DISPLAY_BACKEND`:
#: the Windows build has no GTK and reads neither, and one environment for both builds is the thing that cannot drift.
GTK_DECLARED = {"GTK_THEME": "Adwaita", "GTK_IM_MODULE": "gtk-im-context-none"}

#: The folder of the empty directories GTK is pointed at, `<temporary directory>/<prefix><pid>`. A name of the process, so
#: that every composition of it (`launch.build_launch_env` and `juggler.connection.launch` compose twice) names the same
#: folder and the core keeps nothing in memory to find it again; held by the lock of `_owned_dirs`, swept by the next
#: session if its owner was killed (`juggler._profile.SessionFiles`), removed when the process ends.
AWAY_PREFIX = "invisible_gtk_"


def _remove_at_exit(root: str, pid: int) -> None:
    """The exit of the process that made `root` removes it; a forked child that inherited the hook leaves it."""
    if os.getpid() == pid:
        _owned_dirs.remove_owned_dir(root)


def _away_root() -> str:
    pid = os.getpid()
    root = os.path.join(tempfile.gettempdir(), "%s%d" % (AWAY_PREFIX, pid))
    if _owned_dirs.named_dir(root):
        atexit.register(_remove_at_exit, root, pid)
    return root


def is_writable_dir(path: str) -> bool:
    """True when `path` (or its nearest existing ancestor) is a writable directory."""
    if not path:
        return False
    try:
        cur = os.path.abspath(path)
        while not os.path.exists(cur):
            parent = os.path.dirname(cur)
            if parent == cur:
                return False
            cur = parent
        return os.path.isdir(cur) and os.access(cur, os.W_OK | os.X_OK)
    except OSError:
        return False


def ensure_writable_home(env: Dict[str, str], root: Optional[str] = None) -> Dict[str, str]:
    """On POSIX, when `HOME` is unset or not writable, create writable `home/`,
    `xdg-cache/`, and `xdg-data/` (`0o700`) under `root` (or the process's owned
    away root) and point `HOME` (plus `XDG_CACHE_HOME`/`XDG_DATA_HOME` when
    unset or unwritable) at them while leaving `XDG_DATA_DIRS` intact.
    """
    if os.name != "posix":
        return env
    home = env.get("HOME", "")
    if is_writable_dir(home):
        return env
    base = root if root is not None else _away_root()
    home_dir = os.path.join(base, "home")
    xdg_cache = os.path.join(base, "xdg-cache")
    xdg_data = os.path.join(base, "xdg-data")
    for directory in (home_dir, xdg_cache, xdg_data):
        os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    env["HOME"] = home_dir
    if not is_writable_dir(env.get("XDG_CACHE_HOME", "")):
        env["XDG_CACHE_HOME"] = xdg_cache
    if not is_writable_dir(env.get("XDG_DATA_HOME", "")):
        env["XDG_DATA_HOME"] = xdg_data
    return env


def away_from_the_host() -> Dict[str, str]:
    """The variables that send the toolkit's configuration away from the host's, and the directories they name.

    GTK reads the host's files: `settings.ini` of `$XDG_CONFIG_HOME/gtk-3.0` (`~/.config` by default) and of
    `$XDG_CONFIG_DIRS` (`/etc/xdg/gtk-3.0`, `/etc/gtk-3.0`), the themes of `~/.themes`, `~/.XCompose`, and it starts
    `dbus-launch` over the `PATH` when no session bus is named. Some values derived from them reach a page with no
    declaration of the core (the fonts and sizes of a settings file, the scrollbar, the caret). So the engine's
    environment names, over the host's:

      * `XDG_CONFIG_HOME` and `XDG_CONFIG_DIRS`: two EMPTY directories the core owns (they exist, hold nothing, and
        live as long as the process that composes the environment, which outlives every session it starts);
      * `GTK_THEME` and `GTK_IM_MODULE` (`GTK_DECLARED`);
      * `DBUS_SESSION_BUS_ADDRESS`: a `unix:path=` inside the core's directory that is never created, so there is no
        session bus to find and no `dbus-launch` to start.

    The engine finds its profile by `-profile`, which every launch of the core passes (`launch.build_launch_plan`,
    `juggler.connection.launch`), so an empty configuration directory costs it nothing. `XDG_CACHE_HOME` and `HOME` keep
    passing: the fontconfig cache and the profile-less defaults are theirs.

    Written on every platform, like `DISPLAY_BACKEND`: the directories and the variables are inert on the Windows build,
    which reads none of them, and a branch on `sys.platform` here is the drift that decision refuses."""
    root = _away_root()
    config_home = os.path.join(root, "config-home")
    config_dirs = os.path.join(root, "config-dirs")
    for directory in (config_home, config_dirs):
        os.makedirs(directory, mode=0o700, exist_ok=True)
    out = {"XDG_CONFIG_HOME": config_home, "XDG_CONFIG_DIRS": config_dirs,
           "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + os.path.join(root, "no-bus", "session")}
    out.update(GTK_DECLARED)
    return out


def without_the_hosts(env: Dict[str, str]) -> Dict[str, str]:
    """`env` without any variable of `environment.HOST_FAMILIES` outside
    `environment.FAMILIES_PASSED`.

    "No value a page reads comes from the host": the prefs are locked, the
    environment of the engine was not, and `MOZ_DISABLE_SOCKET_PROCESS=1` in the
    shell that starts the library moved ICE out of the socket process. The same
    holds for what drives the GL and the toolkit on Linux (`MESA_*`, `LIBGL_*`,
    `GDK_SCALE`, `GTK_THEME`...). The rule is the same for `os.environ` and for
    the `base_env` of a caller (an A/B harness that wants a diagnostic names it
    in `environment.MOZ_DIAGNOSTICS`, or the variable is not one a session may
    carry). Names compare in upper case: on Windows the environment is
    case-insensitive, and `moz_log` is `MOZ_LOG`.
    """
    passed = frozenset(environment.FAMILIES_PASSED)
    families = tuple(environment.HOST_FAMILIES)
    names = frozenset(environment.HOST_NAMES)
    return {k: v for k, v in env.items()
            if k.upper() not in names
            and (not k.upper().startswith(families) or k.upper() in passed)}


def declared_locale(tag: Optional[str]) -> Dict[str, str]:
    """The language of the machine, as the session declares it, in the three variables a process reads it from.

    Fontconfig's default language, the language the engine gives to text with no `lang`, and the C library's
    locale come from `LANG`/`LC_ALL`/`LANGUAGE`; the host's are gone (`without_the_hosts`), so what
    they say is the session's `intl.locale.requested` (`tag`) (`it-IT` -> `it_IT.UTF-8`, `it`). Nothing declared, nothing
    written. A process has ONE value of each, a context may have its own language: the engine answers a context
    from the context's declaration, this is the floor under it."""
    tag = str(tag or "").strip()
    if not tag:
        return {}
    parts = tag.replace("_", "-").split("-")
    language = parts[0].lower()
    if not language.isalpha() or not 2 <= len(language) <= 3:
        return {}
    region = next((p.upper() for p in parts[1:] if (len(p) == 2 and p.isalpha()) or (len(p) == 3 and p.isdigit())), "")
    posix = "%s%s.UTF-8" % (language, "_" + region if region else "")
    return {"LANG": posix, "LC_ALL": posix, "LANGUAGE": language}


def declared(locale_tag: Optional[str] = None) -> Dict[str, str]:
    """What the core writes into the engine's environment, always: the display backend, no crash reporter,
    the toolkit's configuration away from the host's (`away_from_the_host`) and the language of the session
    (`declared_locale`), over whatever the host or the caller carried."""
    out: Dict[str, str] = {}
    out.update(DISPLAY_BACKEND)
    out.update(NO_CRASH_REPORTER)
    out.update(away_from_the_host())
    out.update(declared_locale(locale_tag))
    return out


def compose(env: Mapping[str, str], locale_tag: Optional[str] = None) -> Dict[str, str]:
    """The environment of the engine's process out of the raw material `env`: the host's families out,
    the declared values in."""
    result = without_the_hosts(dict(env))
    result.update(declared(locale_tag))
    return result
