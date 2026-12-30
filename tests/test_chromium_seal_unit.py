"""Unit tests for shared Chromium pre-launch seal & provenance verification."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from invisible_core.chromium_seal import (
    CHROMIUM_SEAL_FILE_ENV,
    chromium_engine_problems,
    iter_cached_chromium_engines,
    load_chromium_seal_obj,
    parse_chromium_seal,
    probe_chromium_binary,
    verify_chromium_engine,
)
from invisible_core.seal import EngineMismatch, SealError


def _make_fake_chrome(path: Path, body: bytes = b"#!/bin/sh\n# INVISIBLE_CHROMIUM_PROFILE\nexit 0\n") -> tuple[Path, str, int]:
    path.write_bytes(body)
    path.chmod(0o755)
    return path, hashlib.sha256(body).hexdigest(), len(body)


def _schema2_seal_bytes(
    *,
    tag: str = "chromium-159.0.8154.112-r2",
    version: str = "159.0.8154.112",
    binary_sha256: str,
    binary_size: int,
    as_asset: bool = True,
) -> bytes:
    if as_asset:
        payload = {
            "schema": 2,
            "engine": "chromium",
            "tag": tag,
            "version": version,
            "milestone": 159,
            "source_commit": "a" * 40,
            "v8_commit": "b" * 40,
            "repository": "idawnlight/chromium_antidetect_patch",
            "assets": {
                "linux-x86_64": {
                    "name": "chromium-test.tar.gz",
                    "url": "https://example.invalid/chromium-test.tar.gz",
                    "size_bytes": 1234,
                    "sha256": "c" * 64,
                    "binary_size": binary_size,
                    "binary_sha256": binary_sha256,
                    "entry_rel": "chrome",
                }
            },
        }
    else:
        payload = {
            "schema": 2,
            "engine": "chromium",
            "tag": tag,
            "version": version,
            "binary_sha256": binary_sha256,
            "binary_size": binary_size,
            "assets": {},
        }
    return json.dumps(payload).encode("utf-8")


def test_verify_chromium_engine_accepts_matching_patched_binary(tmp_path: Path) -> None:
    chrome, sha, size = _make_fake_chrome(tmp_path / "chrome")
    seal = parse_chromium_seal(
        _schema2_seal_bytes(binary_sha256=sha, binary_size=size),
        origin="unit-test",
    )
    assert verify_chromium_engine(chrome, seal, sys_key="linux-x86_64") == chrome.resolve()


def test_verify_chromium_engine_accepts_local_tree_seal(tmp_path: Path) -> None:
    chrome, sha, size = _make_fake_chrome(tmp_path / "chrome")
    seal = parse_chromium_seal(
        _schema2_seal_bytes(binary_sha256=sha, binary_size=size, as_asset=False),
        origin="local-seal",
    )
    assert verify_chromium_engine(chrome, seal, sys_key="linux-x86_64") == chrome.resolve()


def test_verify_chromium_engine_refuses_stock_binary_without_provenance(tmp_path: Path) -> None:
    stock, sha, size = _make_fake_chrome(tmp_path / "stock-chrome", body=b"#!/bin/sh\necho stock\n")
    seal = parse_chromium_seal(
        _schema2_seal_bytes(binary_sha256=sha, binary_size=size),
        origin="unit-test",
    )
    with pytest.raises(EngineMismatch, match="provenance"):
        verify_chromium_engine(stock, seal, sys_key="linux-x86_64")


def test_verify_chromium_engine_refuses_tampered_sha256_and_size(tmp_path: Path) -> None:
    chrome, sha, size = _make_fake_chrome(tmp_path / "chrome")
    seal = parse_chromium_seal(
        _schema2_seal_bytes(binary_sha256=sha, binary_size=size),
        origin="unit-test",
    )
    other, _, _ = _make_fake_chrome(
        tmp_path / "other-chrome",
        body=b"#!/bin/sh\n# INVISIBLE_CHROMIUM_PROFILE\n# tampered\nexit 0\n",
    )
    with pytest.raises(EngineMismatch, match="binary sha256 mismatch"):
        verify_chromium_engine(other, seal, sys_key="linux-x86_64")


def test_verify_chromium_engine_refuses_non_executable_or_missing(tmp_path: Path) -> None:
    chrome, sha, size = _make_fake_chrome(tmp_path / "chrome")
    seal = parse_chromium_seal(
        _schema2_seal_bytes(binary_sha256=sha, binary_size=size),
        origin="unit-test",
    )
    with pytest.raises(EngineMismatch, match="does not exist"):
        verify_chromium_engine(tmp_path / "missing-chrome", seal, sys_key="linux-x86_64")
    if os.name != "nt":
        chrome.chmod(0o644)
        with pytest.raises(EngineMismatch, match="not executable"):
            verify_chromium_engine(chrome, seal, sys_key="linux-x86_64")


def test_schema2_requires_binary_sha256() -> None:
    bad = json.dumps(
        {
            "schema": 2,
            "tag": "chromium-test-r1",
            "version": "159.0.8154.112",
            "assets": {"linux-x86_64": {"sha256": "a" * 64}},
        }
    ).encode("utf-8")
    with pytest.raises(SealError, match="binary_sha256"):
        parse_chromium_seal(bad, origin="bad")


def test_load_chromium_seal_honors_env_override_and_announces(tmp_path: Path, monkeypatch, capsys) -> None:
    chrome, sha, size = _make_fake_chrome(tmp_path / "chrome")
    default_seal = tmp_path / "default-seal.json"
    default_seal.write_bytes(_schema2_seal_bytes(tag="chromium-default-r1", binary_sha256="0" * 64, binary_size=1))
    override_seal = tmp_path / "override-seal.json"
    override_seal.write_bytes(_schema2_seal_bytes(tag="chromium-local-r2", binary_sha256=sha, binary_size=size, as_asset=False))

    monkeypatch.setenv(CHROMIUM_SEAL_FILE_ENV, str(override_seal))
    seal = load_chromium_seal_obj(default_path=default_seal)
    assert seal.tag == "chromium-local-r2"
    assert seal.is_substituted is True
    err = capsys.readouterr().err
    assert "substituted chromium seal in effect" in err
    assert verify_chromium_engine(chrome, seal, sys_key="linux-x86_64") == chrome.resolve()


def test_iter_cached_chromium_engines_reports_good_and_stale(tmp_path: Path) -> None:
    good_dir = tmp_path / "chromium-good-r2"
    good_dir.mkdir()
    _, sha, size = _make_fake_chrome(good_dir / "chrome")
    stale_dir = tmp_path / "chromium-stale-r1"
    stale_dir.mkdir()
    _make_fake_chrome(stale_dir / "chrome", body=b"#!/bin/sh\necho old\n")
    broken_dir = tmp_path / "chromium-broken"
    broken_dir.mkdir()

    seal = parse_chromium_seal(_schema2_seal_bytes(binary_sha256=sha, binary_size=size), origin="unit")
    found = dict((d.name, ident) for d, ident in iter_cached_chromium_engines(tmp_path))
    assert found["chromium-broken"] is None
    assert chromium_engine_problems(found["chromium-good-r2"], seal, sys_key="linux-x86_64") == ()
    assert chromium_engine_problems(found["chromium-stale-r1"], seal, sys_key="linux-x86_64") != ()
    assert probe_chromium_binary(good_dir / "chrome").sha256 == sha
