"""Run a command with a time limit, and stop whatever it started when the limit passes.

``subprocess.run(timeout=...)`` kills only the process it started. A command such as ``bit``
starts a browser of its own; killing ``bit`` leaves that browser (and its profile) behind, which
is how a sign-in that ran out of time left a Firefox running. Here the command gets a process
group of its own and the whole group is stopped.
"""

from __future__ import annotations

import os
import signal
import subprocess
from typing import Mapping, Optional, Sequence


def run_command(
    argv: Sequence[str],
    *,
    timeout: float,
    input: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    grace: float = 3.0,
) -> subprocess.CompletedProcess:
    """Like ``subprocess.run(argv, input=..., capture_output=True, text=True, timeout=...)``.

    On timeout the command's process group gets SIGTERM, and SIGKILL after ``grace`` seconds if
    anything is still there; then ``subprocess.TimeoutExpired`` is raised."""
    process = subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=None if env is None else dict(env),
        start_new_session=True,  # its own process group: the pid is the group id
    )
    try:
        stdout, stderr = process.communicate(input=input, timeout=timeout)
    except subprocess.TimeoutExpired:
        _stop_group(process, grace)
        raise
    return subprocess.CompletedProcess(list(argv), process.returncode, stdout, stderr)


def _stop_group(process: subprocess.Popen, grace: float) -> None:
    group = process.pid
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(group, sig)
        except ProcessLookupError:
            break  # nothing of the group is left
        try:
            process.communicate(timeout=wait)  # also collects the output and the exit status
            break
        except subprocess.TimeoutExpired:
            continue
    # whatever the command started may outlive it: one last sweep of the group
    try:
        os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        pass
