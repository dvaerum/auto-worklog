"""Running a command with a time limit that stops the command AND whatever it started."""

import os
import subprocess
import sys
import time

import pytest

from auto_worklog.commandrun import run_command


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie (dead, not yet collected by its parent) does not count as alive
    try:
        return open(f"/proc/{pid}/stat").read().split(")")[-1].split()[0] != "Z"
    except FileNotFoundError:
        return False


def gone_soon(pid, seconds=5):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return False


# a command that starts a long-running child (like `bit` starting Firefox), then waits
PARENT_WITH_CHILD = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen(['sleep', '60'])\n"
    "open(sys.argv[1], 'w').write(str(child.pid))\n"
    "time.sleep(60)\n"
)


def test_a_command_that_finishes_gives_its_output_and_exit_code():
    done = run_command([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"], timeout=10)
    assert (done.returncode, done.stdout.strip(), done.stderr.strip()) == (3, "out", "err")


def test_the_input_reaches_the_command():
    done = run_command([sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"], input="hello", timeout=10)
    assert done.stdout.strip() == "HELLO"


def test_a_command_that_runs_too_long_is_stopped_and_so_is_what_it_started(tmp_path):
    pid_file = tmp_path / "child.pid"
    started = time.time()
    with pytest.raises(subprocess.TimeoutExpired):
        run_command([sys.executable, "-c", PARENT_WITH_CHILD, str(pid_file)], timeout=1)
    assert time.time() - started < 8
    child = int(pid_file.read_text())
    assert gone_soon(child), "the child the command started was left running"


def test_a_command_that_ignores_the_polite_stop_is_killed_anyway(tmp_path):
    pid_file = tmp_path / "pid"
    stubborn = (
        "import os, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_command([sys.executable, "-c", stubborn, str(pid_file)], timeout=1, grace=0.5)
    assert gone_soon(int(pid_file.read_text()))


def test_a_missing_executable_is_an_oserror_as_with_subprocess_run():
    with pytest.raises(OSError):
        run_command(["/nonexistent/for/sure"], timeout=5)
