"""Directories a process makes for one session, and the lock that says they
are in use.

A session removes its own directories when it ends; one whose owner was killed
never does (B268: measured, a SIGKILLed owner left its 23 MB profile and the
cookie directory of its display behind, and nothing ever looked at them again).
A dead process cannot clean up, so the next one does - and only for what is
provably nobody's.

"In use" is a lock, never a pid. Every directory made here holds a
``.owner.lock`` file, and its owner keeps an exclusive OS lock on it (POSIX
``flock``, Windows ``msvcrt.locking`` on one byte) from the moment the
directory exists until it removes the directory. The OS drops that lock when
the process ends in any way, SIGKILL included, so a lock that can be taken is
an owner that is gone, and one that cannot is an owner at work. A pid says
none of this: two processes in different PID namespaces that share the
temporary directory (a sandbox, ``unshare -p``, two containers with one bound
``/tmp``) cannot see each other's pids, and a sweep that asked the pid removed
a live session's profile. The lock lives on the file, which both namespaces
see. The pid in the name, ``<prefix><pid>_<random>``, is a label for a person
reading the directory and nothing else.

A directory without a ``.owner.lock`` is never touched: it was not made by this
rule, and leaving it costs disk only. That includes a directory on a filesystem
that gives no lock (some NFS and FUSE mounts refuse ``flock`` with ``ENOLCK`` or
``EOPNOTSUPP``): a directory made here has just been made, so nobody else can
hold it, and a refused lock there only says what the filesystem is. The owner
goes on without the lock, removes the lock file, and the directory is never
swept, the conservative side; the refusal is logged once per process at debug
level.

One home for the naming, the lock and the sweep: the profile and the browser's
temporary directory (``juggler._profile.SessionFiles``), the Xauthority
directory of a hidden display (``_headless``), the staging tree of a
download (``download``) and the empty configuration directories of the
engine's toolkit (``_engine_env.away_from_the_host``) hold and are swept
through here.
"""
from __future__ import annotations

from contextlib import contextmanager
import errno
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from typing import Iterable, Iterator, Optional

# Fixed at import: the lock calls are the ones of the system this runs on, and a
# test that stands in for another platform must not change which are used.
_WINDOWS = sys.platform == "win32"
if _WINDOWS:
    import msvcrt
else:
    import fcntl

_log = logging.getLogger(__name__)

#: Set once the first refusal of the filesystem has been logged.
_refusal_logged = threading.Event()

#: The file an owner holds a lock on, inside the directory it guards.
LOCK_NAME = ".owner.lock"

#: The locks this process holds, by directory. Our own directories are skipped
#: by this, not by pid.
_held: dict = {}
_held_guard = threading.Lock()


def _key(path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _lock(f) -> None:
    """Take the exclusive lock on the open file without waiting. Raises
    ``OSError`` when it cannot be taken: another holder has it (``EWOULDBLOCK``
    or ``EACCES``, ``EDEADLOCK`` on Windows), or the filesystem gives no lock
    (``ENOLCK``, ``EOPNOTSUPP``). The error says which."""
    if _WINDOWS:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _try_lock(f) -> bool:
    """True when the lock was taken. False when another holder has it, or when
    the system cannot give it: for a caller that only asks whether the owner
    is gone, both mean it is not."""
    try:
        _lock(f)
        return True
    except OSError:
        return False


def _unlock_and_close(f) -> None:
    try:
        if _WINDOWS:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        f.close()
    except OSError:
        pass


def hold_dir(path) -> None:
    """Make ``path`` ours: create its ``.owner.lock``, take the lock, and keep
    it open until ``release_owned_dir``. The byte is written after the lock is
    taken, so a lock file with no byte in it is one still being made, which a
    sweep leaves alone.

    ``path`` is a directory the caller has just made with ``mkdtemp``, which
    nobody else can hold: a lock that cannot be taken there means the
    filesystem gives no lock, never that another owner has it. The directory is
    then left unheld, with no lock file, and is never swept; the refusal is
    logged once per process at debug level. Every caller passes a directory it
    has just made (``owned_dir`` and the download's staging tree)."""
    lock_path = os.path.join(os.fspath(path), LOCK_NAME)
    f = open(lock_path, "w+b")
    try:
        _lock(f)
    except OSError as e:
        _unlock_and_close(f)
        try:
            os.unlink(lock_path)
        except OSError:
            pass
        if not _refusal_logged.is_set():
            _refusal_logged.set()
            _log.debug("the filesystem of %s gives no lock (%s): the directory is "
                       "held by no lock and is never swept", path, e)
        return
    except BaseException:
        _unlock_and_close(f)
        raise
    try:
        f.write(b"\0")
        f.flush()
    except BaseException:
        _unlock_and_close(f)
        raise
    with _held_guard:
        _held[_key(path)] = f


def release_owned_dir(path) -> None:
    """Let go of the lock on ``path`` and close its file, so that the directory
    can be removed (Windows cannot delete an open file). A directory that is not
    held is a no-op. Never raises."""
    with _held_guard:
        f = _held.pop(_key(path), None)
    if f is not None:
        _unlock_and_close(f)


def owned_dir(prefix: str) -> str:
    """A fresh ``<prefix><pid>_<random>`` directory in the temporary directory,
    readable by its owner only (``mkdtemp``), holding its lock. On a filesystem
    that gives no lock the directory is returned unheld, with no lock file
    (``hold_dir``). Raises, with the directory removed, on any other failure to
    set it up."""
    path = tempfile.mkdtemp(prefix=f"{prefix}{os.getpid()}_")
    try:
        hold_dir(path)
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise
    return path


#: Serialises ``named_dir``: the check of ``_held``, the making and the lock are one step.
_named_guard = threading.Lock()


def named_dir(path) -> bool:
    """Make ``path`` (and the folders above it) if it is not there and hold it, once per process: the same
    ``path`` asked again, by any thread, is the directory already held and nothing happens. True when this call
    made and took it, False when it was already ours. For a directory whose NAME is the thing a later call must
    find again without remembering it (``owned_dir`` gives a fresh random name each time); the lock rule, the
    sweep and the removal are the same (``hold_dir``, ``sweep_locked``, ``release_owned_dir``)."""
    path = os.fspath(path)
    with _named_guard:
        with _held_guard:
            if _key(path) in _held:
                return False
        os.makedirs(path, mode=0o700, exist_ok=True)
        hold_dir(path)
    return True


def remove_owned_dir(path) -> None:
    """Let go of ``path`` and remove it, whole. Never raises."""
    release_owned_dir(path)
    shutil.rmtree(os.fspath(path), ignore_errors=True)


def _owner_gone(path: str) -> bool:
    """True only when ``path`` carries a finished lock file whose lock can be
    taken, so its owner is gone. The lock is let go before this returns."""
    lock_path = os.path.join(path, LOCK_NAME)
    try:
        if os.path.getsize(lock_path) == 0:
            return False                       # being made: the owner has not locked yet
        f = open(lock_path, "r+b")
    except OSError:
        return False                           # no lock file: never touched
    taken = _try_lock(f)
    _unlock_and_close(f)
    return taken


def sweep_locked(paths: Iterable) -> list:
    """Remove each directory of ``paths`` whose owner is gone, by its lock:
    ours (held here) and any other that cannot be locked are in use and stay,
    whatever their name says; one with no lock file is never touched. Returns
    what was removed; never raises."""
    removed = []
    for path in paths:
        path = os.fspath(path)
        try:
            with _held_guard:
                if _key(path) in _held:
                    continue
            if os.path.islink(path) or not os.path.isdir(path) or not _owner_gone(path):
                continue
            shutil.rmtree(path, ignore_errors=True)
            if not os.path.exists(path):
                removed.append(path)
        except OSError:
            continue
    return removed


def sweep_owned_dirs(prefixes: Iterable[str], root: Optional[str] = None) -> list:
    """Remove the directories under ``prefixes`` whose owner is gone (the lock
    rule of ``sweep_locked``). Returns what was removed; never raises."""
    root = root or tempfile.gettempdir()
    prefixes = tuple(prefixes)
    try:
        names = os.listdir(root)
    except OSError:
        return []
    return sweep_locked(os.path.join(root, n) for n in names if n.startswith(prefixes))


_file_locks_guard = threading.Lock()
_file_locks: dict[str, threading.Lock] = {}
_thread_held_locks = threading.local()


def _blocking_lock(f) -> None:
    """Acquire an exclusive OS lock on ``f``, blocking until available.

    Raises ``OSError`` with ``ENOLCK`` / ``EOPNOTSUPP`` / ``ENOSYS`` when the
    filesystem does not support advisory file locks.
    """
    if _WINDOWS:
        while True:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EDEADLOCK, errno.EAGAIN):
                    time.sleep(0.05)
                    continue
                raise
    else:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)


@contextmanager
def file_lock(path) -> Iterator[None]:
    """Serialize concurrent installers across threads and OS processes on ``path``.

    Re-entrant on the same thread so single-thread test harnesses that simulate
    a concurrent winner inside an extraction hook do not self-deadlock, while
    other threads and other OS processes block until the lock is released.
    On filesystems that refuse advisory locks, falls back to the in-process
    thread lock without failing the caller.
    """
    key = _key(path)
    held: set[str] = getattr(_thread_held_locks, "paths", None)
    if held is None:
        held = set()
        _thread_held_locks.paths = held
    if key in held:
        yield
        return

    with _file_locks_guard:
        tlock = _file_locks.get(key)
        if tlock is None:
            tlock = threading.Lock()
            _file_locks[key] = tlock

    tlock.acquire()
    held.add(key)
    f = None
    try:
        parent = os.path.dirname(os.fspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            f = open(os.fspath(path), "a+b")
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b"\0")
                f.flush()
            _blocking_lock(f)
        except OSError as exc:
            if f is not None:
                try:
                    f.close()
                except OSError:
                    pass
                f = None
            if not _refusal_logged.is_set():
                _refusal_logged.set()
                _log.debug("install lock %s unavailable (%s); continuing without OS lock", path, exc)
        yield
    finally:
        if f is not None:
            _unlock_and_close(f)
        held.discard(key)
        tlock.release()
