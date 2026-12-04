"""`python -m invisible_core.juggler._gen_protocol` writes only into a source checkout.

KNOWN-BAD. `--out` defaulted to `Path(__file__).with_name("protocol.py")`, so a
run of the INSTALLED core overwrote protocol.py inside site-packages. Now the
default exists only when the generator's own location is a checkout (a core
pyproject.toml three levels above the package folder); from an installed
package a write without --out is refused (exit 2), and so is an explicit --out
inside site-packages or dist-packages. `--check` writes nothing and is unchanged.
"""
from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit
GENERATOR = pathlib.Path(__file__).resolve().parent.parent / "src" / "invisible_core" / "juggler" / "_gen_protocol.py"

STUB = """const Browser = {
  methods: {
    'close': {
      params: {},
    },
  },
};
"""


def _copy_generator(package_dir: pathlib.Path) -> pathlib.Path:
    package_dir.mkdir(parents=True)
    target = package_dir / "_gen_protocol.py"
    shutil.copy(GENERATOR, target)
    return target


def _run(generator: pathlib.Path, tmp_path: pathlib.Path, *args: str):
    proto = tmp_path / "Protocol.js"
    proto.write_text(STUB, encoding="utf-8")
    return subprocess.run([sys.executable, str(generator), "--proto", str(proto), *args],
                          capture_output=True, text=True, cwd=str(tmp_path))


def _installed(tmp_path):
    site = tmp_path / "venv" / "Lib" / "site-packages"
    return site, _copy_generator(site / "invisible_core" / "juggler")


def _checkout(tmp_path):
    repo = tmp_path / "repo"
    (repo / "pyproject.toml").parent.mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "invisible_core"\n', encoding="utf-8")
    return repo, _copy_generator(repo / "src" / "invisible_core" / "juggler")


def test_from_an_installed_package_no_default_output_is_written(tmp_path):
    site, gen = _installed(tmp_path)
    r = _run(gen, tmp_path)
    written = [p for p in site.rglob("protocol.py")]
    assert not written, "wrote into the installed package: %s\n%s" % (written, r.stdout + r.stderr)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--out <repo>/src/invisible_core/juggler/protocol.py" in r.stderr and "installed package" in r.stderr
    assert "Rule:" in r.stderr


def test_an_explicit_out_inside_site_packages_is_refused(tmp_path):
    site, gen = _installed(tmp_path)
    out = site / "invisible_core" / "juggler" / "protocol.py"
    r = _run(gen, tmp_path, "--out", str(out))
    assert not out.exists(), "wrote into site-packages: %s" % (r.stdout + r.stderr)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "site-packages" in r.stderr


def test_an_explicit_out_outside_site_packages_works_from_an_installed_package(tmp_path):
    _, gen = _installed(tmp_path)
    out = tmp_path / "elsewhere" / "protocol.py"
    r = _run(gen, tmp_path, "--out", str(out))
    assert r.returncode == 0, r.stdout + r.stderr
    assert out.is_file()


def test_from_a_checkout_the_default_writes_the_repository_file(tmp_path):
    repo, gen = _checkout(tmp_path)
    r = _run(gen, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (repo / "src" / "invisible_core" / "juggler" / "protocol.py").is_file()


def test_check_writes_nothing_from_an_installed_package(tmp_path):
    site, gen = _installed(tmp_path)
    r = _run(gen, tmp_path, "--check")
    assert not list(site.rglob("protocol.py"))
    assert "MISSING" in r.stdout and r.returncode == 1, r.stdout + r.stderr
