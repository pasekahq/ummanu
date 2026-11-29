"""A pid that names no process, for tests that need a heartbeat or record to classify as dead."""

from __future__ import annotations

import os
import unittest
from pathlib import Path


def dead_pid() -> int:
    """A pid that names no process, so a heartbeat pointing at it classifies as dead.

    Searched downwards from the pid ceiling because those numbers are the last the kernel hands
    out, so the answer stays dead for the length of a test.
    """
    ceiling = int(Path("/proc/sys/kernel/pid_max").read_text(encoding="utf-8").strip())
    for candidate in range(ceiling - 1, 1, -1):
        try:
            os.kill(candidate, 0)
        except ProcessLookupError:
            return candidate
        except PermissionError:
            continue
    raise unittest.SkipTest("this host has no free pid to prove a dead heartbeat with")
