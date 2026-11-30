"""The stack watchdog of the e2e tests: a Python thread that writes the stack of every thread of the process, holding the GIL.

ONE COPY. The e2e run of the clients (``invisible_core.testing.e2e``) loads it as a pytest plugin (``-p invisible_core.testing.stack_watchdog``), and a client
whose own conftest wants the same watchdog imports ``arm`` and ``cancel`` from here instead of carrying a second one.

As a plugin it arms for every test (the whole protocol of the test: setup, call and teardown) when the ini value ``stack_watchdog_after`` is more than 0
(seconds, set by the run with ``-o stack_watchdog_after=N``), and cancels when the test ends. It writes to the stderr that the process was started with,
duplicated at configure time as pytest's own faulthandler plugin does: an xdist worker's ``sys.stdout`` is the null device and its ``sys.stderr`` is a
stand-in with no file, so the stack of a hung test reaches the log of the run through the real stderr and no other way.

Once the threshold of a test is passed, and then every period until the test ends, it writes one dump: ``Timeout (h:mm:ss)!`` (the time since the arming)
and then, for every thread, ``Thread 0x... (most recent call first):`` and its frames as ``  File "...", line N in name``. Two identical dumps mean a stuck
test, two different ones a slow test.

Why a Python thread and not ``faulthandler.dump_traceback_later`` (which is what pytest's ``faulthandler_timeout`` arms for every test): that watchdog is a
C thread, and it copies the frames of every thread WITHOUT the GIL (``_Py_DumpTracebackThreads``, which CPython documents as "for debug purpose only ...
after a segmentation fault, at fatal error") while the other threads keep running and keep changing their frames. On Windows two full dumps of a pytest worker
show it dead inside ``dump_frame`` of ``faulthandler_thread``, reading a frame another thread was freeing; 32 threads that churn frames and a dump every
millisecond end the process with 0xC0000005 in under a quarter of a second, on CPython 3.11 and 3.12. This thread takes ``sys._current_frames()`` with the
GIL held, so a frame it reads cannot change under it. ``tests/test_no_file_arms_a_gil_free_thread_dump.py`` keeps the other mechanism out of the repository.

One thread per process, started by the first ``arm`` and reused by every later test. After ``cancel`` returns, nothing more is written for that test: the
dump is written under the lock that ``cancel`` takes.

Known limit: a thread that holds the GIL and never releases it (a C call that does not let go) keeps this thread from running, so it cannot write. That case
is pytest's ``faulthandler.enable()``, which writes only when the process dies, and the deadline of the run (``--timeout-method thread``), which names the
test.
"""
from __future__ import annotations

import os
import sys
import threading
import time

import pytest

try:
    from pytest import StashKey
except ImportError:  # pytest 7.0 to 7.3 keep it in the private module
    from _pytest.stash import StashKey

__all__ = ["StackWatchdog", "arm", "cancel", "the_thread", "INI_NAME"]

#: The ini value the run sets (``-o stack_watchdog_after=N``): seconds before the stacks of a still running test are written; 0 or unset is off.
INI_NAME = "stack_watchdog_after"


def _clock(seconds: float) -> str:
    whole = int(seconds)
    return "%d:%02d:%02d" % (whole // 3600, whole % 3600 // 60, whole % 60)


class StackWatchdog:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._armed = False
        self._file = None
        self._started = 0.0
        self._period = 0.0
        self._due = 0.0
        self._nodeid = ""
        self._named = True

    @property
    def thread(self) -> threading.Thread | None:
        """The one thread of the process (None until the first ``arm``)."""
        return self._thread

    def arm(self, nodeid: str, threshold_s: float, period_s: float | None = None, file=None, announce: bool = True) -> None:
        """From ``threshold_s`` seconds on, and then every ``period_s`` (the threshold by default), write the stacks of all threads to ``file`` until ``cancel``.

        ``announce`` writes the line ``--- nodeid ---`` to the file now, at the arming (a log that has one section per test). Without it the line is written
        once, just before the first dump of this arming, so a log that only holds the tests that were slow still says whose stack it is.
        """
        period = threshold_s if period_s is None else period_s
        with self._cond:
            self._file = file
            self._started = time.monotonic()
            self._period = max(period, 0.0005)
            self._due = self._started + threshold_s
            self._nodeid = nodeid
            self._named = False
            self._armed = True
            if announce:
                self._name_the_test()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="invpw-stack-watchdog", daemon=True)
                self._thread.start()
            self._cond.notify_all()

    def cancel(self) -> None:
        """Nothing more is written for the armed test once this returns: a dump in progress finishes first, because it is written under the same lock."""
        with self._cond:
            self._armed = False
            self._file = None
            self._cond.notify_all()

    def _name_the_test(self) -> None:
        self._named = True
        self._write("\n--- %s ---\n" % self._nodeid)

    def _write(self, text: str) -> None:
        try:
            self._file.write(text)
            self._file.flush()
        except Exception:
            # A watchdog that fails the suite over its OWN problem (a closed stderr, a full disk) is worse than the defect it is watching for.
            pass

    def _run(self) -> None:
        with self._cond:
            while True:
                if not self._armed:
                    self._cond.wait()
                    continue
                left = self._due - time.monotonic()
                if left > 0:
                    # Waiting lets go of the lock, so that a cancel or a new arm is never kept out by a watchdog with a short period.
                    self._cond.wait(left)
                    continue
                self._write_one_dump()
                self._due = time.monotonic() + self._period

    def _write_one_dump(self) -> None:
        mine = threading.get_ident()
        names = {t.ident: t.name for t in threading.enumerate()}
        out = ["Timeout (%s)!\n" % _clock(time.monotonic() - self._started)]
        for ident, frame in sys._current_frames().items():
            if ident == mine:
                continue
            name = names.get(ident)
            out.append("\nThread 0x%016x%s (most recent call first):\n" % (ident, " [%s]" % name if name else ""))
            while frame is not None:
                out.append('  File "%s", line %d in %s\n' % (frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name))
                frame = frame.f_back
        if not self._named:
            self._name_the_test()
        self._write("".join(out))


_the_watchdog = StackWatchdog()
arm = _the_watchdog.arm
cancel = _the_watchdog.cancel


def the_thread() -> threading.Thread | None:
    return _the_watchdog.thread


# ---- the pytest plugin ---------------------------------------------------------------------------------------------------------------------------------

_STDERR = StashKey[object]()


def pytest_addoption(parser) -> None:
    parser.addini(INI_NAME, "seconds a test may run before the stack of every thread is written to the stderr of the process (0: never)", default="0")


def _stderr_fileno() -> int:
    """The descriptor of the real stderr, as pytest's faulthandler plugin finds it: an xdist worker's ``sys.stderr`` has no file, ``sys.__stderr__`` has."""
    try:
        fileno = sys.stderr.fileno()
        if fileno == -1:
            raise AttributeError()
        return fileno
    except (AttributeError, ValueError):
        return sys.__stderr__.fileno()


def pytest_configure(config) -> None:
    if _threshold(config) > 0:
        # A duplicate of the descriptor, so that a test that replaces or closes sys.stderr does not take the dump's file with it; newline="\n" so that
        # Windows writes the bytes that faulthandler writes.
        config.stash[_STDERR] = os.fdopen(os.dup(_stderr_fileno()), "w", encoding="utf-8", errors="replace", newline="\n", buffering=1)


def pytest_unconfigure(config) -> None:
    cancel()
    handle = config.stash.get(_STDERR, None)
    if handle is not None:
        del config.stash[_STDERR]
        handle.close()


def _threshold(config) -> float:
    try:
        return float(config.getini(INI_NAME) or 0)
    except ValueError:
        raise pytest.UsageError("%s must be a number of seconds, got %r" % (INI_NAME, config.getini(INI_NAME)))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item):
    threshold = _threshold(item.config)
    handle = item.config.stash.get(_STDERR, None)
    if threshold > 0 and handle is not None:
        arm(item.nodeid, threshold, file=handle, announce=False)
        try:
            yield
        finally:
            cancel()
    else:
        yield
