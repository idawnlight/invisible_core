"""Strict validation of Firefox profile directory paths.

A bad profile directory path can fail late inside Firefox, truncate silently on
Windows ``MAX_PATH`` (260 characters, leaving room for nested profile files
such as ``storage/default/...``), or collide with Windows reserved device names.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any, Optional, Union

#: Maximum resolved profile directory length so nested Firefox profile files
#: stay safely below Windows MAX_PATH (260 characters).
MAX_PROFILE_DIR_LENGTH = 208

_WIN_FORBIDDEN_CHARS = frozenset('<>"|?*')
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:$")
_WIN_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def validate_profile_dir(
    path: Union[str, os.PathLike[str], Any],
    *,
    check_windows_rules: Optional[bool] = None,
) -> Path:
    """Validate ``path`` as a usable Firefox profile directory and return ``Path(path)``.

    Rejects:
    - non-path / empty / whitespace-only values,
    - NUL bytes or ASCII control characters (``< 0x20``),
    - an existing regular file (non-directory),
    - when ``check_windows_rules`` is ``True`` (or ``None`` on Windows):
      Windows forbidden segment characters (``< > " | ? *``, and ``:`` outside
      a leading Windows drive prefix, while allowing ``\\\\?\\`` and
      ``\\\\?\\UNC\\`` extended-length prefixes), trailing space or trailing dot
      on any segment, Windows reserved device names (``CON``, ``PRN``, ``AUX``,
      ``NUL``, ``COM1``-``COM9``, ``LPT1``-``LPT9``, with or without extension),
      and resolved paths longer than :data:`MAX_PROFILE_DIR_LENGTH` (208 chars).
    """
    if isinstance(path, bool) or not isinstance(path, (str, os.PathLike)):
        raise ValueError(
            f"profile_dir must be a path string or PathLike, got {type(path).__name__}"
        )
    raw = os.fspath(path)
    if not isinstance(raw, str):
        raise ValueError(
            f"profile_dir must be a str path, got {type(raw).__name__}"
        )
    if not raw or not raw.strip():
        raise ValueError("profile_dir must not be empty or whitespace-only")

    for ch in raw:
        if ord(ch) < 0x20:
            raise ValueError(
                f"profile_dir {raw!r} contains control character {ch!r}"
            )

    apply_win_rules = (
        (sys.platform == "win32")
        if check_windows_rules is None
        else bool(check_windows_rules)
    )
    if apply_win_rules:
        # Strip valid Windows extended-length prefixes (\\?\ and \\?\UNC\) before
        # segment checks so the leading '?' is not falsely rejected.
        if raw[:8].lower() == "\\\\?\\unc\\":
            body = raw[8:]
            allow_leading_drive = False
        elif raw.startswith("\\\\?\\"):
            body = raw[4:]
            allow_leading_drive = True
        else:
            body = raw
            allow_leading_drive = True
        segments = re.split(r"[/\\]+", body)
        for idx, seg in enumerate(segments):
            if not seg:
                continue
            if allow_leading_drive and idx == 0 and _WIN_DRIVE_RE.match(seg):
                continue
            if any(ch in _WIN_FORBIDDEN_CHARS for ch in seg) or ":" in seg:
                raise ValueError(
                    f"profile_dir {raw!r} contains Windows-forbidden character in segment {seg!r}"
                )
            if seg not in (".", "..") and (seg.endswith(" ") or seg.endswith(".")):
                raise ValueError(
                    f"profile_dir {raw!r} has trailing space or dot in segment {seg!r}"
                )
            stem = seg.split(".", 1)[0].rstrip(" ").upper()
            if stem in _WIN_RESERVED_NAMES:
                raise ValueError(
                    f"profile_dir {raw!r} uses Windows reserved device name {seg!r}"
                )

    p = Path(raw)
    if p.exists() and not p.is_dir():
        raise ValueError(
            f"profile_dir {str(p)!r} already exists and is not a directory"
        )

    if apply_win_rules:
        resolved_str = str(p.resolve())
        if len(resolved_str) > MAX_PROFILE_DIR_LENGTH:
            raise ValueError(
                f"profile_dir resolved length ({len(resolved_str)} chars) exceeds "
                f"Windows MAX_PATH headroom limit of {MAX_PROFILE_DIR_LENGTH} chars: {resolved_str!r}"
            )
    return p
