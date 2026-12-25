"""Render one launch-bound Memory bearer assignment for a scheduled head.

The triggered-agent runtime stays independent of the memory plane, so the command it renders runs this
module while the head's shell starts. The bearer never passes through runtime.env, and the service
still verifies the HeadRun heartbeat.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from ummanu.runtime.head import HeadRun

from . import access


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--head-run", required=True)
    parser.add_argument("--subject", required=True)
    parser.add_argument("--data-dir", required=True)
    args = parser.parse_args(argv)
    try:
        run = HeadRun.from_json(json.loads(args.head_run))
        subject = json.loads(args.subject)
        if not isinstance(subject, dict):
            raise TypeError("subject is not an object")
        # The shell's heartbeat writer owns the file; this helper creates the private directory it
        # publishes into.
        Path(run.pid_file).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        grant = access.issue_grant(run, subject, data_dir=args.data_dir)
    except (ValueError, TypeError, access.MemoryAccessError) as exc:
        parser.error(f"memory access binding could not be issued: {exc}")
    # Consumed only by `env $(...) <head command>` at launch.
    print(f"{access.MEMORY_ACCESS_TOKEN_ENV}={grant.token}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
