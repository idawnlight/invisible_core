"""A child that holds something is killed by the pid of the process that holds it.

In a Windows venv `sys.executable` is a launcher that starts the base interpreter as its own child, so `Popen.pid` is the
launcher and `Popen.kill()` ends only it: the interpreter that holds the lock, the directory or the file lives on for a moment,
and a check made right after the kill still sees it held. The child therefore says `os.getpid()` first, and the test kills that
process and waits for it before it looks at anything the child held. Where `sys.executable` is the interpreter itself, the two
pids are the same.
"""
from __future__ import annotations

import subprocess
import sys

import psutil

#: The safety net of a wait for a killed process to be gone; a kill is final, so this only lets a hanging test give up.
NET = 30

_SAY_MY_PID = "import os\nprint(os.getpid(), flush=True)\n"


def start(program, *argv, env=None):
    """Runs `program` on `sys.executable` with stdin and stdout piped; its first output line is its own pid.

    Returns (the Popen, the pid of the interpreter that runs `program`). The rest of the child's output is read from
    `child.stdout`."""
    child = subprocess.Popen([sys.executable, "-c", _SAY_MY_PID + program, *argv], env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    return child, int(child.stdout.readline())


def kill(child, pid):
    """Kills the process `pid` (the one `start` returned), waits until it is gone, then reaps the launcher in front of it and
    closes the pipes. What the process held is released when this returns."""
    try:
        process = psutil.Process(pid)
        process.kill()
        process.wait(NET)
    except psutil.NoSuchProcess:
        pass
    child.wait(NET)
    for stream in (child.stdin, child.stdout):
        if stream:
            stream.close()
