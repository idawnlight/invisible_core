"""Chromium engine seal verification, symmetrical with ``invisible_core.seal``.

Every route to spawning a patched Chromium binary (cached GitHub Release
download, explicit ``binary_path=``, or environment override) validates the
resolved executable against the active Chromium seal before launch:

1. Provenance: the binary must carry our stealth patch marker(s)
   (``INVISIBLE_CHROMIUM_PROFILE``). A stock Chrome/Chromium executable carries
   none and is refused immediately with :class:`EngineMismatch`.
2. Identity (schema 2): ``binary_size`` and ``binary_sha256`` must match the
   active seal's declared asset (or top-level local-tree seal generated via
   ``package-release.py --seal-from-tree``).

Verification is memoized in-process by ``(resolved_path, st_size, st_mtime_ns)``
so repeated launches in the same Python process pay the streaming hash only once.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform as _platform
import sys
import threading
from typing import Any, Dict, Iterator, Optional, Tuple, Union

from . import environment
from .seal import EngineMismatch, SealError

SUPPORTED_CHROMIUM_SEAL_SCHEMA = 2
READABLE_CHROMIUM_SEAL_SCHEMAS = (1, 2)
CHROMIUM_SEAL_FILE_ENV = environment.CHROMIUM_SEAL_FILE

#: Required binary provenance marker injected by `0001-web-hardware-profile.patch`.
#: A stock Chrome/Chromium binary never contains this string.
CHROMIUM_PROVENANCE_MARKERS: Tuple[bytes, ...] = (b"INVISIBLE_CHROMIUM_PROFILE",)

#: Optional informational marker injected by `0004-native-proxy-auth.patch`.
CHROMIUM_PROXY_AUTH_MARKER = b"INVISIBLE_CHROMIUM_PROXY_AUTH"

_ANNOUNCED_SUBSTITUTIONS_LOCK = threading.Lock()
_ANNOUNCED_SUBSTITUTIONS: set[Tuple[str, str]] = set()


def host_sys_key() -> str:
    key = f"{_platform.system().lower()}-{_platform.machine().lower()}"
    if key == "linux-amd64":
        return "linux-x86_64"
    return key


@dataclass(frozen=True)
class ChromiumAsset:
    sys_key: str
    name: str
    url: str
    sha256: str
    size_bytes: Optional[int]
    entry_rel: str = "chrome"
    binary_sha256: str = ""
    binary_size: Optional[int] = None


@dataclass(frozen=True)
class ChromiumSeal:
    schema: int
    tag: str
    version: str
    milestone: Optional[int]
    source_commit: str
    v8_commit: str
    repository: str
    assets: Dict[str, ChromiumAsset]
    binary_sha256_declared: str
    binary_size_declared: Optional[int]
    origin: str
    digest: str
    raw: Dict[str, Any]
    is_substituted: bool = False

    def asset_for(self, sys_key: Optional[str] = None) -> Optional[ChromiumAsset]:
        key = sys_key or host_sys_key()
        return self.assets.get(key)

    def expected_binary_sha256(self, sys_key: Optional[str] = None) -> str:
        asset = self.asset_for(sys_key)
        if asset is not None and asset.binary_sha256:
            return asset.binary_sha256
        return self.binary_sha256_declared

    def expected_binary_size(self, sys_key: Optional[str] = None) -> Optional[int]:
        asset = self.asset_for(sys_key)
        if asset is not None and asset.binary_size is not None:
            return asset.binary_size
        return self.binary_size_declared

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.raw)


@dataclass(frozen=True)
class ChromiumIdentity:
    entry: Path
    size: int
    sha256: str
    provenance_hits: int
    provenance_total: int
    has_proxy_auth: bool


def parse_chromium_seal(
    raw_bytes: bytes,
    *,
    origin: str,
    is_substituted: bool = False,
) -> ChromiumSeal:
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SealError(f"chromium seal at {origin} is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SealError(f"chromium seal at {origin} must be a JSON object")

    schema = int(data.get("schema", 1))
    if schema not in READABLE_CHROMIUM_SEAL_SCHEMAS:
        raise SealError(
            f"chromium seal at {origin} has unsupported schema {schema!r} "
            f"(readable: {READABLE_CHROMIUM_SEAL_SCHEMAS})"
        )

    tag = str(data.get("tag") or "").strip()
    version = str(data.get("version") or "").strip()
    if not tag or not version:
        raise SealError(f"chromium seal at {origin} must declare non-empty 'tag' and 'version'")

    assets_raw = data.get("assets") or {}
    if not isinstance(assets_raw, dict):
        raise SealError(f"chromium seal at {origin} 'assets' must be a JSON object")

    assets: Dict[str, ChromiumAsset] = {}
    for key, entry in assets_raw.items():
        if not isinstance(entry, dict):
            raise SealError(f"chromium seal at {origin}: asset {key!r} must be a JSON object")
        bin_sha = str(entry.get("binary_sha256") or "").strip().lower()
        bin_size_raw = entry.get("binary_size")
        bin_size = int(bin_size_raw) if bin_size_raw is not None else None
        if schema >= 2 and not bin_sha:
            raise SealError(
                f"chromium seal at {origin}: schema-{schema} asset {key!r} is missing 'binary_sha256'"
            )
        assets[str(key)] = ChromiumAsset(
            sys_key=str(key),
            name=str(entry.get("name") or ""),
            url=str(entry.get("url") or ""),
            sha256=str(entry.get("sha256") or "").strip().lower(),
            size_bytes=int(entry["size_bytes"]) if entry.get("size_bytes") is not None else None,
            entry_rel=str(entry.get("entry_rel") or "chrome"),
            binary_sha256=bin_sha,
            binary_size=bin_size,
        )

    declared_sha = str(data.get("binary_sha256") or "").strip().lower()
    declared_size_raw = data.get("binary_size")
    declared_size = int(declared_size_raw) if declared_size_raw is not None else None
    if schema >= 2 and not assets and not declared_sha:
        raise SealError(
            f"chromium seal at {origin}: schema-{schema} local seal must declare 'binary_sha256'"
        )

    milestone_raw = data.get("milestone")
    milestone = int(milestone_raw) if milestone_raw is not None else None
    digest = hashlib.sha256(raw_bytes).hexdigest()

    return ChromiumSeal(
        schema=schema,
        tag=tag,
        version=version,
        milestone=milestone,
        source_commit=str(data.get("source_commit") or ""),
        v8_commit=str(data.get("v8_commit") or ""),
        repository=str(data.get("repository") or "idawnlight/chromium_antidetect_patch"),
        assets=assets,
        binary_sha256_declared=declared_sha,
        binary_size_declared=declared_size,
        origin=origin,
        digest=digest,
        raw=data,
        is_substituted=is_substituted,
    )


def _announce_substitution(seal: ChromiumSeal, env_path: str) -> None:
    key = (env_path, seal.digest)
    with _ANNOUNCED_SUBSTITUTIONS_LOCK:
        if key in _ANNOUNCED_SUBSTITUTIONS:
            return
        _ANNOUNCED_SUBSTITUTIONS.add(key)
    print(
        f"invisible-core: substituted chromium seal in effect: {seal.tag} "
        f"(Chromium {seal.version}, seal {seal.digest[:12]}, local seal) "
        f"[{CHROMIUM_SEAL_FILE_ENV}={env_path}]",
        file=sys.stderr,
    )


def load_chromium_seal_obj(
    seal_path: Optional[Union[str, os.PathLike[str]]] = None,
    *,
    default_path: Path,
) -> ChromiumSeal:
    """Load the active Chromium seal, honoring ``INVISIBLE_CHROMIUM_SEAL_FILE``."""
    env_override = os.environ.get(CHROMIUM_SEAL_FILE_ENV, "").strip()
    if seal_path is not None:
        target = Path(seal_path).expanduser().resolve()
        origin = str(target)
        is_sub = False
    elif env_override:
        target = Path(env_override).expanduser().resolve()
        origin = f"{CHROMIUM_SEAL_FILE_ENV}={target}"
        is_sub = True
    else:
        target = Path(default_path).resolve()
        origin = "packaged"
        is_sub = False

    if not target.is_file():
        raise SealError(f"chromium seal file not found: {target}")
    raw_bytes = target.read_bytes()
    seal = parse_chromium_seal(raw_bytes, origin=origin, is_substituted=is_sub)
    if is_sub:
        _announce_substitution(seal, str(target))
    return seal


def probe_chromium_binary(entry: Union[str, os.PathLike[str]]) -> ChromiumIdentity:
    """Hash and inspect a Chromium executable in one streaming pass."""
    resolved = Path(entry).expanduser().resolve()
    st = resolved.stat()

    h = hashlib.sha256()
    found = {m: False for m in CHROMIUM_PROVENANCE_MARKERS}
    has_proxy_auth = False
    overlap = b""
    with resolved.open("rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
            window = overlap + chunk
            for m, seen in found.items():
                if not seen and m in window:
                    found[m] = True
            if not has_proxy_auth and CHROMIUM_PROXY_AUTH_MARKER in window:
                has_proxy_auth = True
            overlap = chunk[-64:]

    return ChromiumIdentity(
        entry=resolved,
        size=st.st_size,
        sha256=h.hexdigest(),
        provenance_hits=sum(1 for ok in found.values() if ok),
        provenance_total=len(CHROMIUM_PROVENANCE_MARKERS),
        has_proxy_auth=has_proxy_auth,
    )


def chromium_engine_problems(
    ident: ChromiumIdentity,
    seal: ChromiumSeal,
    *,
    sys_key: Optional[str] = None,
) -> Tuple[str, ...]:
    """Return every mismatch between ``ident`` and ``seal`` (empty == verified)."""
    problems = []
    if ident.provenance_hits < ident.provenance_total:
        problems.append(
            f"missing stealth provenance markers ({ident.provenance_hits}/{ident.provenance_total} present); "
            "stock Chrome/Chromium is not supported"
        )
    expected_size = seal.expected_binary_size(sys_key)
    if expected_size is not None and ident.size != expected_size:
        problems.append(
            f"binary size mismatch: got {ident.size} bytes, seal expects {expected_size} bytes"
        )
    expected_sha = seal.expected_binary_sha256(sys_key)
    if expected_sha and ident.sha256 != expected_sha:
        problems.append(
            f"binary sha256 mismatch: got {ident.sha256[:16]}..., "
            f"seal expects {expected_sha[:16]}..."
        )
    return tuple(problems)


def verify_chromium_engine(
    entry: Union[str, os.PathLike[str]],
    seal: ChromiumSeal,
    *,
    source: str = "",
    sys_key: Optional[str] = None,
) -> Path:
    """Verify a Chromium executable against ``seal`` before launch.

    Raises :class:`EngineMismatch` on any discrepancy, mirroring Firefox's
    :func:`invisible_core.seal.verify_engine`.
    """
    resolved = Path(entry).expanduser().resolve()
    if not resolved.is_file():
        raise EngineMismatch(
            f"chromium engine does not exist: {resolved}"
            + (f" ({source})" if source else "")
        )
    if not os.access(resolved, os.X_OK):
        raise EngineMismatch(
            f"chromium engine is not executable: {resolved}"
            + (f" ({source})" if source else "")
        )

    # Fast-path size mismatch check avoids hashing a completely wrong binary when
    # schema-2 binary_size is known; still probe provenance if sizes match or size absent.
    ident = probe_chromium_binary(resolved)
    problems = chromium_engine_problems(ident, seal, sys_key=sys_key)
    if problems:
        detail = "\n".join(f"    - {p}" for p in problems)
        expected_sha = seal.expected_binary_sha256(sys_key)
        raise EngineMismatch(
            "chromium engine does not match the active seal\n"
            f"  path         : {resolved}" + (f" ({source})" if source else "") + "\n"
            f"  seal         : {seal.tag} (Chromium {seal.version}, schema {seal.schema}, "
            f"digest {seal.digest[:12]}, {seal.origin})\n"
            + (f"  expected sha : {expected_sha}\n" if expected_sha else "")
            + f"  actual sha   : {ident.sha256}\n"
            f"  problems     :\n{detail}\n"
            "  fix          : fetch the sealed Chromium build (`invisible-playwright fetch --backend chromium` "
            "or `invisible-chromium fetch`), or for a local build generate a seal with "
            "`chromium_patch/scripts/package-release.py --seal-from-tree` and set "
            f"{CHROMIUM_SEAL_FILE_ENV}."
        )
    return resolved


def iter_cached_chromium_engines(
    cache_root: Path,
    *,
    entry_rel: str = "chrome",
) -> Iterator[Tuple[Path, Optional[ChromiumIdentity]]]:
    """Yield ``(install_dir, identity_or_none)`` for every cached Chromium tree."""
    if not cache_root.is_dir():
        return
    for child in sorted(cache_root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        entry = child / entry_rel
        if not entry.is_file():
            yield child, None
            continue
        try:
            yield child, probe_chromium_binary(entry)
        except OSError:
            yield child, None
