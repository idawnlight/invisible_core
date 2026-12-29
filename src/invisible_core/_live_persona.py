"""Pure persona snapshot file format and live-update validator (Slice S13).

Defines the on-disk ``invisible-persona.json`` snapshot written into a profile
directory and validates live edits against the closed 13-surface whitelist
accepted by ``Browser.applyLivePersona`` plus client-side ``keyboard_layout``.

Zero browser/driver dependency: pure Python validation that refuses malformed
JSON, unknown keys, startup-only field edits, and impossible machine values
without ever mutating the caller's ``current_snapshot``.
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

from ._fpforge.profile import Profile, voices_for
from ._locale import SessionLocale
from ._paths import validate_profile_dir
from ._webgl_personas import _gpu_pool, render_noise_seed
from ._windows_tz import validate_windows_timezone

#: Filename stored inside a profile directory for live persona inspection/updates.
PERSONA_FILENAME = "invisible-persona.json"

#: Exact closed 13-surface live-updatable persona field whitelist.
LIVE_PERSONA_FIELDS: frozenset = frozenset({
    "timezone",
    "languages",
    "ui_language",
    "keyboard_layout",
    "geolocation",
    "processors",
    "storage_quota_mb",
    "prefers_reduced_motion",
    "prefers_reduced_transparency",
    "media_enumeration_ms",
    "speech_voices",
    "noise_seed",
    "gpu",
})

#: Accepted field aliases mapped onto their canonical key in LIVE_PERSONA_FIELDS.
_FIELD_ALIASES: Mapping[str, str] = {
    "locale": "languages",
    "hardware_concurrency": "processors",
}

#: Startup-only persona fields that cannot be changed after browser launch.
STARTUP_ONLY_FIELDS: frozenset = frozenset({
    "seed",
    "screen",
    "fonts",
    "branding",
    "windows_version",
    "audio",
    "audio.sample_rate",
    "max_touch_points",
    "disk_mb",
    "dark_theme",
    "desktop",
    "codec",
    "user_agent",
    "platform",
    "oscpu",
})

_BCP47_TAG_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
_LANGID_RE = re.compile(r"^[0-9A-Fa-f]{4}$")
_KLID_RE = re.compile(r"^[0-9A-Fa-f]{8}$")


@dataclass(frozen=True)
class LivePersonaPatch:
    """Validated live persona delta ready for ``Browser.applyLivePersona`` and client state."""

    changed_fields: Tuple[str, ...]
    juggler_payload: Dict[str, Any]
    keyboard_layout: Optional[str]
    timezone: Optional[str]
    locale: Optional[str]
    geolocation: Optional[Dict[str, float]]
    has_geolocation: bool
    snapshot: Dict[str, Any]


def _normalize_bcp47_list(value: Any, field_name: str) -> str:
    """Validate and normalize a BCP-47 language tag or list into ``"tag1, tag2"``."""
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError(f"live persona {field_name!r} must be a non-empty BCP-47 tag or list")
        parts = [p.strip() for p in raw.split(",")]
    elif isinstance(value, (list, tuple)):
        if not value:
            raise ValueError(f"live persona {field_name!r} must not be empty")
        parts = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(
                    f"live persona {field_name!r} entries must be non-empty strings, got {item!r}"
                )
            parts.append(item.strip())
    else:
        raise ValueError(
            f"live persona {field_name!r} must be a BCP-47 string or list of tags, got {type(value).__name__}"
        )

    tags: List[str] = []
    for part in parts:
        normalized = part.replace("_", "-")
        if not normalized or not _BCP47_TAG_RE.match(normalized):
            raise ValueError(
                f"live persona {field_name!r} contains invalid BCP-47 tag {part!r}"
            )
        tags.append(normalized)
    return ", ".join(tags)


def _validate_keyboard_layout(value: Any) -> str:
    """Validate a Windows keyboard layout KLID, alias, or ``LANGID:KLID;...`` profile string."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"live persona 'keyboard_layout' must be a non-empty string, got {value!r}")
    from .juggler.keyboard import LAYOUT_ALIASES, WINDOWS_LAYOUTS

    raw = value.strip()
    lower = raw.lower()
    if lower in LAYOUT_ALIASES:
        return LAYOUT_ALIASES[lower]
    upper = raw.upper()
    if _KLID_RE.match(upper) and upper in WINDOWS_LAYOUTS:
        return upper
    if ":" in raw or ";" in raw:
        entries = [part.strip() for part in raw.split(";")]
        if not entries or any(not e for e in entries):
            raise ValueError(f"live persona 'keyboard_layout' has malformed profile list: {value!r}")
        normalized_entries: List[str] = []
        for entry in entries:
            if ":" not in entry:
                raise ValueError(
                    f"live persona 'keyboard_layout' entry {entry!r} must be 'LANGID:KLID'"
                )
            langid, klid = entry.split(":", 1)
            langid = langid.strip()
            klid_u = klid.strip().upper()
            if not _LANGID_RE.match(langid) or klid_u not in WINDOWS_LAYOUTS:
                raise ValueError(
                    f"live persona 'keyboard_layout' entry {entry!r} names an unknown Windows layout"
                )
            normalized_entries.append(f"{langid}:{klid_u}")
        return ";".join(normalized_entries)
    raise ValueError(
        f"live persona 'keyboard_layout' {value!r} is not a known Windows keyboard layout"
    )


def _validate_geolocation(value: Any) -> Optional[Dict[str, float]]:
    """Validate a geolocation dict (or ``None`` to clear override)."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError(
            f"live persona 'geolocation' must be an object or null, got {type(value).__name__}"
        )
    allowed = {"latitude", "longitude", "accuracy"}
    unknown = set(value.keys()) - allowed
    if unknown:
        raise ValueError(
            f"live persona 'geolocation' contains unknown field(s): {sorted(unknown)}"
        )
    if "latitude" not in value or "longitude" not in value:
        raise ValueError("live persona 'geolocation' requires both 'latitude' and 'longitude'")

    lat = value["latitude"]
    lon = value["longitude"]
    acc = value.get("accuracy", 0.0)
    for name, num in (("latitude", lat), ("longitude", lon), ("accuracy", acc)):
        if isinstance(num, bool) or not isinstance(num, (int, float)) or not math.isfinite(float(num)):
            raise ValueError(f"live persona 'geolocation.{name}' must be a finite number, got {num!r}")
    lat_f = float(lat)
    lon_f = float(lon)
    acc_f = float(acc)
    if lat_f < -90.0 or lat_f > 90.0:
        raise ValueError(f"live persona 'geolocation.latitude' out of range [-90, 90]: {lat_f}")
    if lon_f < -180.0 or lon_f > 180.0:
        raise ValueError(f"live persona 'geolocation.longitude' out of range [-180, 180]: {lon_f}")
    if acc_f < 0.0:
        raise ValueError(f"live persona 'geolocation.accuracy' must be >= 0, got {acc_f}")
    return {"latitude": lat_f, "longitude": lon_f, "accuracy": acc_f}


def _validate_bool_or_zero_one(value: Any, field_name: str) -> bool:
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise ValueError(
        f"live persona {field_name!r} must be a bool or 0/1, got {value!r}"
    )


def _validate_speech_voices(value: Any) -> str:
    """Validate speech voices in ``NAME|LANG|0/1|0/1`` format (string or list)."""
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("live persona 'speech_voices' must not be empty")
        entries = [part.strip() for part in raw.split(",")]
    elif isinstance(value, (list, tuple)):
        if not value:
            raise ValueError("live persona 'speech_voices' must not be empty")
        entries = []
        for item in value:
            if isinstance(item, str):
                entries.append(item.strip())
            elif isinstance(item, Mapping):
                name = str(item.get("name") or "").strip()
                lang = str(item.get("lang") or "").strip()
                is_default = item.get("default", False)
                is_local = item.get("local", True)
                if type(is_default) is not bool or type(is_local) is not bool:
                    raise ValueError(f"live persona 'speech_voices' entry flags must be bool: {item!r}")
                entries.append(f"{name}|{lang}|{1 if is_default else 0}|{1 if is_local else 0}")
            else:
                raise ValueError(f"live persona 'speech_voices' entry must be str or object: {item!r}")
    else:
        raise ValueError(
            f"live persona 'speech_voices' must be a string or non-empty list, got {type(value).__name__}"
        )

    validated: List[str] = []
    for entry in entries:
        if not entry:
            raise ValueError("live persona 'speech_voices' contains an empty entry")
        fields = entry.split("|")
        if (
            len(fields) != 4
            or not fields[0].strip()
            or not fields[1].strip()
            or fields[2] not in ("0", "1")
            or fields[3] not in ("0", "1")
        ):
            raise ValueError(
                f"invalid live persona speech_voices entry {entry!r}: expected 'NAME|LANG|0/1|0/1'"
            )
        validated.append(entry)
    return ",".join(validated)


def _match_gpu_persona(value: Any) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Validate ``gpu`` against ``_webgl_personas._gpu_pool()`` and build the 8-pref WebGL block."""
    pool = _gpu_pool()
    if isinstance(value, str):
        renderer = value.strip()
        vendor: Optional[str] = None
        device: Optional[str] = None
    elif isinstance(value, Mapping):
        allowed = {"renderer", "vendor", "device"}
        unknown = set(value.keys()) - allowed
        if unknown:
            raise ValueError(f"live persona 'gpu' contains unknown field(s): {sorted(unknown)}")
        renderer = str(value.get("renderer") or "").strip()
        vendor = str(value["vendor"]).strip() if "vendor" in value and value["vendor"] is not None else None
        device = str(value["device"]).strip() if "device" in value and value["device"] is not None else None
    else:
        raise ValueError(
            f"live persona 'gpu' must be a renderer string or object, got {type(value).__name__}"
        )

    if not renderer:
        raise ValueError("live persona 'gpu' must specify a non-empty 'renderer'")

    matched: Optional[Dict[str, Any]] = None
    for entry in pool:
        if entry["renderer"] != renderer:
            continue
        if vendor is not None and entry["vendor"] != vendor:
            continue
        if device is not None and entry.get("device") not in (device, None):
            continue
        matched = entry
        if device is not None and entry.get("device") == device:
            break

    if matched is None:
        known = sorted({e["renderer"] for e in pool})
        raise ValueError(
            f"live persona 'gpu' {value!r} is not in the validated Windows GPU pool ({known})"
        )

    p = matched["prefs"]
    webgl_payload = {
        "vendor": str(p["zoom.stealth.webgl.vendor"]),
        "renderer": str(p["zoom.stealth.webgl.renderer"]),
        "extensions": str(p["zoom.stealth.webgl.extensions"]),
        "webgl2Extensions": str(p["zoom.stealth.webgl2.extensions"]),
        "intParams": str(p["zoom.stealth.webgl.int_params"]),
        "floatParams": str(p["zoom.stealth.webgl.float_params"]),
        "int2Params": str(p["zoom.stealth.webgl.int2_params"]),
        "shaderPrecisions": str(p["zoom.stealth.webgl.shader_precisions"]),
    }
    snapshot_gpu = {
        "vendor": webgl_payload["vendor"],
        "renderer": webgl_payload["renderer"],
    }
    if device:
        snapshot_gpu["device"] = device
    elif matched.get("device"):
        snapshot_gpu["device"] = str(matched["device"])
    return snapshot_gpu, webgl_payload


def initial_persona_snapshot(
    profile: Profile,
    *,
    timezone: str,
    locale: Any,
    geolocation: Optional[Mapping[str, Any]] = None,
    keyboard_layout: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the initial JSON-serializable persona snapshot for a session."""
    from .juggler.keyboard import profiles_pref

    canonical_tz = validate_windows_timezone(timezone)
    session_locale = SessionLocale.of(locale)
    geo_val = _validate_geolocation(geolocation) if geolocation is not None else None
    if keyboard_layout is None:
        kb_layout = profiles_pref(session_locale.languages, session_locale.region)
    else:
        kb_layout = _validate_keyboard_layout(keyboard_layout)

    voices = profile.hardware.voices or voices_for(session_locale.primary)
    gpu_val: Dict[str, str] = {
        "vendor": profile.gpu.vendor,
        "renderer": profile.gpu.renderer,
    }
    if profile.gpu.device:
        gpu_val["device"] = profile.gpu.device

    return {
        # Live-updatable 13 surfaces
        "timezone": canonical_tz,
        "languages": session_locale.accept_languages,
        "ui_language": session_locale.primary,
        "keyboard_layout": kb_layout,
        "geolocation": geo_val,
        "processors": int(profile.hardware.concurrency),
        "storage_quota_mb": int(profile.hardware.storage_quota_mb),
        "prefers_reduced_motion": False,
        "prefers_reduced_transparency": False,
        "media_enumeration_ms": int(profile.hardware.media_enumeration_ms),
        "speech_voices": voices,
        "noise_seed": int(render_noise_seed(profile.seed)),
        "gpu": gpu_val,
        # Startup-only metadata (read-only after launch)
        "seed": int(profile.seed),
        "screen": {
            "width": int(profile.screen.width),
            "height": int(profile.screen.height),
            "dpr": float(profile.screen.dpr),
            "taskbar_px": int(profile.screen.taskbar_px),
            "refresh_hz": int(profile.screen.refresh_hz),
            "color_depth": int(profile.screen.color_depth),
        },
        "fonts": {
            "ui_family": profile.font.ui_family,
            "dialog_family": profile.font.dialog_family,
            "cleartype_gamma": int(profile.font.cleartype_gamma),
            "cleartype_contrast": int(profile.font.cleartype_contrast),
        },
        "branding": profile.branding,
        "windows_version": profile.windows_version,
        "audio": {
            "sample_rate": int(profile.audio.sample_rate),
            "output_latency_ms": int(profile.audio.output_latency_ms),
            "output_latency_frames": int(profile.audio.output_latency_frames),
            "max_channel_count": int(profile.audio.max_channel_count),
        },
        "max_touch_points": int(profile.hardware.max_touch_points),
        "disk_mb": profile.hardware.disk_mb,
        "dark_theme": bool(profile.dark_theme),
    }


def write_persona_file(
    profile_dir: Union[str, os.PathLike[str]],
    snapshot: Mapping[str, Any],
) -> Path:
    """Atomically write ``<profile_dir>/invisible-persona.json`` (temp file + ``os.replace``)."""
    d = validate_profile_dir(profile_dir)
    d.mkdir(parents=True, exist_ok=True)
    target = d / PERSONA_FILENAME
    encoded = (json.dumps(dict(snapshot), indent=2, sort_keys=True) + "\n").encode("utf-8")

    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(d),
            prefix=".invisible-persona-",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(encoded)
            tmp.flush()
        os.replace(tmp_path, str(target))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return target


def validate_live_persona_update(
    current_snapshot: Mapping[str, Any],
    incoming_dict: Any,
) -> LivePersonaPatch:
    """Validate an incoming live persona update against ``current_snapshot``.

    Accepts either a partial patch dict or a full edited persona snapshot dict
    (or raw JSON ``str`` / ``bytes``). Refuses malformed JSON, non-mappings,
    unknown keys, startup-only field changes, and impossible machine values
    with ``ValueError`` WITHOUT mutating ``current_snapshot``.
    """
    if not isinstance(current_snapshot, Mapping):
        raise ValueError(
            f"current_snapshot must be a mapping, got {type(current_snapshot).__name__}"
        )

    if isinstance(incoming_dict, (str, bytes, bytearray)):
        try:
            parsed = json.loads(incoming_dict)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError(f"malformed persona JSON: {exc}") from exc
    else:
        parsed = incoming_dict

    if not isinstance(parsed, Mapping):
        raise ValueError(
            f"live persona update must be a JSON object/mapping, got {type(parsed).__name__}"
        )

    # First pass: classify every key and refuse unknown / mutated startup-only fields.
    canonical_updates: Dict[str, Any] = {}
    for raw_key, raw_val in parsed.items():
        if not isinstance(raw_key, str):
            raise ValueError(f"live persona field name must be a string, got {raw_key!r}")
        canonical_key = _FIELD_ALIASES.get(raw_key, raw_key)
        if canonical_key in LIVE_PERSONA_FIELDS:
            if canonical_key in canonical_updates and canonical_updates[canonical_key] != raw_val:
                raise ValueError(
                    f"conflicting values for live persona field {canonical_key!r} (via {raw_key!r})"
                )
            canonical_updates[canonical_key] = raw_val
        elif raw_key in STARTUP_ONLY_FIELDS or raw_key in current_snapshot:
            if raw_key in current_snapshot and current_snapshot[raw_key] == raw_val:
                continue
            raise ValueError(
                f"startup-only persona field {raw_key!r} cannot be changed live; "
                f"relaunch the session to modify it"
            )
        else:
            raise ValueError(
                f"unknown live persona field {raw_key!r}; allowed live fields are "
                f"{sorted(LIVE_PERSONA_FIELDS)}"
            )

    # Second pass: validate every live field value strictly before touching any state.
    next_snapshot = copy.deepcopy(dict(current_snapshot))
    juggler_payload: Dict[str, Any] = {}
    changed_fields: List[str] = []
    new_keyboard_layout: Optional[str] = None
    new_timezone: Optional[str] = None
    new_locale: Optional[str] = None
    new_geolocation: Optional[Dict[str, float]] = None
    has_geolocation = False

    disk_mb_raw = current_snapshot.get("disk_mb")
    disk_mb_limit = (
        disk_mb_raw
        if (type(disk_mb_raw) is int and disk_mb_raw >= 10)
        else 0x7FFFFFFF
    )

    if "timezone" in canonical_updates:
        tz = validate_windows_timezone(canonical_updates["timezone"])
        if current_snapshot.get("timezone") != tz:
            changed_fields.append("timezone")
            juggler_payload["timezoneId"] = tz
            new_timezone = tz
        next_snapshot["timezone"] = tz

    if "languages" in canonical_updates:
        lang_list = _normalize_bcp47_list(canonical_updates["languages"], "languages")
        if current_snapshot.get("languages") != lang_list:
            changed_fields.append("languages")
            juggler_payload["locale"] = lang_list
            new_locale = lang_list
        next_snapshot["languages"] = lang_list

    if "ui_language" in canonical_updates:
        ui_lang = _normalize_bcp47_list(canonical_updates["ui_language"], "ui_language")
        if current_snapshot.get("ui_language") != ui_lang:
            changed_fields.append("ui_language")
            juggler_payload["uiLocale"] = ui_lang
        next_snapshot["ui_language"] = ui_lang

    if "keyboard_layout" in canonical_updates:
        kb = _validate_keyboard_layout(canonical_updates["keyboard_layout"])
        if current_snapshot.get("keyboard_layout") != kb:
            changed_fields.append("keyboard_layout")
            new_keyboard_layout = kb
        next_snapshot["keyboard_layout"] = kb

    if "geolocation" in canonical_updates:
        geo = _validate_geolocation(canonical_updates["geolocation"])
        cur_geo = current_snapshot.get("geolocation")
        if cur_geo != geo or ("geolocation" not in current_snapshot):
            changed_fields.append("geolocation")
            juggler_payload["geolocation"] = geo
            new_geolocation = geo
            has_geolocation = True
        next_snapshot["geolocation"] = geo

    if "processors" in canonical_updates:
        procs = canonical_updates["processors"]
        if type(procs) is not int or procs < 1 or procs > 256:
            raise ValueError(
                f"live persona 'processors' must be an int in [1, 256], got {procs!r}"
            )
        if current_snapshot.get("processors") != procs:
            changed_fields.append("processors")
            juggler_payload["hardwareConcurrency"] = procs
        next_snapshot["processors"] = procs

    if "storage_quota_mb" in canonical_updates:
        quota = canonical_updates["storage_quota_mb"]
        if type(quota) is not int or quota < 10 or quota > disk_mb_limit:
            raise ValueError(
                f"live persona 'storage_quota_mb' must be an int in [10, {disk_mb_limit}], got {quota!r}"
            )
        if current_snapshot.get("storage_quota_mb") != quota:
            changed_fields.append("storage_quota_mb")
            juggler_payload["storageQuotaMb"] = quota
        next_snapshot["storage_quota_mb"] = quota

    if "prefers_reduced_motion" in canonical_updates:
        prm = _validate_bool_or_zero_one(
            canonical_updates["prefers_reduced_motion"], "prefers_reduced_motion"
        )
        if current_snapshot.get("prefers_reduced_motion") != prm or "prefers_reduced_motion" not in current_snapshot:
            changed_fields.append("prefers_reduced_motion")
            juggler_payload["prefersReducedMotion"] = prm
        next_snapshot["prefers_reduced_motion"] = prm

    if "prefers_reduced_transparency" in canonical_updates:
        prt = _validate_bool_or_zero_one(
            canonical_updates["prefers_reduced_transparency"], "prefers_reduced_transparency"
        )
        if (
            current_snapshot.get("prefers_reduced_transparency") != prt
            or "prefers_reduced_transparency" not in current_snapshot
        ):
            changed_fields.append("prefers_reduced_transparency")
            juggler_payload["prefersReducedTransparency"] = prt
        next_snapshot["prefers_reduced_transparency"] = prt

    if "media_enumeration_ms" in canonical_updates:
        enum_ms = canonical_updates["media_enumeration_ms"]
        if type(enum_ms) is not int or enum_ms < 0 or enum_ms > 0x7FFFFFFF:
            raise ValueError(
                f"live persona 'media_enumeration_ms' must be an int in [0, 2147483647], got {enum_ms!r}"
            )
        if current_snapshot.get("media_enumeration_ms") != enum_ms:
            changed_fields.append("media_enumeration_ms")
            juggler_payload["mediaEnumerationMs"] = enum_ms
        next_snapshot["media_enumeration_ms"] = enum_ms

    if "speech_voices" in canonical_updates:
        voices = _validate_speech_voices(canonical_updates["speech_voices"])
        if current_snapshot.get("speech_voices") != voices:
            changed_fields.append("speech_voices")
            juggler_payload["voicesList"] = voices
        next_snapshot["speech_voices"] = voices

    if "noise_seed" in canonical_updates:
        ns = canonical_updates["noise_seed"]
        if type(ns) is not int or ns <= 0 or ns >= (1 << 31):
            raise ValueError(
                f"live persona 'noise_seed' must be a positive 31-bit int in [1, 2147483647], got {ns!r}"
            )
        if current_snapshot.get("noise_seed") != ns:
            changed_fields.append("noise_seed")
            juggler_payload["noiseSeed"] = ns
        next_snapshot["noise_seed"] = ns

    if "gpu" in canonical_updates:
        raw_gpu = canonical_updates["gpu"]
        cur_gpu = current_snapshot.get("gpu")
        if raw_gpu != cur_gpu:
            snap_gpu, webgl_block = _match_gpu_persona(raw_gpu)
            cur_renderer = (
                cur_gpu.get("renderer")
                if isinstance(cur_gpu, Mapping)
                else cur_gpu
            )
            cur_vendor = (
                cur_gpu.get("vendor")
                if isinstance(cur_gpu, Mapping)
                else None
            )
            if cur_renderer != snap_gpu["renderer"] or (
                cur_vendor is not None and cur_vendor != snap_gpu["vendor"]
            ):
                changed_fields.append("gpu")
                juggler_payload["webgl"] = webgl_block
            next_snapshot["gpu"] = snap_gpu

    return LivePersonaPatch(
        changed_fields=tuple(changed_fields),
        juggler_payload=juggler_payload,
        keyboard_layout=new_keyboard_layout,
        timezone=new_timezone,
        locale=new_locale,
        geolocation=new_geolocation,
        has_geolocation=has_geolocation,
        snapshot=next_snapshot,
    )
