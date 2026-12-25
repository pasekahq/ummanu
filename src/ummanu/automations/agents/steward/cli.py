"""steward agent — deterministic anomaly signals the `/steward` skill drives via Bash.

Flow the agent follows each run:
  1. `python3 -P -m ummanu automations steward scan`  -> JSON batch of anomaly signals since the
     watermark (see signals.py for the five kinds). Nothing here judges or writes anything —
     that is entirely the skill's job, same split as curator/retro.
  2. agent investigates by its own judgment (transcripts, workspaces, repos, curator/retro
     output — everything is readable), fixes what blocks the pipeline right now (infra/
     control-panel, direct commit), files cards for the rest, escalates what it cannot resolve
     to Blocked with a writeup, comments on every card it touched, and posts the run's report as
     a comment on the wake-up report card the dispatcher created for this run (triggered-
     agents-255/259 — no more markdown file in control-panel/docs/steward/).
  3. `python3 -P -m ummanu automations steward advance`  -> folds the scanned state into the
     watermark, so a condition that hasn't changed does not re-spawn the head next hour.

Two-phase like curator/retro: a crash before advance re-scans instead of dropping a signal.
`scan --json` emits the structured batch; `precheck` exits PRECHECK_SKIP (100) when there is no
signal, so the systemd gate can skip the run at zero LLM cost; `status` shows the watermark.

Second, unconditional mode (triggered-agents-254): `deep-sweep-since`/`deep-sweep-advance` keep
a separate watermark — just a timestamp, not a per-kind dedup like signals.py's — for the daily
whole-system audit that runs with no precheck gate at all (the second
ummanu-steward-deep-sweep timer). Kept independent on purpose: the signal gate must not swallow an
anomaly the daily sweep hasn't looked at yet, and vice versa.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from ummanu.board.models import CardState
from ummanu.runtime.redact import scrub_secrets
from ummanu.runtime.state import PRECHECK_BOARD_UNREACHABLE, PRECHECK_SKIP, BoardUnavailable

from . import signals

STATE = signals.STATE
ROLE_SKILLS = Path(__file__).resolve().parents[5] / "scripts" / "role_skills.py"


def _scan(reader: signals.StewardSignalReader | None) -> dict:
    """Scan with the supplied reader; without one, `signals` refuses the missing port."""
    return signals.scan() if reader is None else signals.scan(reader)


def _deep_sweep_file():
    """Resolved per call so it follows the current `STATE`."""
    return STATE.dir / "deep_sweep_watermark.json"


def cmd_scan(as_json: bool, reader: signals.StewardSignalReader | None = None) -> int:
    with STATE.lock():
        batch = _scan(reader)
        STATE.ensure_dir()
        STATE.pending_file.write_text(json.dumps(batch["pending"], ensure_ascii=False), encoding="utf-8")
    signals.ensure_pipeline_baseline(batch)  # outside the lock above: it takes the lock itself
    if as_json:
        print(json.dumps(batch, ensure_ascii=False, indent=2))
    else:
        print(signals.render_markdown(batch))
    return 0


def cmd_advance(reader: signals.StewardSignalReader | None = None) -> int:
    if not STATE.pending_file.is_file():
        print("steward: nothing to advance (run scan first)", file=sys.stderr)
        return 1
    pending = json.loads(STATE.pending_file.read_text(encoding="utf-8"))
    with STATE.lock():
        # A card this run Blocked after its scan is not news to the next one; a card anyone else
        # Blocked meanwhile is.
        board = signals.resolve_reader(reader)
        notified = set(pending["notified_blocked"])
        since_scan = {
            c["reference"]
            for c in board.active_cards(states={CardState.BLOCKED.value})
            if c["steward_report"] != "1"
        } - notified
        pending["notified_blocked"] = sorted(notified | board.blocked_by_steward(since_scan))
        STATE.save_watermark(pending)
        STATE.pending_file.unlink()
    STATE.log_run("advance")
    print("steward: watermark advanced")
    return 0


def cmd_precheck(reader: signals.StewardSignalReader | None = None) -> int:
    """Exit 0 for a signal, PRECHECK_SKIP for none, PRECHECK_BOARD_UNREACHABLE when the board is down.

    A broken precheck exits 2, or 1 on an uncaught crash. Both are the gate's error branch
    (scripts/ummanu-agent-gate.sh) and fail the unit instead of reading as a quiet tick. An unreachable
    board says nothing about this agent's health, so that tick is deferred.
    """
    try:
        batch = _scan(reader)
    except BoardUnavailable as e:
        scrubbed = scrub_secrets(str(e))
        STATE.log_run("precheck", result="board-unreachable", error=scrubbed)
        print(f"steward: board unreachable, tick deferred: {scrubbed}", file=sys.stderr)
        return PRECHECK_BOARD_UNREACHABLE
    except Exception as e:  # noqa: BLE001 - any precheck failure must be logged
        scrubbed = scrub_secrets(str(e))
        STATE.log_run("precheck", result="error", error_class=type(e).__name__, error=scrubbed)
        print(f"steward: precheck failed ({type(e).__name__}): {scrubbed}", file=sys.stderr)
        return 2
    # A skipped tick writes nothing else, so the baseline this scan took would be lost.
    signals.ensure_pipeline_baseline(batch)
    if signals.has_signal(batch):
        counts = {k: (len(v) if isinstance(v, (list, dict)) else v) for k, v in batch["signals"].items()}
        STATE.log_run("precheck", result="change", **counts)
        return 0
    STATE.log_run("precheck", result="no-change")
    print("steward: no anomaly signal since watermark", file=sys.stderr)
    return PRECHECK_SKIP


def cmd_status() -> int:
    mark = signals.load_watermark()
    print(json.dumps(mark, ensure_ascii=False, indent=2))
    return 0


def cmd_deep_sweep_since() -> int:
    """Print the last deep-sweep timestamp as JSON, the window the next sweep looks back over.

    Null on a first run or for a file with broken JSON, so corruption means "look back further", not a
    crashed run.
    """
    path = _deep_sweep_file()
    last = None
    if path.is_file():
        try:
            last = json.loads(path.read_text(encoding="utf-8")).get("last_run")
        except json.JSONDecodeError:
            last = None
    print(json.dumps({"last_deep_sweep": last}, ensure_ascii=False))
    return 0


def _render_role_skills_markdown(result: dict) -> str:
    if "error" in result:
        return f"role skills: error\n\n{result['error']}"
    lines = [f"role skills: {'ok' if result.get('ok') else 'drift'}", ""]
    for target, stats in sorted(result.get("targets", {}).items()):
        lines.append(
            f"- {target} ({stats['shell']}): expected={stats['expected']}, "
            f"missing={stats['missing']}, drift={stats['drift']}, source_missing={stats['source_missing']}"
        )
    for title, key in (("Missing", "missing"), ("Drift", "drift"), ("Source missing", "source_missing")):
        if result.get(key):
            lines.extend(["", f"{title}:"])
            for item in result[key]:
                lines.append(f"- {item['target']} {item['role']}/{item['skill']} -> {item['dest']}")
    return "\n".join(lines)


def cmd_role_skills(as_json: bool) -> int:
    """Audit the installed role skills for the deep sweep.

    Always exits 0: drift or a failed audit is data for the skill, not a crashed steward.
    """
    try:
        proc = subprocess.run(
            [sys.executable, str(ROLE_SKILLS), "audit", "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode not in (0, 1):
            result = {
                "ok": False,
                "error": proc.stderr.strip()
                or proc.stdout.strip()
                or f"role_skills exited {proc.returncode}",
            }
        else:
            result = json.loads(proc.stdout)
    except Exception as e:  # noqa: BLE001 - report helper failure as steward data, not a crash
        result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(_render_role_skills_markdown(result))
    return 0


def cmd_deep_sweep_advance() -> int:
    """Stamp the last deep sweep, independent of `advance` so neither mode can hide an anomaly."""
    now = datetime.now(UTC).isoformat()
    with STATE.lock():
        STATE.ensure_dir()
        _deep_sweep_file().write_text(json.dumps({"last_run": now}, ensure_ascii=False), encoding="utf-8")
    STATE.log_run("deep-sweep-advance", last_run=now)
    print(f"steward: deep-sweep watermark advanced to {now}")
    return 0


COMMANDS = ("scan", "advance", "precheck", "status", "deep-sweep-since", "deep-sweep-advance", "role-skills")


def main(argv=None, reader: signals.StewardSignalReader | None = None) -> int:
    argv = list(argv or [])
    cmd = argv[0] if argv else "help"
    if cmd not in COMMANDS:
        print(__doc__)
        return 0 if cmd in ("help", "-h", "--help") else 2
    # Parsed before the command runs: `advance --help` must not advance anything.
    parser = argparse.ArgumentParser(prog=f"python3 -P -m ummanu automations steward {cmd}")
    if cmd in {"scan", "role-skills"}:
        parser.add_argument("--json", action="store_true")
    ns = parser.parse_args(argv[1:])
    if cmd == "scan":
        return cmd_scan(ns.json, reader)
    if cmd == "advance":
        return cmd_advance(reader)
    if cmd == "precheck":
        return cmd_precheck(reader)
    if cmd == "status":
        return cmd_status()
    if cmd == "deep-sweep-since":
        return cmd_deep_sweep_since()
    if cmd == "deep-sweep-advance":
        return cmd_deep_sweep_advance()
    return cmd_role_skills(ns.json)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
