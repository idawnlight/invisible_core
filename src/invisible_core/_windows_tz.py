"""Windows-supported IANA timezone validation backed by Unicode CLDR windowsZones.xml.

Every persona claims Windows 11, so a session timezone that Windows cannot
represent (such as ``Etc/GMT+5``, ``CET``, ``EST5EDT``, ``Factory``,
``Antarctica/Troll`` or an unknown zone) would create an OS-contradicting
``Intl.DateTimeFormat().resolvedOptions().timeZone`` value.

Safe legacy GeoIP / CLDR city links (such as ``Asia/Calcutta`` -> ``Asia/Kolkata``,
``Europe/Kiev`` -> ``Europe/Kyiv``, ``America/Buenos_Aires`` ->
``America/Argentina/Buenos_Aires``) are canonicalized to their modern IANA
names before checking membership.
"""
from __future__ import annotations

import json
import zoneinfo
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Optional

_DATA_PATH = Path(__file__).resolve().parent / "data" / "windows_timezones.json"
_RAW = json.loads(_DATA_PATH.read_text(encoding="utf-8"))

#: Canonical IANA timezone -> Windows timezone name (immutable).
WINDOWS_TIMEZONES: Mapping[str, str] = MappingProxyType(dict(_RAW["zones"]))

#: Legacy IANA city link -> canonical Windows-supported IANA timezone (immutable).
WINDOWS_TIMEZONE_LINKS: Mapping[str, str] = MappingProxyType(dict(_RAW["links"]))

_LOWER_CANONICAL: Mapping[str, str] = MappingProxyType({
    **{k.lower(): v for k, v in WINDOWS_TIMEZONE_LINKS.items()},
    **{k.lower(): k for k in WINDOWS_TIMEZONES},
})

_IANA_AVAILABLE: frozenset = frozenset(zoneinfo.available_timezones())


def windows_timezone_name(tz: str) -> Optional[str]:
    """Return the Windows timezone identifier for ``tz`` (canonicalizing safe links), or None."""
    if not isinstance(tz, str):
        return None
    cleaned = tz.strip()
    if not cleaned:
        return None
    canonical = WINDOWS_TIMEZONE_LINKS.get(cleaned, cleaned)
    return WINDOWS_TIMEZONES.get(canonical)


def validate_windows_timezone(tz: Any) -> str:
    """Validate and canonicalize ``tz`` against the Windows CLDR timezone table.

    Returns the canonical IANA timezone name (accepting ``UTC`` and ``Etc/UTC``
    plus safe GeoIP city links such as ``Asia/Calcutta`` -> ``Asia/Kolkata``).
    Raises ``ValueError`` for missing, ``"auto"``, unknown, or non-Windows
    timezones (``Etc/GMT+5``, ``CET``, ``EST5EDT``, ``Factory``,
    ``Antarctica/Troll``, ``Mars/Phobos``, etc.).
    """
    if tz is None:
        raise ValueError(
            "the session's timezone is missing (None): every session declares "
            "one, and an undeclared zone is the host's. Pass the zone that "
            "prepare_session_geo(timezone, proxy, locale).timezone decided "
            "from the exit, or an IANA name such as America/New_York"
        )
    if not isinstance(tz, str):
        raise ValueError(
            "the session's timezone must be a non-empty IANA timezone string, got %r"
            % (tz,)
        )
    zone = tz.strip()
    if not zone or zone.lower() == "auto":
        raise ValueError(
            "the session's timezone is missing (%r): every session declares "
            "one, and an undeclared zone is the host's. Pass the zone that "
            "prepare_session_geo(timezone, proxy, locale).timezone decided "
            "from the exit, or an IANA name such as America/New_York"
            % (tz,)
        )
    canonical = WINDOWS_TIMEZONE_LINKS.get(zone, zone)
    if canonical in WINDOWS_TIMEZONES and canonical in _IANA_AVAILABLE:
        return canonical

    suggestion = _LOWER_CANONICAL.get(zone.lower())
    if zone in _IANA_AVAILABLE:
        raise ValueError(
            "the session's timezone %r is not a Windows-supported IANA timezone%s: "
            "a Windows persona cannot declare a non-Windows zone"
            % (zone, " (did you mean %r?)" % suggestion if suggestion else "")
        )
    raise ValueError(
        "the session's timezone %r is not an IANA zone%s: the engine cannot "
        "open it, and a zone it cannot open is the host's"
        % (zone, " (did you mean %r?)" % suggestion if suggestion else "")
    )
