"""Small dispatcher helpers kept out of the runtime state machine."""

from __future__ import annotations

import base64
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ummanu.dispatch.state import attempt_request_id, request_token

_ASSIGN_RE = re.compile(r"(?i)\b([A-Z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD)[A-Z0-9_]*)\s*=\s*\S+")
_BLOB_RE = re.compile(r"\b[A-Za-z0-9+=_-]{40,}\b")
_HEX_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _worker_id(task: dict[str, Any]) -> str:
    slug = task.get("workspace", {}).get("slug") or _slug(task.get("title") or task["ref"])
    return f"{task['ref']}-{slug}"[:80].strip("-")


def _legacy_worker_branch(reference: str) -> str:
    return f"pipeline/{reference}"


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return cleaned[:30] or "task"


def _last_marker(task: dict[str, Any], baseline: int, markers: set[str]) -> str | None:
    result = None
    for comment in (task.get("comments") or [])[baseline:]:
        marker = comment.get("marker")
        if marker in markers:
            result = marker
    return result


# Red reviews a card without an observer may collect before it stops asking for a worker round. Low on
# purpose: Blocked asks a person, which is cheaper than more rounds, even for a converging card.
RED_REVIEW_CEILING = 3


def red_review_count(task: dict[str, Any]) -> int:
    """The card's own count of substantive red reviews.

    Durable, since the board keeps every `review:red` comment. A red mechanical gate or CI rollup
    carries no verdict marker and is not counted.
    """
    return sum(1 for comment in (task.get("comments") or []) if comment.get("marker") == "review:red")


# The observer decision is prose in the worker's TASK.md and once more on this hidden line, so a lost
# dispatcher record can read back the instruction the live worker was given.
#
# The copy is base64 because card and decision are arbitrary Markdown that could forge or close any
# fence. The line is written on every worker document, after every section they can write into, so the
# last record is always the dispatcher's own and a round with no decision reads back as none.
_DECISION_RECORD_RE = re.compile(
    r"^<!-- observer-decision generation=(\d+) body=([A-Za-z0-9+/]*={0,2}) -->$", re.MULTILINE
)


def _decision_record_line(generation: int, decision: str) -> str:
    """The hidden line the recovery in `_task_doc_decision` reads back."""
    encoded = base64.b64encode((decision or "").strip().encode("utf-8")).decode("ascii")
    return f"<!-- observer-decision generation={int(generation)} body={encoded} -->"


_PROTOCOL_PREREQUISITES_RECORD_RE = re.compile(
    r"^<!-- protocol-prerequisites generation=(\d+) names=([A-Za-z0-9+/]*={0,2}) -->$", re.MULTILINE
)


def _protocol_prerequisites_record_line(generation: int, prerequisites: Iterable[str]) -> str:
    """The structured prerequisite names the dispatcher, not decision prose, gave the worker."""
    payload = "\n".join(prerequisites)
    encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    return f"<!-- protocol-prerequisites generation={int(generation)} names={encoded} -->"


# The round's report ids, recorded for the same reason: a description can contain a `--request-id`
# token, and scanning for those would admit reports the dispatcher never issued.
#
# Separate from the decision line so the fallbacks stay independent: an undecodable decision reads as
# "no decision", while undecodable ids fall through to what the dispatcher would issue itself.
_ROUND_RECORD_RE = re.compile(
    r"^<!-- report-round generation=(\d+) ids=([A-Za-z0-9+/]*={0,2}) -->$", re.MULTILINE
)


def _round_record_line(generation: int, request_ids: Iterable[str]) -> str:
    """The hidden line naming the report request ids this document handed its worker."""
    payload = "\n".join(sorted(request_ids))
    encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    return f"<!-- report-round generation={int(generation)} ids={encoded} -->"


def _task_doc_round_record(workspace: str) -> tuple[int, set[str]]:
    """The round this checkout's `TASK.md` names, as `(generation, request ids)`.

    The last record wins: the dispatcher writes its own after every section a description or decision
    can reach, on every worker document, so a forged earlier line is outranked.
    """
    if not workspace:
        return 0, set()
    try:
        document = (Path(workspace) / "TASK.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return 0, set()
    records = _ROUND_RECORD_RE.findall(document)
    if not records:
        return 0, set()
    generation, encoded = records[-1]
    try:
        decoded = base64.b64decode(encoded.encode("ascii"), validate=True).decode("utf-8")
    except (ValueError, UnicodeError):
        return 0, set()
    return int(generation), {line for line in decoded.splitlines() if line}


_GATE_RED_PREFIX = "The mechanical validation gate is red"
# Hidden marker line with the SHA-independent failure fingerprint. The visible GitHub `detail` carries
# the head SHA, which changes on every rework commit, so repeats cannot key off it. Stripped before the
# body reaches the worker's TASK.md.
_GATE_FINGERPRINT_PREFIX = "<!-- gate-fingerprint: "


def _last_gate_red_body(task: dict[str, Any]) -> str | None:
    """Most recent mechanical-gate-red bounce comment, for delivery to the rework worker."""
    body = None
    for comment in task.get("comments") or []:
        if comment.get("marker") == "dispatcher" and _GATE_RED_PREFIX in (comment.get("body") or ""):
            body = comment.get("body")
    if not body:
        return None
    lines = body.splitlines()
    if lines and lines[0].strip() == "[dispatcher]":
        lines = lines[1:]
    lines = [line for line in lines if not line.startswith(_GATE_FINGERPRINT_PREFIX)]
    return "\n".join(lines).strip() or None


def _gate_red_repeat_count(task: dict[str, Any], fingerprint: str) -> int:
    """How many times this exact gate-failure fingerprint has already bounced this card."""
    if not fingerprint:
        return 0
    needle = f"{_GATE_FINGERPRINT_PREFIX}{fingerprint} -->"
    return sum(
        1
        for comment in task.get("comments") or []
        if comment.get("marker") == "dispatcher" and needle in (comment.get("body") or "")
    )


WORKER_REPORT_MARKERS = {"report:done", "report:blocked", "report:partial"}
# The actions with an issued report request id, one per report command in `TASK.md`: a request id
# claims its payload, so each block classification needs its own.
_REPORT_ACTIONS = (
    "worker-report-done",
    "worker-report-partial",
    "worker-report-blocked-external_fact",
    "worker-report-blocked-wrong_task_definition",
)


def _round_report_ids(workspace: str, attempt_id: str, reference: str, generation: int) -> set[str]:
    """The report request ids this round issued, each unique to its attempt and generation.

    The checkout answers first, because the live worker holds that document while the dispatcher's
    attempt id may have moved. Only the dispatcher's record line is read, never report commands in the
    text, and only ids of the open generation count.
    """
    recorded_generation, recorded_ids = _task_doc_round_record(workspace)
    from_document = {
        request_id
        for request_id in recorded_ids
        if recorded_generation == generation
        and request_id.endswith(f"-{request_token(reference)}-{generation}")
    }
    if from_document:
        return from_document
    return {attempt_request_id(attempt_id, action, reference, str(generation)) for action in _REPORT_ACTIONS}


def _round_report_marker(audit: Any, reference: str, round_ids: set[str]) -> str | None:
    """The marker of a report that belongs to this round, or None if the round has none yet.

    The request id names the round, not the comment. Only committed events count: `TaskWriter` stages
    its event before writing the comment, so a staged report may not be on the board.
    """
    marker = None
    for event in audit.events(reference, kind="reported"):
        if str(event.get("request_id") or "") not in round_ids:
            continue
        payload = (
            event.get("data") if event.get("record_type") == "board.protocol_event" else event.get("payload")
        )
        candidate = (payload or {}).get("marker") if isinstance(payload, dict) else None
        if candidate in WORKER_REPORT_MARKERS:
            marker = candidate
    return marker


def _round_blocked_report_classification(audit: Any, reference: str, round_ids: set[str]) -> str | None:
    """The current round's exact worker classification, not prose from another round."""
    classification = None
    for event in audit.events(reference, kind="reported"):
        if str(event.get("request_id") or "") not in round_ids:
            continue
        payload = (
            event.get("data") if event.get("record_type") == "board.protocol_event" else event.get("payload")
        )
        if not isinstance(payload, dict) or payload.get("marker") != "report:blocked":
            continue
        value = payload.get("classification")
        if isinstance(value, str) and value:
            classification = value
    return classification


def _round_done_report_body(audit: Any, reference: str, round_ids: set[str]) -> str | None:
    """The body of this round's done report, from the event its request id names."""
    body = None
    for event in audit.events(reference, kind="reported"):
        if str(event.get("request_id") or "") not in round_ids:
            continue
        payload = (
            event.get("data") if event.get("record_type") == "board.protocol_event" else event.get("payload")
        )
        if not isinstance(payload, dict) or payload.get("marker") != "report:done":
            continue
        value = payload.get("body")
        if isinstance(value, str) and value.strip():
            body = value
    return body


def _round_worker_check(audit: Any, reference: str, round_ids: set[str]) -> dict[str, Any] | None:
    """Immutable admission evidence from this round's accepted report, never its body."""
    evidence = None
    for event in audit.events(reference):
        if str(event.get("request_id") or "") not in round_ids:
            continue
        data = (
            event.get("data") if event.get("record_type") == "board.protocol_event" else event.get("payload")
        )
        if isinstance(data, dict) and data.get("marker") == "report:done":
            value = data.get("worker_check")
            evidence = value if isinstance(value, dict) else None
    return evidence


def _last_marker_body(task: dict[str, Any], marker: str) -> str | None:
    """Text of the most recent comment carrying this marker, with the marker line stripped."""
    body = None
    for comment in task.get("comments") or []:
        if comment.get("marker") == marker:
            body = comment.get("body")
    if not body:
        return None
    lines = body.splitlines()
    if lines and lines[0].strip() == f"[{marker}]":
        lines = lines[1:]
    return "\n".join(lines).strip() or None


def _last_review_red_body(task: dict[str, Any]) -> str | None:
    """Findings from the most recent review:red verdict, for delivery to the rework worker."""
    return _last_marker_body(task, "review:red")


def _review_adoption_baseline(task: dict[str, Any]) -> int:
    baseline = len(task.get("comments") or [])
    for index, comment in enumerate(task.get("comments") or []):
        if comment.get("marker") == "report:done":
            baseline = index + 1
    return baseline


def _task_doc_report_generation(workspace: str) -> int:
    """The report generation the worker in this checkout was handed, or 0.

    Survives a lost dispatcher record; read from the record line as in `_task_doc_round_record`.
    """
    return _task_doc_round_record(workspace)[0]


def _task_doc_decision(workspace: str) -> str:
    """The observer decision the worker in this checkout was handed, or "".

    Never substitute the card's newest decision comment: the live worker may not have received it.
    """
    if not workspace:
        return ""
    try:
        document = (Path(workspace) / "TASK.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    records = _DECISION_RECORD_RE.findall(document)
    if not records:
        return ""
    try:
        decoded = base64.b64decode(records[-1][1].encode("ascii"), validate=True)
        return decoded.decode("utf-8").strip()
    except (ValueError, UnicodeError):
        return ""


def _task_doc_decision_id(workspace: str, block: list[str]) -> str:
    """The packet source of the rendered frozen decision, only when exactly one matches."""
    if not workspace or not block[1]:
        return ""
    try:
        document = (Path(workspace) / "TASK.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    # Match the full data block: a source quoted inside arbitrary Markdown cannot replace the source of
    # the instruction on the final hidden line. The hidden body is stripped, and data_block renders
    # control whitespace as literal escapes, so accept those only around the matching body.
    padding = r"(?:\s|\\x(?:0[b-d]|1[c-f]))*"
    pattern = (
        r"^### Applicable observer decision for this round\nsource_event: (\S+)\n\n"
        + re.escape(block[0])
        + r"\n"
        + padding
        + re.escape(block[1])
        + padding
        + r"\n"
        + re.escape(block[2])
        + r"\n"
    )
    identities = set(re.findall(pattern, document, re.MULTILINE)) - {"unknown/unresolved"}
    return identities.pop() if len(identities) == 1 else ""


def _task_doc_protocol_prerequisites(workspace: str) -> tuple[str, ...]:
    """The dispatcher-written prerequisite names in a worker document, or () when absent or malformed."""
    if not workspace:
        return ()
    try:
        document = (Path(workspace) / "TASK.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ()
    records = _PROTOCOL_PREREQUISITES_RECORD_RE.findall(document)
    if not records:
        return ()
    try:
        decoded = base64.b64decode(records[-1][1].encode("ascii"), validate=True).decode("utf-8")
    except (ValueError, UnicodeError):
        return ()
    names = tuple(filter(None, decoded.splitlines()))
    return names if len(set(names)) == len(names) else ()


def _spent_report_generations(task: dict[str, Any]) -> int:
    """A recovery floor under the generations this card has already spent, from its report markers.

    Undershooting would reissue a committed id. A report still waiting to be read belongs to the
    running round and is not counted.
    """
    return sum(
        1
        for comment in (task.get("comments") or [])[: _report_adoption_baseline(task)]
        if comment.get("marker") in WORKER_REPORT_MARKERS
    )


def _report_adoption_baseline(task: dict[str, Any]) -> int:
    """Where to start looking for worker report markers on an adopted card.

    The dispatcher comments after every report it consumes, so markers past its last comment are
    unconsumed. `len(comments)` would hide a finished report and respawn the head to redo the work.
    """
    baseline = 0
    for index, comment in enumerate(task.get("comments") or []):
        if comment.get("marker") == "dispatcher":
            baseline = index + 1
    return baseline


def scrub_host_output(text: str) -> str:
    text = _ASSIGN_RE.sub(r"\1=<redacted>", text)
    return _BLOB_RE.sub(lambda match: match.group(0) if _HEX_RE.match(match.group(0)) else "<redacted>", text)


def safe_one_line(text: object, *, limit: int = 500) -> str:
    """Redact, flatten and bound untrusted host or board text before it enters a prompt or artifact.

    Such text is remote-controlled evidence, so control characters and newlines must not be able to
    open a prompt section or command.
    """
    flattened = "".join(
        " " if ord(char) < 32 or ord(char) == 127 else char for char in scrub_host_output(str(text))
    )
    return re.sub(r"\s+", " ", flattened).strip()[:limit]


def _tail(text: str, lines: int = 40) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])
