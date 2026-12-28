"""Workflow trigger proofs for PR bases and post-merge branch pushes.

Only readable workflows unanimously refusing a base prove impossibility;
missing, unreadable or admitting workflows leave external checks possible.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

_WORKFLOW_DIR = Path(".github") / "workflows"
_PR_EVENTS = ("pull_request", "pull_request_target")
# The event a release merge raises on the integration base.
_PUSH_EVENTS = ("push",)


# The pieces of a branch filter: an escaped character, a set, a wildcard, a quantifier, a plain character.
_PATTERN_PIECE_RE = re.compile(
    r"\\(.)|(\[(?:[A-Za-z0-9](?:-[A-Za-z0-9])?)+\])|(\*\*/|\*\*?)|([?+])|([^\\\[\]])", re.DOTALL
)


def _branch_pattern_matches(pattern: str, branch: str) -> bool | None:
    """GitHub's branch filter glob, or None when the pattern is not one this function can read.

    `*` stops at a `/` and `**` does not; `?` is zero or one and `+` one or more of the preceding
    character or `[...]` set; a backslash takes the next character literally.
    """
    expression, position, quantifiable = "", 0, False
    while position < len(pattern):
        piece = _PATTERN_PIECE_RE.match(pattern, position)
        if piece is None:
            return None
        escaped, charset, wildcard, quantifier, plain = piece.groups()
        if quantifier:
            if not quantifiable:
                return None
            expression += quantifier
        elif wildcard:
            if wildcard == "**/" and position and pattern[position - 1] != "/":
                # GitHub documents `**/` only as a whole path segment, where it also stands for none.
                return None
            expression += {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}[wildcard]
        else:
            expression += charset or re.escape(escaped or plain)
        quantifiable = not (quantifier or wildcard)
        position = piece.end()
    try:
        return re.fullmatch(expression, branch) is not None
    except re.error:
        # A set whose range runs backwards.
        return None


def _event_triggers_base(spec: object, base: str, *, event: str = "pull_request") -> bool:
    """Would this `on: <event>:` block fire for `base` (the PR's base, or the pushed branch)?

    A pattern that cannot be read proves nothing, so it counts as one that lets the event fire.
    """
    if not isinstance(spec, dict):
        # No filter at all: fires for every base.
        return True
    include = spec.get("branches")
    exclude = spec.get("branches-ignore")
    if event == "push" and include is None and exclude is None and ("tags" in spec or "tags-ignore" in spec):
        # A push filter that names only tags never fires for a branch.
        return False
    if isinstance(exclude, list) and any(_branch_pattern_matches(str(item), base) for item in exclude):
        return False
    if isinstance(include, list):
        return any(_branch_pattern_matches(str(item), base) is not False for item in include)
    return True


def _workflow_triggers_base(document: object, base: str, events: tuple[str, ...] = _PR_EVENTS) -> bool:
    """Whether one parsed workflow declares a trigger among `events` that admits `base`.

    YAML 1.1 reads a bare `on:` key as the boolean true, so both spellings are looked up.
    """
    if not isinstance(document, dict):
        return False
    triggers = document.get("on", document.get(True))
    if isinstance(triggers, str):
        return triggers in events
    if isinstance(triggers, list):
        return any(str(item) in events for item in triggers)
    if isinstance(triggers, dict):
        for event in events:
            if event in triggers and _event_triggers_base(triggers[event], base, event=event):
                return True
    return False


def _workflows_missing_base(workspace: str, base: str, events: tuple[str, ...]) -> list[str] | None:
    """The workflow files read when none of them fires on `events` for `base`, else None.

    None also covers a missing directory, no files and an unparsable file: nothing is established.
    """
    root = Path(workspace) / _WORKFLOW_DIR
    try:
        files = sorted(path for path in root.iterdir() if path.suffix in (".yml", ".yaml") and path.is_file())
    except OSError:
        return None
    if not files:
        return None
    names = []
    for path in files:
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            return None
        if _workflow_triggers_base(document, base, events):
            return None
        names.append(path.name)
    return names


def _listed_workflows(names: list[str]) -> str:
    return ", ".join(names[:6]) + (", …" if len(names) > 6 else "")


def _impossible_trigger_reason(workspace: str, base: str) -> str:
    """Why no workflow of this candidate can check a PR into `base`, or "" when that is not proven."""
    names = _workflows_missing_base(workspace, base, _PR_EVENTS)
    if names is None:
        return ""
    return (
        f"no workflow in this candidate triggers on a pull request into `{base}` "
        f"({len(names)} workflow file(s) read: {_listed_workflows(names)}), so GitHub will never create a check-run "
        "for it: this rollup is empty because nothing can fill it, not because CI is still starting"
    )


def push_trigger_absent_reason(workspace: str, base: str) -> str:
    """Why a push to `base` starts no workflow of this checkout, or "" when that is not proven."""
    names = _workflows_missing_base(workspace, base, _PUSH_EVENTS)
    if names is None:
        return ""
    return (
        f"no workflow triggers on a push to `{base}` ({len(names)} workflow file(s) read: "
        f"{_listed_workflows(names)}), so the merge starts no CI run on the base"
    )
