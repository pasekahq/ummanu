"""The memory service's search log as retro's second source.

Paired with the transcript batch, it tells the judge whether a search fired near an answer. Only
`memory_search` records count; the audit stream holds other actions too.

`UMMANU_SEARCH_LOG` overrides the service's own path. A missing file is an empty tail, and only the
bounded tail of the log is read. Transcripts carry UTC with an offset and the log naive UTC, so both
normalize to naive UTC.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ummanu.memory.search_log import search_log_path, tail_lines
from ummanu.runtime.paths import env_value

DEFAULT_SEARCH_LOG = search_log_path()
SEARCH_LOG = Path(env_value("UMMANU_SEARCH_LOG", str(DEFAULT_SEARCH_LOG)))


def _parse(ts):
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def tail(since=None, until=None, slack_s: int = 120) -> list[dict]:
    """Entries whose ts falls in [since, until] (ISO strings), widened by `slack_s` for clock skew.

    Entries with an unparseable ts are dropped from a bounded window. A window older than the log's
    bounded tail yields nothing.
    """
    lo, hi = _parse(since), _parse(until)
    if lo:
        lo -= timedelta(seconds=slack_s)
    if hi:
        hi += timedelta(seconds=slack_s)
    out = []
    for line in tail_lines(SEARCH_LOG):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("action") != "memory_search":
            continue
        t = _parse(rec.get("ts"))
        if lo and (t is None or t < lo):
            continue
        if hi and (t is None or t > hi):
            continue
        out.append(rec)
    return out


def render_markdown(entries) -> str:
    """Compact tail for the judge: one line per search with its hit count."""
    if not entries:
        return "# search log: no records in the batch window.\n"
    lines = ["# Search-log tail for the batch window", ""]
    for e in entries:
        hits = e.get("hits") or []
        lines.append(f"- `{e.get('ts', '?')}` k={e.get('k', '?')} hits={len(hits)}: {e.get('query', '')}")
    return "\n".join(lines) + "\n"
