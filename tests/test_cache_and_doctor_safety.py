"""Regression tests for cache cleanup safety, concurrent install locking, and doctor --deep verdicts."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
import threading
import zipfile
from pathlib import Path

import pytest
import responses

from invisible_core import __main__ as doctor
from invisible_core import download
from invisible_core.constants import RELEASE_URL_TEMPLATE
from invisible_core.seal import (
    DEFAULT_ENTRY_REL,
    JUGGLER_ENTRIES,
    Asset,
    Seal,
    read_stamp,
    resource_root,
    write_stamp,
)


SEAL_TAG = "firefox-162.0-r1"
SEAL_VERSION = "162.0"
SEAL_BUILD = "20261209060000"
SEAL_COMMIT = "096d7b895909cecb8d8b5fbe66e654f0fcdd5060"


def _build_engine_tree(
    root: Path,
    *,
    version: str = SEAL_VERSION,
    build_id: str = SEAL_BUILD,
    commit: str = SEAL_COMMIT,
    with_omni: bool = True,
) -> Path:
    entry = root / DEFAULT_ENTRY_REL["linux"]
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_bytes(b"#!/bin/sh\nexit 0\n")
    entry.chmod(0o755)
    res = resource_root(entry)
    res.mkdir(parents=True, exist_ok=True)
    (res / "application.ini").write_text(
        f"[App]\nVendor=Mozilla\nName=Firefox\nVersion={version}\n"
        f"BuildID={build_id}\nSourceStamp={commit}\n",
        encoding="utf-8",
    )
    (res / "platform.ini").write_text(
        f"[Build]\nBuildID={build_id}\nMilestone={version}\nSourceStamp={commit}\n",
        encoding="utf-8",
    )
    if with_omni:
        with zipfile.ZipFile(res / "omni.ja", "w") as zf:
            for member in JUGGLER_ENTRIES:
                zf.writestr(member, "// stealthfox\n")
    else:
        for member in JUGGLER_ENTRIES:
            p = res / member
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("// stealthfox\n", encoding="utf-8")
    return entry


def _make_linux_archive(tmp_path: Path, *, with_omni: bool = True) -> tuple[Seal, str, bytes]:
    staging = tmp_path / "src_tree"
    entry = _build_engine_tree(staging, with_omni=with_omni)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for item in sorted(staging.rglob("*")):
            tf.add(item, arcname=item.relative_to(staging).as_posix())
    archive_bytes = buf.getvalue()
    omni_sha = ""
    if with_omni:
        omni_sha = hashlib.sha256((resource_root(entry) / "omni.ja").read_bytes()).hexdigest()
    asset_name = f"{SEAL_TAG}-linux-x86_64.tar.gz"
    asset = Asset(
        platform="linux",
        arch="x86_64",
        name=asset_name,
        sha256=hashlib.sha256(archive_bytes).hexdigest(),
        size=len(archive_bytes),
        entry_rel=DEFAULT_ENTRY_REL["linux"],
        omni_sha256=omni_sha,
        build_id=SEAL_BUILD,
    )
    seal = Seal(
        tag=SEAL_TAG,
        upstream_version=SEAL_VERSION,
        source_commit=SEAL_COMMIT,
        playwright_min="1.50.0",
        playwright_max="1.99.0",
        assets={"linux-x86_64": asset},
        digest="a" * 64,
        origin="test",
    )
    return seal, asset_name, archive_bytes


@pytest.fixture
def isolated_cache(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv("INVISIBLE_PLAYWRIGHT_CACHE_DIR", str(cache))
    monkeypatch.delenv("INVISIBLE_PLAYWRIGHT_ENGINE_DIR", raising=False)
    return cache


def test_clear_cache_preserves_unrelated_and_backup_dirs_and_reports_only_deleted(isolated_cache, monkeypatch):
    valid = isolated_cache / f"{SEAL_TAG}_{SEAL_VERSION}_{SEAL_BUILD}"
    _build_engine_tree(valid)

    damaged = isolated_cache / f"{SEAL_TAG}_162.0_20261209050000"
    (damaged / "firefox").mkdir(parents=True)
    (damaged / "firefox" / "application.ini").write_text("corrupted", encoding="utf-8")

    backup = isolated_cache / f"{SEAL_TAG}_backup"
    backup.mkdir()
    (backup / "notes.txt").write_text("keep me", encoding="utf-8")

    unrelated = isolated_cache / "other-data"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("user data", encoding="utf-8")

    # 1. Intercept deletion to verify failed removal is NOT reported as removed.
    real_rmtree = shutil.rmtree
    blocked = []
    monkeypatch.setattr(download.shutil, "rmtree", lambda p, *a, **kw: blocked.append(Path(p)))
    reported = download.clear_cache(SEAL_TAG)
    assert reported == []
    assert sorted(p.name for p in blocked) == sorted([valid.name, damaged.name])
    assert valid.exists() and damaged.exists() and backup.exists() and unrelated.exists()

    # 2. Real tag-scoped clear removes valid and damaged trees, spares backup & unrelated.
    monkeypatch.setattr(download.shutil, "rmtree", real_rmtree)
    removed = sorted(p.name for p in download.clear_cache(SEAL_TAG))
    assert removed == sorted([valid.name, damaged.name])
    assert not valid.exists() and not damaged.exists()
    assert backup.exists() and (backup / "notes.txt").exists()
    assert unrelated.exists() and (unrelated / "keep.txt").exists()

    # 3. Full clear removes other engine trees, still spares backup & unrelated user dirs.
    older = isolated_cache / "firefox-161.0.1-r2_161.0.1_20261207060000"
    _build_engine_tree(older, version="161.0.1", build_id="20261207060000")
    removed_all = [p.name for p in download.clear_cache(everything=True)]
    assert removed_all == [older.name]
    assert not older.exists()
    assert backup.exists() and unrelated.exists()


@responses.activate
def test_concurrent_installer_does_not_delete_winning_installation(isolated_cache, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(download.platform, "machine", lambda: "x86_64")
    seal, asset_name, archive_bytes = _make_linux_archive(tmp_path)
    url = RELEASE_URL_TEMPLATE.format(tag=seal.tag, asset=asset_name)
    responses.add(responses.GET, url, body=archive_bytes, status=200)
    responses.add(responses.GET, url, body=archive_bytes, status=200)

    version_dir = download.cache_dir_for_seal(seal)
    real_extract = download._extract
    winner_marker = version_dir / ".winner-marker"
    winner_ran = {"done": False}

    def extract_with_concurrent_winner(archive_path, dest):
        real_extract(archive_path, dest)
        if not winner_ran["done"]:
            winner_ran["done"] = True
            # Simulate a second installer completing while the first was extracting.
            got_winner = download.ensure_binary(seal=seal)
            assert got_winner.exists()
            winner_marker.write_text("winner-intact", encoding="utf-8")

    monkeypatch.setattr(download, "_extract", extract_with_concurrent_winner)

    got = download.ensure_binary(seal=seal)
    assert got == version_dir / DEFAULT_ENTRY_REL["linux"]
    assert got.exists()
    assert winner_marker.exists(), "loser installer deleted the winner's completed directory"
    assert winner_marker.read_text(encoding="utf-8") == "winner-intact"
    assert not [p for p in isolated_cache.iterdir() if p.name.startswith(".tmp-")]


@responses.activate
def test_multithread_ensure_binary_downloads_once_and_preserves_tree(isolated_cache, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(download.platform, "machine", lambda: "x86_64")
    seal, asset_name, archive_bytes = _make_linux_archive(tmp_path)
    url = RELEASE_URL_TEMPLATE.format(tag=seal.tag, asset=asset_name)
    responses.add(responses.GET, url, body=archive_bytes, status=200)

    results: list[Path] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def worker():
        try:
            barrier.wait(timeout=5.0)
            results.append(download.ensure_binary(seal=seal))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)

    assert not errors, errors
    assert len(results) == 2 and results[0] == results[1]
    archive_downloads = [c for c in responses.calls if c.request.url == url]
    assert len(archive_downloads) == 1, "cross-thread lock should avoid duplicate downloads"


@responses.activate
def test_failed_replace_restores_previous_version_dir(isolated_cache, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(download.platform, "machine", lambda: "x86_64")
    seal, asset_name, archive_bytes = _make_linux_archive(tmp_path)
    url = RELEASE_URL_TEMPLATE.format(tag=seal.tag, asset=asset_name)
    responses.add(responses.GET, url, body=archive_bytes, status=200)

    version_dir = download.cache_dir_for_seal(seal)
    version_dir.mkdir(parents=True)
    sentinel = version_dir / "previous-state.txt"
    sentinel.write_text("prior", encoding="utf-8")

    real_replace = os.replace

    def fail_commit(src, dst, *a, **kw):
        if Path(src).name.startswith(".tmp-") and Path(dst) == version_dir:
            raise OSError(13, "Simulated replace failure")
        return real_replace(src, dst, *a, **kw)

    monkeypatch.setattr(download.os, "replace", fail_commit)

    with pytest.raises(RuntimeError, match="could not move the verified download into place"):
        download.ensure_binary(seal=seal)

    assert sentinel.exists(), "existing destination was not restored after replace failure"
    assert sentinel.read_text(encoding="utf-8") == "prior"


def test_doctor_deep_mismatch_fails_verdict_and_triggers_fix(isolated_cache, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(download.platform, "machine", lambda: "x86_64")
    seal, asset_name, _archive_bytes = _make_linux_archive(tmp_path, with_omni=True)
    version_dir = download.cache_dir_for_seal(seal)
    entry = _build_engine_tree(version_dir, with_omni=True)
    write_stamp(version_dir, seal, asset=asset_name, asset_sha256=seal.assets["linux-x86_64"].sha256, adopted=False)

    monkeypatch.setattr(doctor, "active_seal", lambda: seal)
    monkeypatch.setattr(doctor, "_package_section", lambda: (["  ok"], [], []))

    # Simulate omni.ja content mismatch in memory without corrupting archive.
    monkeypatch.setattr(download, "_sha256_file", lambda _p: "0" * 64)

    rc = doctor.main(["doctor", "--deep"])
    out = capsys.readouterr().out
    assert "omni.ja CONTENT MISMATCH" in out
    assert "verdict   : 1 problem: the sealed engine" in out
    assert rc == doctor.EXIT_PROBLEM

    # --deep --fix repairs the engine and re-runs the deep check.
    repaired_calls: list[str] = []

    def fake_ensure(seal=None, status=None):
        repaired_calls.append("ensure")
        _build_engine_tree(version_dir, with_omni=True)
        write_stamp(version_dir, seal, asset=asset_name, asset_sha256=seal.assets["linux-x86_64"].sha256, adopted=False)
        monkeypatch.setattr(download, "_sha256_file", lambda _p: seal.assets["linux-x86_64"].omni_sha256)
        return entry

    monkeypatch.setattr(doctor, "ensure_binary", fake_ensure)
    rc_fix = doctor.main(["doctor", "--deep", "--fix"])
    out_fix = capsys.readouterr().out
    assert repaired_calls == ["ensure"]
    assert "omni.ja OK" in out_fix
    assert "engine repaired:" in out_fix
    assert rc_fix == doctor.EXIT_OK


def test_doctor_deep_missing_omni_and_foreign_tree_isolation(isolated_cache, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(download.platform, "machine", lambda: "x86_64")
    seal, asset_name, _ = _make_linux_archive(tmp_path, with_omni=True)
    version_dir = download.cache_dir_for_seal(seal)
    entry = _build_engine_tree(version_dir, with_omni=True)
    write_stamp(version_dir, seal, asset=asset_name, asset_sha256=seal.assets["linux-x86_64"].sha256, adopted=False)

    # Foreign older version in cache should not fail active seal deep verdict.
    foreign = isolated_cache / "firefox-161.0.1-r2_161.0.1_20261207060000"
    _build_engine_tree(foreign, version="161.0.1", build_id="20261207060000", with_omni=True)

    monkeypatch.setattr(doctor, "active_seal", lambda: seal)
    monkeypatch.setattr(doctor, "_package_section", lambda: (["  ok"], [], []))

    rc_ok = doctor.main(["doctor", "--deep"])
    out_ok = capsys.readouterr().out
    assert "verdict   : OK" in out_ok
    assert rc_ok == doctor.EXIT_OK

    # Removing omni.ja from active tree (leaving loose juggler so engine_status passes) fails --deep.
    (resource_root(entry) / "omni.ja").unlink()
    for member in JUGGLER_ENTRIES:
        p = resource_root(entry) / member
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("// stealthfox\n", encoding="utf-8")

    rc_missing = doctor.main(["doctor", "--deep"])
    out_missing = capsys.readouterr().out
    assert "omni.ja MISSING" in out_missing
    assert rc_missing == doctor.EXIT_PROBLEM
