"""The live root's guard against the old product name, run by `ummanu config check`.

A path or line naming `secretary` in any case passes only when a row of `LIVE_ROOT_ALLOWLIST` covers
the match (docs/RENAME.md, "Live-root scope"). This module names the old name on purpose.
"""

from __future__ import annotations

import fnmatch
import re

#: The retained instance repository and historical live root; never an operational default.
INSTANCE_PROJECT = "secretary-instance"

OLD_NAME = re.compile(r"(?i)secretary")

#: (class, what the old name may appear in, the paths where it may). A pattern of `None` allows the
#: whole file and its path. The paths are `fnmatch` patterns, so `*` crosses `/`.
Row = tuple[str, re.Pattern[str] | None, tuple[str, ...]]

ANYWHERE = ("*",)

#: Live instructions agents follow, so the whole-file history row does not cover them.
LIVE_KNOWLEDGE = ("state/knowledge/runbooks/[!0-9]*", "state/knowledge/plans/current-*")

#: The live root's allowlist.
LIVE_ROOT_ALLOWLIST: tuple[Row, ...] = (
    # The Hermes Telegram agent `secretary` keeps its name, in these spellings only.
    ("H", re.compile(r"\bhermes-secretary(?:-roles)?\b|~/\.hermes/skills/secretary(?:-roles)?\b"), ANYWHERE),
    # The repository name, its project id and its cards. With `-maintenance` it was a product unit.
    ("I", re.compile(rf"\b{re.escape(INSTANCE_PROJECT)}\b(?!-maintenance)"), ANYWHERE),
    # A card ref of the old product, e.g. `secretary-1566` or `pipeline/secretary-1932`.
    ("R", re.compile(r"\bsecretary-\d+\b(?!\.\d)"), ANYWHERE),
    # A path reference to a record in a knowledge directory that keeps its old name.
    ("R", re.compile(r"\bprojects/secretary/"), ("state/knowledge/*",)),
    (
        "R",
        None,
        (
            # Append-only history written by the checkpoint: cards, sprints, audit and events.
            "state/board/*",
            # Records written under the names of their time; `LIVE_KNOWLEDGE` is excepted.
            "state/knowledge/*",
            # Run records and claims, appended by the checkpoint.
            "state/runs/*",
            # Curated memory facts quote cards, logs and paths under the names they had.
            "state/memory/facts/*",
        ),
    ),
)


def applies(globs: tuple[str, ...], path: str) -> bool:
    return any(fnmatch.fnmatchcase(path, glob) for glob in globs)


def rows(
    allowlist: tuple[Row, ...], path: str, *, live: tuple[str, ...] = ()
) -> list[tuple[str, re.Pattern[str] | None]]:
    """The allowlist rows for `path`; a path matching `live` gets no whole-file row."""
    is_live = applies(live, path)
    return [
        (cls, pattern)
        for cls, pattern, globs in allowlist
        if applies(globs, path) and not (is_live and pattern is None)
    ]


def violations(
    path: str, text: str | None, allowlist: tuple[Row, ...], *, live: tuple[str, ...] = ()
) -> list[str]:
    """Every match of the old name in `path` and `text` that no allowlist row covers.

    `text` is None for a binary file, whose path is still checked.
    """
    applying = rows(allowlist, path, live=live)
    if any(pattern is None for _, pattern in applying):
        return []
    patterns = [pattern for _, pattern in applying if pattern is not None]
    found = [f"{path}: path carries '{match}'" for match in _uncovered(path, patterns)]
    if text is None:
        return found
    for number, line in enumerate(text.splitlines(), start=1):
        found += [
            f"{path}:{number}: '{match}' in {line.strip()[:160]!r}" for match in _uncovered(line, patterns)
        ]
    return found


def live_root_violations(path: str, text: str | None) -> list[str]:
    """`violations` under the live root's allowlist, where live knowledge gets no history row."""
    return violations(path, text, LIVE_ROOT_ALLOWLIST, live=LIVE_KNOWLEDGE)


def _uncovered(text: str, patterns: list[re.Pattern[str]]) -> list[str]:
    hits = list(OLD_NAME.finditer(text))
    if not hits:
        return []
    allowed = [match.span() for pattern in patterns for match in pattern.finditer(text)]
    return [
        hit.group(0)
        for hit in hits
        if not any(start <= hit.start() and hit.end() <= end for start, end in allowed)
    ]


def text_of(data: bytes) -> str | None:
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None
