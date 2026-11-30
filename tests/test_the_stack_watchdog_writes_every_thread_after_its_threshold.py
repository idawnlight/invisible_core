"""The e2e stack watchdog (``invisible_core.testing.stack_watchdog``) writes the stacks of every thread once the threshold of a test is passed, and nothing after the cancel.

It runs in a child python, so that no thread of this pytest session is touched and the file is the only thing read. The child arms the watchdog for a test, parks
in a function named ``the_blocked_call_of_the_test`` until the file holds two dumps (it waits on the file, with a deadline of 90 s that is only a guard against a
hang), cancels, and arms a second test, whose first dump it waits for. What the parent checks, on the file and on the exit of the child:

* the dump has the header ``Timeout (h:mm:ss)!`` and, for the threads, ``Thread 0x... (most recent call first):`` with the frames, the blocked function's name
  among them and the name of a parked thread (from ``threading.enumerate()``): the shape that whoever reads ``e2e-watchdog.log`` reads;
* a test that is cancelled before its threshold leaves its ``--- nodeid ---`` line and no dump;
* once ``cancel`` returned, nothing more is written for that test: the bytes of the file at that moment are the same after the second test's first dump, and
  everything after them belongs to the second test (the second dump arriving is what shows the watchdog was running, so no fixed wait decides the verdict);
* the second test reuses the same thread, and the process has only one watchdog thread;
* nothing is written to stdout or stderr but the child's own result line.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

SRC = Path(__file__).resolve().parent.parent / "src"

CHILD = '''
import json, os, sys, threading, time
sys.path.insert(0, sys.argv[1])
import invisible_core.testing.stack_watchdog as dog

path = sys.argv[2]
log = open(path, "a", buffering=1, encoding="utf-8")


def raw():
    with open(path, "rb") as handle:
        return handle.read()


def waiting_for(condition, what):
    end = time.monotonic() + 90
    while not condition():
        if time.monotonic() > end:
            raise SystemExit("timed out waiting for " + what)
        time.sleep(0.01)


def the_blocked_call_of_the_test():
    waiting_for(lambda: raw().count(b"Timeout (") >= 2, "two dumps of the first test")


parked = threading.Thread(target=threading.Event().wait, name="a-parked-thread", daemon=True)
parked.start()

dog.arm("tests/test_a.py::too_fast_to_be_watched", 3600, file=log)
dog.cancel()

dog.arm("tests/test_a.py::first", 0.1, file=log)
first_thread = dog.the_thread().ident
the_blocked_call_of_the_test()
dog.cancel()
size_at_cancel = os.path.getsize(path)

dog.arm("tests/test_a.py::second", 0.1, file=log)
second_thread = dog.the_thread().ident
waiting_for(lambda: raw()[size_at_cancel:].count(b"Timeout (") >= 1, "the first dump of the second test")
dog.cancel()
watchdogs = [t for t in threading.enumerate() if t.name == "invpw-stack-watchdog"]
print(json.dumps({"size_at_cancel": size_at_cancel, "first": first_thread, "second": second_thread, "watchdog_threads": len(watchdogs)}))
'''


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    folder = tmp_path_factory.mktemp("stack_watchdog")
    script, log = folder / "child.py", folder / "e2e-watchdog.log"
    script.write_text(CHILD, encoding="utf-8")
    done = subprocess.run([sys.executable, str(script), str(SRC), str(log)], capture_output=True, text=True, timeout=180)
    return done, log.read_bytes() if log.exists() else b""


def test_the_child_ends_well_and_writes_to_neither_stdout_nor_stderr(run):
    done, _ = run
    assert done.returncode == 0, done.stderr[-1500:]
    assert done.stderr == ""
    assert len(done.stdout.splitlines()) == 1 and json.loads(done.stdout)["watchdog_threads"] == 1, done.stdout


def _lines(raw: bytes) -> str:
    return raw.decode("utf-8").replace("\r\n", "\n")


def test_a_blocked_test_gets_the_stack_of_every_thread_with_the_header_of_the_log(run):
    _, raw = run
    first = _lines(raw).split("--- tests/test_a.py::first ---")[1].split("--- tests/test_a.py::second ---")[0]
    assert re.search(r"^Timeout \(\d+:\d{2}:\d{2}\)!$", first, re.MULTILINE), first[:600]
    assert re.search(r"^Thread 0x[0-9a-f]{16} \[a-parked-thread\] \(most recent call first\):$", first, re.MULTILINE), first[:1500]
    assert re.search(r'^  File ".*child\.py", line \d+ in the_blocked_call_of_the_test$', first, re.MULTILINE), first[:1500]
    assert first.count("Timeout (") >= 2


def test_a_test_cancelled_before_its_threshold_leaves_its_line_and_no_dump(run):
    _, raw = run
    unwatched = _lines(raw).split("--- tests/test_a.py::too_fast_to_be_watched ---")[1].split("--- tests/test_a.py::first ---")[0]
    assert "Timeout (" not in unwatched and "Thread 0x" not in unwatched


def test_nothing_is_written_for_a_test_after_its_cancel(run):
    done, raw = run
    size = json.loads(done.stdout)["size_at_cancel"]
    before, after = _lines(raw[:size]), _lines(raw[size:])
    assert after.startswith("\n--- tests/test_a.py::second ---\n"), after[:300]
    assert "--- tests/test_a.py::first ---" not in after and "--- tests/test_a.py::second ---" not in before


def test_the_second_test_reuses_the_thread_of_the_first(run):
    done, _ = run
    result = json.loads(done.stdout)
    assert result["first"] == result["second"] and result["watchdog_threads"] == 1


# ---- the pytest plugin: the same dump, to the stderr of the process, once per test that is still running past `stack_watchdog_after` ----

PLUGIN_TESTS = '''
import os
import time

SLOW_DUMPS = 2


def the_slow_test_waits_here():
    path = os.environ["STDERR_FILE"]
    end = time.monotonic() + 90
    while time.monotonic() < end:
        with open(path, "rb") as handle:
            if handle.read().count(b"Timeout (") >= SLOW_DUMPS:
                return
        time.sleep(0.01)
    raise SystemExit("no dump after 90 s")


def test_a_fast_one():
    pass


def test_a_slow_one():
    the_slow_test_waits_here()
'''


def _pytest(tmp_path, *args):
    (tmp_path / "test_plugin_cases.py").write_text(PLUGIN_TESTS, encoding="utf-8")
    err = tmp_path / ("stderr-%d.txt" % len(list(tmp_path.glob("stderr-*.txt"))))
    env = dict(os.environ, STDERR_FILE=str(err), PYTHONPATH=str(SRC))
    with open(err, "wb") as handle:
        done = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "no:xdist", "-o", "addopts=", "-q", "--rootdir", str(tmp_path),
                               str(tmp_path / "test_plugin_cases.py"), *args], stdout=subprocess.PIPE, stderr=handle, text=True, timeout=180, env=env, cwd=tmp_path)
    return done, err.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")


def test_the_plugin_writes_the_stack_of_a_slow_test_to_stderr_and_not_of_a_fast_one(tmp_path):
    done, err = _pytest(tmp_path, "-p", "invisible_core.testing.stack_watchdog", "-o", "stack_watchdog_after=0.2")
    assert done.returncode == 0, done.stdout[-1500:] + err[-1500:]
    assert "Timeout (" not in done.stdout and "Thread 0x" not in done.stdout
    assert "--- test_plugin_cases.py::test_a_slow_one ---\nTimeout (" in err, err[:1500]
    assert "test_a_fast_one" not in err
    assert re.search(r'^  File ".*test_plugin_cases\.py", line \d+ in the_slow_test_waits_here$', err, re.MULTILINE), err[:1500]
    assert re.search(r"^Thread 0x[0-9a-f]{16} \[MainThread\] \(most recent call first\):$", err, re.MULTILINE), err[:1500]


def test_the_plugin_is_off_unless_the_run_sets_a_threshold(tmp_path):
    (tmp_path / "test_plugin_cases.py").write_text("def test_a_fast_one():\n    pass\n", encoding="utf-8")
    done = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "no:xdist", "-o", "addopts=", "-q", "--rootdir", str(tmp_path),
                           "-p", "invisible_core.testing.stack_watchdog", str(tmp_path / "test_plugin_cases.py")],
                          capture_output=True, text=True, timeout=180, env=dict(os.environ, PYTHONPATH=str(SRC)), cwd=tmp_path)
    assert done.returncode == 0 and done.stderr == "", done.stdout[-800:] + done.stderr[-800:]
