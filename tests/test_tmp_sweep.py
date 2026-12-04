"""Orphaned `.tmp-<tag>-<pid>` trees are swept by their lock, and only those.

A download extracts into a directory named after its pid and, when it starts
again, removes only that one. A process killed during `verifying` or
`extracting` therefore left up to the whole tree behind, and nothing ever
looked at it again. The MCP server's prefetch made the case ordinary: a client
that closes the server during the first minute of its first session kills a
download in flight.

"In use" is the download's lock on `<tree>/.owner.lock`, never its pid: a cache
shared by processes of different PID namespaces cannot see their pids, and a
sweep that asked the pid removed a download in flight (the same defect as the
session directories, wrapper issue #635). The known-bad half matters as much as
the sweep: a live download's tree, this process's own and a tree with no lock
file must all survive.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from invisible_core._owned_dirs import LOCK_NAME, hold_dir, release_owned_dir
from invisible_core.download import sweep_orphaned_tmp

pytestmark = pytest.mark.unit

_CHILD = textwrap.dedent("""
    import sys
    from invisible_core._owned_dirs import hold_dir
    from pathlib import Path
    tree = Path(sys.argv[1]) / (".tmp-firefox-27-%d" % __import__("os").getpid())
    (tree / "firefox").mkdir(parents=True)
    (tree / "firefox" / "omni.ja").write_bytes(b"half-extracted")
    hold_dir(tree)
    print(tree, flush=True)
    sys.stdin.readline()
""")


def _tree(root: Path, name: str) -> Path:
    d = root / name
    (d / "firefox").mkdir(parents=True)
    (d / "firefox" / "omni.ja").write_bytes(b"half-extracted")
    return d


def _downloading(root: Path):
    """A child process in the middle of a download: its staging tree under
    `root`, held by its lock. Returns (process, tree)."""
    child = subprocess.Popen([sys.executable, "-c", _CHILD, str(root)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    return child, Path(child.stdout.readline().strip())


def _end(child):
    if child.poll() is None:
        child.kill()
    child.wait()
    child.stdin.close()
    child.stdout.close()


def test_a_download_in_flight_is_kept_whatever_its_pid_looks_like(tmp_path):
    """⛔ KNOWN-BAD: the sweep asked the pid, which a process of another PID
    namespace cannot see. The child holds its tree's lock, and the sweep never
    looks at its pid."""
    child, tree = _downloading(tmp_path)
    try:
        assert sweep_orphaned_tmp(tmp_path) == []
        assert (tree / "firefox" / "omni.ja").exists(), "a download in flight was swept"
        assert (tree / LOCK_NAME).is_file()
    finally:
        _end(child)


def test_a_killed_downloads_tree_is_removed(tmp_path):
    child, tree = _downloading(tmp_path)
    child.kill()
    child.wait()
    child.stdin.close()
    child.stdout.close()

    assert sweep_orphaned_tmp(tmp_path) == [tree]
    assert not tree.exists()


def test_a_tree_with_no_lock_file_is_never_touched_whatever_its_pid(tmp_path):
    """Left by a core from before the lock, or anything else: kept, a dead pid
    in its name or not."""
    old = _tree(tmp_path, ".tmp-firefox-27-999999")
    engine = _tree(tmp_path, "firefox-27_151.0_20260904160921")
    odd = _tree(tmp_path, ".tmp-notapid")
    stray_file = tmp_path / ".tmp-firefox-27-777"
    stray_file.write_bytes(b"a file, not a tree")

    assert sweep_orphaned_tmp(tmp_path) == []
    assert old.exists() and engine.exists() and odd.exists() and stray_file.exists()


def test_this_processs_own_tree_is_kept_while_it_holds_it(tmp_path):
    mine = _tree(tmp_path, ".tmp-firefox-27-%d" % os.getpid())
    hold_dir(mine)
    try:
        assert sweep_orphaned_tmp(tmp_path) == []
        assert mine.exists()
    finally:
        release_owned_dir(mine)


def test_a_missing_root_is_not_an_error(tmp_path):
    assert sweep_orphaned_tmp(tmp_path / "nowhere") == []
