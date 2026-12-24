"""Kill a publication with SIGKILL at a chosen step."""

from __future__ import annotations

import os
import signal
from collections.abc import Callable
from pathlib import Path
from unittest import mock


def kill_after(target: Path, action: Callable[[], object]) -> None:
    """Run `action` in a forked child that SIGKILLs itself right after it replaces or removes `target`.

    The fork runs the real code on the caller's fixture, and no `except` or `finally` of it runs after that step.
    """
    pid = os.fork()
    if pid == 0:
        try:
            real_replace, real_unlink = os.replace, Path.unlink

            def replace(source, destination, *args, **kwargs):
                real_replace(source, destination, *args, **kwargs)
                if Path(destination) == target:
                    os.kill(os.getpid(), signal.SIGKILL)

            def unlink(path, *args, **kwargs):
                real_unlink(path, *args, **kwargs)
                if path == target:
                    os.kill(os.getpid(), signal.SIGKILL)

            with mock.patch("os.replace", replace), mock.patch.object(Path, "unlink", unlink):
                action()
        finally:
            os._exit(1)
    _, status = os.waitpid(pid, 0)
    if not os.WIFSIGNALED(status) or os.WTERMSIG(status) != signal.SIGKILL:
        raise AssertionError(f"the child was not killed after {target}: wait status {status}")
