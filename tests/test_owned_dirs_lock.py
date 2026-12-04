"""A session's directories are "in use" by a lock, never by pid visibility.

Two processes in different PID namespaces that share the temporary directory
cannot see each other's pids; a sweep that asked the pid removed a live
session's profile (wrapper issue #635: Firefox then reports "Could not find
profile folder"). The owner now holds an OS lock on ``<dir>/.owner.lock`` for
the life of the directory, which the OS drops at any death, SIGKILL included,
and the sweep asks the lock.

The owner in these tests is a real child process. The sweep never looks at its
pid, so a child whose pid the parent could not see behaves as the child here.
"""
from __future__ import annotations

import errno
import logging
import os
import pathlib
import shutil
import textwrap
import threading

import pytest
from _owner_process import kill, start

from invisible_core import _owned_dirs
from invisible_core._owned_dirs import (LOCK_NAME, owned_dir, release_owned_dir,
                                        sweep_owned_dirs)
from invisible_core.juggler._profile import remove_profile

pytestmark = pytest.mark.unit

PREFIX = "owned_lock_test_"

_CHILD = textwrap.dedent("""
    import sys
    from invisible_core._owned_dirs import owned_dir
    print(owned_dir(sys.argv[1]), flush=True)
    sys.stdin.readline()
""")


@pytest.fixture
def root(tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def _spawn_owner(root):
    """A child that makes an owned directory under `root` and holds it until
    its stdin closes. Returns (process, pid of the interpreter that holds the
    directory, directory)."""
    env = dict(os.environ, TMP=str(root), TEMP=str(root), TMPDIR=str(root))
    child, pid = start(_CHILD, PREFIX, env=env)
    return child, pid, pathlib.Path(child.stdout.readline().strip())


def test_a_live_owner_whose_pid_cannot_be_seen_keeps_its_directory(root):
    """⛔ KNOWN-BAD (wrapper issue #635): the sweep asked the pid. The child is
    alive and holds its directory; a sweep that sees no such pid at all (what a
    process in another PID namespace sees) must still leave it."""
    child, pid, directory = _spawn_owner(root)
    try:
        assert sweep_owned_dirs((PREFIX,), str(root)) == []
        assert directory.is_dir(), "a live session's directory was swept"
        assert (directory / LOCK_NAME).is_file()
    finally:
        kill(child, pid)


def test_a_killed_owner_s_directory_is_swept(root):
    """The OS drops the lock at a kill (TerminateProcess on Windows), so the
    next sweep removes what the dead owner left (B268)."""
    child, pid, directory = _spawn_owner(root)
    (directory / "places.sqlite").write_bytes(b"x")
    kill(child, pid)

    assert sweep_owned_dirs((PREFIX,), str(root)) == [str(directory)]
    assert not directory.exists()


def test_the_process_that_is_killed_is_the_one_that_holds_the_lock(root):
    """In a venv on Windows `sys.executable` is a launcher in front of the
    interpreter, and `Popen.pid` is the launcher's: killing it leaves the
    interpreter holding the lock for a moment. The directory is named after the
    pid of the interpreter that made it, so that name says which process holds
    the lock; that process is the one the helper kills, and the lock is free
    when the helper returns."""
    child, pid, directory = _spawn_owner(root)
    try:
        assert directory.name.startswith(f"{PREFIX}{pid}_"), (
            f"{directory.name} is held by another process than {pid}, the one that is killed")
        assert not _owned_dirs._owner_gone(str(directory)), "the lock is not held while the owner lives"
    finally:
        kill(child, pid)
    assert _owned_dirs._owner_gone(str(directory)), "the lock is still held after the owner was killed"


def test_a_directory_with_no_lock_file_is_never_touched(root):
    """Made by a release before the lock, or by anything else: never removed,
    whatever pid its name carries."""
    names = [f"{PREFIX}4242_old", f"{PREFIX}99999999_old", f"{PREFIX}nopid"]
    for name in names:
        (root / name).mkdir()
        (root / name / "places.sqlite").write_bytes(b"x")

    assert sweep_owned_dirs((PREFIX,), str(root)) == []
    assert all((root / n / "places.sqlite").exists() for n in names)


def test_a_lock_file_still_being_made_is_left(root):
    """The owner writes its byte after it holds the lock: a lock file with no
    byte is a directory being made, not an owner that is gone."""
    d = root / f"{PREFIX}4242_new"
    d.mkdir()
    (d / LOCK_NAME).write_bytes(b"")

    assert sweep_owned_dirs((PREFIX,), str(root)) == []
    assert d.is_dir()


def test_our_own_directory_is_skipped_and_release_then_remove_works(root):
    mine = owned_dir(PREFIX)
    try:
        assert pathlib.Path(mine).parent == root
        assert pathlib.Path(mine).name.startswith(f"{PREFIX}{os.getpid()}_")
        assert sweep_owned_dirs((PREFIX,), str(root)) == []
        assert os.path.isdir(mine)
    finally:
        release_owned_dir(mine)
    # Released, the lock file closed: the directory goes (Windows cannot delete
    # an open file). With the owner gone from the registry it is also sweepable.
    assert sweep_owned_dirs((PREFIX,), str(root)) == [mine]
    assert not os.path.exists(mine)


def test_remove_profile_on_our_directory_leaves_nothing(root):
    mine = owned_dir(PREFIX)
    (pathlib.Path(mine) / "cookies.sqlite").write_bytes(b"x")

    remove_profile(mine)

    assert os.listdir(root) == []
    remove_profile(mine)                      # twice is harmless, and never raises


def test_a_profile_the_caller_named_has_no_lock_and_is_untouched_by_the_sweep(root):
    theirs = root / f"{PREFIX}4242_theirs"
    theirs.mkdir()

    assert not (theirs / LOCK_NAME).exists()
    assert sweep_owned_dirs((PREFIX,), str(root)) == []
    assert theirs.is_dir()


def _filesystem_without_locks(monkeypatch, code):
    """The lock call of a mount that refuses locks (some NFS and FUSE mounts)."""
    def refuse(*args):
        raise OSError(code, os.strerror(code))
    # The system call itself refuses, as the mount's does.
    if _owned_dirs._WINDOWS:
        monkeypatch.setattr(_owned_dirs.msvcrt, "locking", refuse)
    else:
        monkeypatch.setattr(_owned_dirs.fcntl, "flock", refuse)
    monkeypatch.setattr(_owned_dirs, "_refusal_logged", threading.Event(), raising=False)


@pytest.mark.parametrize("code", [errno.ENOLCK, errno.EOPNOTSUPP], ids=["ENOLCK", "EOPNOTSUPP"])
def test_a_filesystem_that_gives_no_lock_leaves_the_directory_unheld(root, monkeypatch, caplog, code):
    """A directory just made cannot be held by anyone else, so a refused lock
    there is the filesystem's: the session starts, the directory carries no lock
    file, is not held and is never swept, and the refusal is logged once."""
    _filesystem_without_locks(monkeypatch, code)

    with caplog.at_level(logging.DEBUG, logger=_owned_dirs.__name__):
        mine = owned_dir(PREFIX)

    assert os.path.isdir(mine)
    assert not (pathlib.Path(mine) / LOCK_NAME).exists(), "the lock file was left behind"
    assert _owned_dirs._key(mine) not in _owned_dirs._held
    assert sweep_owned_dirs((PREFIX,), str(root)) == []
    assert os.path.isdir(mine), "a directory with no lock file was swept"
    lines = [r for r in caplog.records if r.name == _owned_dirs.__name__ and r.levelno == logging.DEBUG]
    assert len(lines) == 1 and mine in lines[0].getMessage() and os.strerror(code) in lines[0].getMessage()
    release_owned_dir(mine)                    # never raises on a directory that is not held
    shutil.rmtree(mine)


def test_the_refusal_of_the_filesystem_is_logged_once_per_process(root, monkeypatch, caplog):
    _filesystem_without_locks(monkeypatch, errno.ENOLCK)

    with caplog.at_level(logging.DEBUG, logger=_owned_dirs.__name__):
        first, second = owned_dir(PREFIX), owned_dir(PREFIX)

    assert len([r for r in caplog.records if r.name == _owned_dirs.__name__]) == 1
    assert os.path.isdir(first) and os.path.isdir(second)


def test_a_lock_that_fails_for_another_reason_than_the_lock_is_still_an_error(root, monkeypatch):
    """Only an OSError of the lock call is the filesystem's; a failure to write
    the byte of a lock that was taken still raises, with the directory removed."""
    real_open = open

    class _F:
        def __init__(self, f):
            self._f = f
        def write(self, b):
            raise OSError(errno.EIO, "disk")
        def __getattr__(self, name):
            return getattr(self._f, name)

    monkeypatch.setattr(_owned_dirs, "open", lambda *a, **k: _F(real_open(*a, **k)), raising=False)

    with pytest.raises(OSError):
        owned_dir(PREFIX)
    assert os.listdir(root) == [], "the directory was left behind"
