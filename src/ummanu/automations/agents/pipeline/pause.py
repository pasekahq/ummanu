"""The pipeline-wide pause flag the background roles shed on: `state/pipeline/pause.json`.

No file means running; a present file holds the internal `mode`, `"soft"` or `"hard"`. The task
dispatcher obeys its own flag instead: `ummanu pause` writes that one and mirrors it here
(`ummanu.dispatch.pause.write_legacy_mirror`), and `ummanu resume` removes the mirror. Nothing here
writes the file. The module imports only the agent's state, so `runtime/dispatch.py` can read the flag
without the board machinery.
"""

from __future__ import annotations

import json

from .state import STATE

PAUSE_FILE = STATE.dir / "pause.json"
MODES = ("soft", "hard")
PUBLIC_MODES = ("drain", "freeze")


def load() -> dict:
    """The flag document, or {} (not paused) when the file is absent or holds broken JSON.

    A corrupt flag fails open rather than wedging every caller, so each hit is logged as a warning. A
    file that cannot be read raises.
    """
    if not PAUSE_FILE.is_file():
        return {}
    try:
        return json.loads(PAUSE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        STATE.log_run("pause-flag", result="corrupt", level="warn", error=str(e))
        return {}


def is_paused() -> bool:
    return bool(load())
