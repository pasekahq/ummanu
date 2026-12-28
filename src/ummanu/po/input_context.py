"""Service display metadata and append-only sprint comment positions.

A position belongs to a session and sprint, never to a timestamp. Accepted queue inputs and claimed
feed entries own the boundary; rendering does not.
"""

from __future__ import annotations

from typing import Any

EXCERPT_LIMIT = 1500
# The comments of one input together, in UTF-8 bytes; a smaller context budget lowers it.
COMMENTS_LIMIT_BYTES = 65536


def excerpt(body: str) -> str:
    body = body.strip() or "(empty)"
    if len(body) <= EXCERPT_LIMIT:
        return body
    return (
        body[:EXCERPT_LIMIT] + "\n[Truncated excerpt; read the full body with the native show command below.]"
    )


def comment_position(metadata: dict[str, Any] | None, sprint_ref: str) -> int:
    if not isinstance(metadata, dict) or metadata.get("sprint_ref") != sprint_ref:
        return 0
    position = metadata.get("comment_position")
    return position if type(position) is int and position >= 0 else 0


def comments_limit_bytes(context_budget: int) -> int:
    """How much of a session's context budget the comments of one input may take."""
    return min(COMMENTS_LIMIT_BYTES, context_budget // 4)


def comments_note(sprint_ref: str, comments: list[dict[str, str]], start: int, limit: int) -> str:
    """The comments after `start` in board order: the newest that fit in `limit` bytes, at least one.

    The note counts the older ones it leaves out; the accepted position passes them, so no later input
    brings them.
    """
    kept: list[str] = []
    size = 0
    first = len(comments)
    while first > start:
        comment = comments[first - 1]
        block = (
            f"### Comment {first}: {comment.get('created_at') or 'undated'}\n\n"
            f"{excerpt(comment.get('body') or '')}\n"
        )
        size += len(block.encode("utf-8")) + 1
        if kept and size > limit:
            break
        kept.append(block)
        first -= 1
    lines = [f"## New comments of {sprint_ref}, in board order", ""]
    if first > start:
        left_out = (
            f"[{first - start} older new comments left out, {start + 1} to {first}: together they are too "
            f"long for one input. Read them as `comments[{start}:{first}]` in the JSON of the native show "
            "command below.]"
        )
        lines += [left_out, ""]
    lines += reversed(kept)
    if start >= len(comments):
        lines.append("(none)")
    lines += ["", f"Full comments: `python3 -P -m ummanu sprint show --ref {sprint_ref}`."]
    return "\n".join(lines)
