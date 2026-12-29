"""Best-effort, launch-bound ingestion of Codex's structured session event journal.

A source is accepted only once bound to the exact ``HeadRun`` with its cursor durably written, and every
later read re-proves that binding first. Missing, malformed, ambiguous or unwritable telemetry never
controls launch, delivery, stop, replacement, board state or liveness.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import json
import os
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from ummanu.runtime.codex_preflight import (
    EVENT_CHILD_THREAD_EDGE,
    EVENT_COLLABORATION_CALL,
    EVENT_UNKNOWN_THREAD_EDGE,
    EVENT_UNPARSEABLE_PROVIDER_EVENT,
    FANOUT_TERMINAL_UNKNOWN,
    CodexFanoutPolicyError,
    CodexProviderEventRecorder,
    codex_provider_source_descriptor,
    enforce_provider_event,
)
from ummanu.runtime.head import HeadRun

SOURCE_VERSION = 1
SOURCE_KIND = "codex_session_event_jsonl"


class CodexProviderSourceError(CodexFanoutPolicyError):
    """The run cannot safely attribute a structured provider-event source to itself."""


@dataclass(frozen=True)
class SourceLine:
    """One physical provider event line, including the durable cursor that names it.

    A journal grows to tens of megabytes and most looks need a few of its lines, so a line is hashed and
    parsed only when asked.
    """

    number: int
    raw: str

    @functools.cached_property
    def digest(self) -> str:
        return hashlib.sha256(self.raw.encode("utf-8")).hexdigest()

    @functools.cached_property
    def event(self) -> Any:
        try:
            return json.loads(self.raw)
        except ValueError:  # also a number json refuses to convert
            return _malformed(self.raw)


class CodexProviderEventIngress:
    """One best-effort Codex event source and its exact ``HeadRun``.

    ``persist`` is the lifecycle writer of the role's HeadRun. ``stop`` and ``block`` keep the launch
    owner's callback shape and are never invoked.
    """

    def __init__(
        self,
        run: HeadRun,
        persist: Callable[[HeadRun], None],
        *,
        stop: Callable[[HeadRun, str], None],
        block: Callable[[dict[str, Any]], None],
    ) -> None:
        self.run = run
        self.persist = persist
        self.stop = stop
        self.block = block

    @property
    def source(self) -> dict[str, Any]:
        value = self.run.fanout_policy.get("provider_source")
        return dict(value) if isinstance(value, dict) else {}

    def commit_run(self, run: HeadRun) -> None:
        """Persist the handle/leaf rebinding before source binding or prompt delivery."""
        if not self.run.same_run(run):
            raise CodexProviderSourceError("Codex provider ingress was handed another HeadRun", run=self.run)
        self.persist(run)
        self.run = run

    def bind_before_delivery(self) -> HeadRun:
        """Bind and scan a Codex session before any prompt is sent, returning its handoff run.

        An unavailable or ambiguous recorder cannot prevent delivery.
        """
        self.poll()
        return self.run

    def _bind_new_session(self, source: dict[str, Any]) -> bool:
        """Select the one new journal this run created, or leave the source unbound.

        A candidate must match the immutable preflight descriptor, be absent from the pre-pane baseline
        and name this exact workspace. Anything but one candidate stays unbound for a later attempt, so
        a journal of another head is never borrowed.
        """
        if not _source_descriptor_matches_run(source, self.run):
            self._unknown("Codex provider source descriptor does not match this HeadRun")
            return False
        root = Path(str(source.get("root") or ""))
        if not root.is_dir():
            self._unknown("Codex provider session source root is unavailable")
            return False
        baseline = source.get("baseline")
        if not isinstance(baseline, list) or not all(isinstance(path, str) for path in baseline):
            self._unknown("Codex provider source baseline is malformed")
            return False
        candidates: list[tuple[Path, dict[str, Any], list[SourceLine]]] = []
        try:
            paths = list(root.rglob("*.jsonl"))
            root_resolved = root.resolve(strict=True)
        except OSError:
            self._unknown("Codex provider session source cannot be enumerated")
            return False
        baseline_paths = set(baseline)
        for path in paths:
            try:
                resolved_path = path.resolve(strict=True)
                if not resolved_path.is_relative_to(root_resolved):
                    continue
                resolved = str(resolved_path)
            except (OSError, ValueError):
                continue
            if resolved in baseline_paths:
                continue
            parsed = _read_source(path)
            if parsed is None:
                continue
            meta, lines = parsed
            if str(meta.get("cwd") or "") != str(Path(self.run.workspace).resolve(strict=False)):
                continue
            session_id = str(meta.get("session_id") or "")
            parent = _parent_thread(lines, session_id=session_id)
            if not session_id or not parent:
                continue
            candidates.append((path, {"session_id": session_id, "parent_thread_id": parent}, lines))
        if len(candidates) != 1:
            self._unknown(
                "Codex provider source is unbound: expected exactly one new session with a parent thread"
            )
            return False
        path, identity, lines = candidates[0]
        parent_line = next(
            line
            for line in lines
            if _is_parent_anchor(
                line.event,
                identity["parent_thread_id"],
                identity["session_id"],
            )
        )
        first_line = lines[0]
        # Binding extends the preflight descriptor and never replaces it: every later poll checks the
        # same HeadRun facts.
        bound = {
            **source,
            "state": "bound",
            "path": str(path.resolve(strict=False)),
            "session_id": identity["session_id"],
            "parent_thread_id": identity["parent_thread_id"],
            # Anchors the selected range before anything in it is classified. After a crash the scan
            # resumes at cursor zero and can still prove that neither endpoint changed.
            "initial_range": {
                "first": {"line": first_line.number, "digest": first_line.digest},
                "root": {"line": parent_line.number, "digest": parent_line.digest},
                "last": {"line": lines[-1].number, "digest": lines[-1].digest},
                "digest": _range_digest(lines),
            },
            "cursor": {"line": 0, "digest": first_line.digest},
            "bound_at": _now(),
        }
        self._replace_source(bound)
        # A binding that could not be persisted never happened: the caller keeps the unbound source.
        return str(self.source.get("state") or "") == "bound"

    def poll(self) -> None:
        """Bind a still-unbound source, then consume every new provider event.

        Each poll retries the binding, so a journal that appears after launch is still picked up. A
        freshly bound journal is scanned from its first raw line, preamble included.
        """
        source = self.source
        if str(source.get("state") or "") == "unbound" and not self._bind_new_session(source):
            # The typed reason is already recorded; the generic diagnostic below must not replace it.
            return
        source = self.source
        if str(source.get("state") or "") != "bound":
            self._unknown("Codex provider source is not bound during lifecycle recovery")
            return
        parsed = self._verify_binding(source)
        if parsed is None:
            return
        _meta, lines = parsed
        cursor = source.get("cursor")
        if not isinstance(cursor, dict):
            self._unknown("Codex provider source cursor is missing")
            return
        cursor_line = cursor.get("line")
        cursor_digest = str(cursor.get("digest") or "")
        if not isinstance(cursor_line, int) or cursor_line < 0 or not cursor_digest:
            self._unknown("Codex provider source cursor is malformed")
            return
        if cursor_line == 0:
            # A sentinel for "nothing scanned"; `_verify_binding` proved the first line's digest.
            fresh = lines
        else:
            prior = next((line for line in lines if line.number == cursor_line), None)
            if prior is None or prior.digest != cursor_digest:
                self._unknown("Codex provider source cursor no longer matches the bound event journal")
                return
            fresh = [line for line in lines if line.number > cursor_line]
        # An ordinary line only moves the advisory cursor, written once at the end of the scan or with
        # the next event. A crash before that rescans lines that produce no events, so no effect repeats.
        unsaved: SourceLine | None = None
        for line in fresh:
            events = list(
                _provider_events(
                    line.event,
                    str(source.get("parent_thread_id") or ""),
                    raw_event_digest=line.digest,
                )
            )
            if not events:
                unsaved = line
                continue
            unsaved = None
            for raw_event in events:
                durable_run = self.run
                run = self._run_at_cursor(source, line)
                recorder = CodexProviderEventRecorder(
                    run,
                    self._persist,
                    expected_parent_thread_id=str(source.get("parent_thread_id") or ""),
                )
                outcome = enforce_provider_event(
                    recorder,
                    raw_event,
                    source_sequence=line.number,
                    source_location=f"{source.get('path')}:{line.number}",
                    stop=self.stop,
                    block=self.block,
                )
                # The recorder is this line's only writer. If it could not save, the cursor was not
                # durable either, so the preceding run is kept.
                self.run = outcome.run if outcome.event else durable_run
        if unsaved is not None:
            self._advance_cursor(source, unsaved)

    def _verify_binding(self, source: Mapping[str, Any]) -> tuple[dict[str, Any], list[SourceLine]] | None:
        if not _source_descriptor_matches_run(source, self.run):
            self._unknown("Codex provider source descriptor does not match this HeadRun")
            return None
        if (
            source.get("version") != SOURCE_VERSION
            or source.get("kind") != SOURCE_KIND
            or not str(source.get("path") or "")
            or not str(source.get("session_id") or "")
            or not str(source.get("parent_thread_id") or "")
        ):
            self._unknown("Codex provider source identity is malformed")
            return None
        root = Path(str(source.get("root") or ""))
        path = Path(str(source.get("path") or ""))
        try:
            root_resolved = root.resolve(strict=True)
            path_resolved = path.resolve(strict=True)
            if not path_resolved.is_relative_to(root_resolved) or path_resolved.suffix != ".jsonl":
                raise OSError("source path is outside the bound Codex session root")
        except (OSError, ValueError):
            self._unknown("Codex provider source path is unreadable or outside its bound root")
            return None
        parsed = _read_source(path_resolved)
        if parsed is None:
            self._unknown("Codex provider source cannot be read as structured JSONL")
            return None
        meta, lines = parsed
        if (
            str(meta.get("session_id") or "") != str(source.get("session_id") or "")
            or str(meta.get("cwd") or "") != str(Path(self.run.workspace).resolve(strict=False))
            or _parent_thread(lines, session_id=str(meta.get("session_id") or ""))
            != str(source.get("parent_thread_id") or "")
        ):
            self._unknown("Codex provider source identity no longer matches this HeadRun")
            return None
        if not _initial_range_matches(source, lines):
            self._unknown("Codex provider source initial range no longer matches this HeadRun")
            return None
        return meta, lines

    def _advance_cursor(self, source: Mapping[str, Any], line: SourceLine) -> None:
        self._replace_source({**dict(source), "cursor": {"line": line.number, "digest": line.digest}})

    def _run_at_cursor(self, source: Mapping[str, Any], line: SourceLine) -> HeadRun:
        policy = dict(self.run.fanout_policy)
        policy["provider_source"] = {
            **dict(source),
            "cursor": {"line": line.number, "digest": line.digest},
        }
        return self.run.with_fanout_policy(policy)

    def _replace_source(self, source: dict[str, Any]) -> None:
        policy = dict(self.run.fanout_policy)
        policy["provider_source"] = source
        updated = self.run.with_fanout_policy(policy)
        try:
            self.persist(updated)
        except Exception:  # noqa: BLE001 - advisory cursor telemetry never fails its caller
            # Do not keep a source state in memory that is not durable.
            return
        self.run = updated

    def _persist(self, run: HeadRun) -> None:
        self.persist(run)

    def _unknown(self, reason: str) -> None:
        policy = dict(self.run.fanout_policy)
        policy["state"] = "unknown"
        policy["terminal_state"] = FANOUT_TERMINAL_UNKNOWN
        policy["reason"] = reason
        updated = self.run.with_fanout_policy(policy)
        try:
            self.persist(updated)
        except Exception:  # noqa: BLE001 - diagnostic telemetry never fails its caller
            # The prior durable run stays authoritative.
            return
        self.run = updated


def _source_descriptor_matches_run(source: Mapping[str, Any], run: HeadRun) -> bool:
    """Whether the persisted source retained the immutable descriptor preflight wrote."""
    expected = codex_provider_source_descriptor(run)
    return all(source.get(name) == value for name, value in expected.items())


@dataclass(frozen=True)
class _Reading:
    """One journal as last read: `complete` lines and `offset` bytes end with its last newline.

    `tail` is the last of those bytes: a file that still has them there has only grown.
    """

    identity: tuple[int, int, int, int]
    offset: int
    tail: bytes
    complete: int
    lines: list[SourceLine]


_TAIL_BYTES = 4096
#: The journals of a worker and its reviewer: one card's looks alternate between these.
_KEPT_READINGS = 2
_READINGS: contextvars.ContextVar[OrderedDict[Path, _Reading] | None] = contextvars.ContextVar(
    "codex_source_readings", default=None
)


@contextlib.contextmanager
def shared_source_readings() -> Iterator[None]:
    """Let the looks inside, one tick's, share each journal's reading and add only its new end to it.

    Outside, every look reads the file: a long-lived process keeps no journal in memory.
    """
    token = _READINGS.set(OrderedDict())
    try:
        yield
    finally:
        _READINGS.reset(token)


def _read_lines(path: Path) -> list[SourceLine]:
    readings = _READINGS.get()
    # Taken out until the read succeeds, so a failed one leaves nothing to build on.
    known = readings.pop(path, None) if readings is not None else None
    with path.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if known is None or known.identity != identity:
            known = _read_on(handle, identity, known, readings)
    if readings is not None:
        readings[path] = known
    return known.lines


def _read_on(
    handle: BinaryIO,
    identity: tuple[int, int, int, int],
    known: _Reading | None,
    readings: OrderedDict[Path, _Reading] | None,
) -> _Reading:
    """The journal up to the size in `identity`, adding to `known` when the file only grew since."""
    size = identity[2]
    if known is not None:
        handle.seek(known.offset - len(known.tail))
        if (
            known.identity[:2] != identity[:2]
            or known.identity[2] > size
            or handle.read(len(known.tail)) != known.tail
        ):
            known = None
            handle.seek(0)
    while readings and len(readings) >= _KEPT_READINGS:  # before the next one is in memory too
        readings.popitem(last=False)
    offset, tail = (known.offset, known.tail) if known is not None else (0, b"")
    lines = known.lines[: known.complete] if known is not None else []
    data = handle.read(size - offset)
    end = data.rfind(b"\n") + 1
    lines += _numbered(data[:end], len(lines))
    complete = len(lines)
    lines += _numbered(data[end:], complete)
    return _Reading(
        identity, offset + end, (tail + data[max(0, end - _TAIL_BYTES) : end])[-_TAIL_BYTES:], complete, lines
    )


def _numbered(data: bytes, before: int) -> list[SourceLine]:
    return [
        SourceLine(number, raw) for number, raw in enumerate(data.decode("utf-8").splitlines(), before + 1)
    ]


def _read_source(path: Path) -> tuple[dict[str, Any], list[SourceLine]] | None:
    try:
        lines = _read_lines(path)
    except (OSError, UnicodeError):
        return None
    for line in lines:
        if '"session_meta"' not in line.raw:
            continue
        event = line.event
        if not isinstance(event, dict) or event.get("type") != "session_meta":
            continue
        payload = event.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        session_id = payload.get("session_id") or payload.get("id") or event.get("session_id")
        cwd = payload.get("cwd") or event.get("cwd")
        if isinstance(session_id, str) and isinstance(cwd, str):
            return {"session_id": session_id, "cwd": cwd}, lines
    return {}, lines


def _parent_thread(lines: Iterable[SourceLine], *, session_id: str = "") -> str:
    # The first ``thread.started`` is the root; later ones cannot rewrite it, and `_provider_events`
    # records them as unknown relations. Codex 0.147's interactive journal has no such event: there the
    # ``session_meta`` session id is the root thread id.
    for line in lines:
        if not any(name in line.raw for name in _PARENT_STARTED):
            continue
        view = _event_view(line.event)
        parent = str(view.get("thread_id") or "")
        if parent and _is_parent_started(view):
            return parent
    return session_id


def _is_parent_anchor(event: Any, parent_thread_id: str, session_id: str) -> bool:
    """Whether one physical line proves the selected journal's root identity."""
    view = _event_view(event)
    if _is_parent_started(view):
        return str(view.get("thread_id") or "") == parent_thread_id
    if not isinstance(event, Mapping) or event.get("type") != "session_meta":
        return False
    payload = event.get("payload")
    payload = payload if isinstance(payload, Mapping) else {}
    recorded = payload.get("session_id") or payload.get("id") or event.get("session_id")
    return bool(session_id and parent_thread_id == session_id and recorded == session_id)


def _initial_range_matches(source: Mapping[str, Any], lines: list[SourceLine]) -> bool:
    """Verify the source span persisted before its first scan.

    A restarted scanner may resume its cursor only while that exact range is unchanged.
    """
    initial = source.get("initial_range")
    if not isinstance(initial, Mapping) or not lines:
        return False
    first = initial.get("first")
    root = initial.get("root")
    last = initial.get("last")
    expected_digest = str(initial.get("digest") or "")
    if not isinstance(first, Mapping) or not isinstance(root, Mapping) or not isinstance(last, Mapping):
        return False
    first_line = lines[0]
    if first.get("line") != first_line.number or str(first.get("digest") or "") != first_line.digest:
        return False
    root_line = root.get("line")
    root_digest = str(root.get("digest") or "")
    if not isinstance(root_line, int) or root_line < first_line.number or not root_digest:
        return False
    root_record = next((line for line in lines if line.number == root_line), None)
    if root_record is None or root_record.digest != root_digest:
        return False
    if not _is_parent_anchor(
        root_record.event,
        str(source.get("parent_thread_id") or ""),
        str(source.get("session_id") or ""),
    ):
        return False
    last_line = last.get("line")
    if not isinstance(last_line, int) or last_line < root_line or not expected_digest:
        return False
    initial_lines = [line for line in lines if line.number <= last_line]
    return (
        len(initial_lines) == last_line
        and bool(initial_lines)
        and initial_lines[-1].digest == str(last.get("digest") or "")
        and _range_digest(initial_lines) == expected_digest
    )


def _range_digest(lines: Iterable[SourceLine]) -> str:
    """Digest an ordered journal range without persisting provider event content."""
    digest = hashlib.sha256()
    for line in lines:
        digest.update(str(line.number).encode("ascii"))
        digest.update(b":")
        digest.update(line.digest.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _provider_events(event: Any, expected_parent: str, *, raw_event_digest: str) -> Iterable[dict[str, Any]]:
    """Map one journal line to policy events.

    ``raw_event_digest`` is the SHA-256 of the exact JSONL line, passed to the recorder as an internal
    field and stored as the event record's ``raw_event_digest``.
    """
    source = {"_ummanu_raw_event_digest": raw_event_digest}
    if isinstance(event, dict) and event.get("_ummanu_malformed_provider_event"):
        yield {
            "type": EVENT_UNPARSEABLE_PROVIDER_EVENT,
            "parent_thread_id": expected_parent,
            "provider_event": event,
            **source,
        }
        return
    if not isinstance(event, dict):
        yield {
            "type": EVENT_UNPARSEABLE_PROVIDER_EVENT,
            "parent_thread_id": expected_parent,
            "provider_event": event,
            **source,
        }
        return
    view = _event_view(event)
    if _is_parent_started(view):
        thread_id = str(view.get("thread_id") or "")
        if thread_id != expected_parent:
            yield {
                "type": EVENT_UNKNOWN_THREAD_EDGE,
                "parent_thread_id": thread_id,
                "provider_event": event,
                **source,
            }
        return
    item = view.get("item")
    if not isinstance(item, Mapping):
        return
    item_type = str(item.get("type") or "")
    # The TUI journal spells it ``CollabAgentToolCall``, the documented exec stream
    # ``collab_tool_call``. These are decoder shapes, never an allow-list of collaboration capability.
    if item_type not in {"collab_tool_call", "CollabAgentToolCall"}:
        if _collaboration_shaped(item_type):
            yield {
                "type": EVENT_UNKNOWN_THREAD_EDGE,
                "parent_thread_id": str(item.get("sender_thread_id") or view.get("thread_id") or ""),
                "tool": str(item.get("tool") or ""),
                "provider_event": event,
                **source,
            }
        return
    parent = str(item.get("sender_thread_id") or view.get("thread_id") or "")
    tool = str(item.get("tool") or "")
    receivers = item.get("receiver_thread_ids")
    if receivers is not None and not isinstance(receivers, list):
        yield {
            "type": EVENT_UNKNOWN_THREAD_EDGE,
            "parent_thread_id": parent,
            "tool": tool,
            "provider_event": event,
            **source,
        }
        return
    children = [str(child) for child in receivers if str(child)] if isinstance(receivers, list) else []
    if children:
        for child in children:
            yield {
                "type": EVENT_CHILD_THREAD_EDGE,
                "parent_thread_id": parent,
                "child_thread_id": child,
                "tool": tool,
                "provider_event": event,
                **source,
            }
        return
    yield {
        "type": EVENT_COLLABORATION_CALL,
        "parent_thread_id": parent,
        "tool": tool,
        "provider_event": event,
        **source,
    }


def _malformed(raw: str) -> dict[str, Any]:
    # Retain no event content; the event record carries the digest of the raw line.
    return {"_ummanu_malformed_provider_event": True, "length": len(raw)}


def _event_view(event: Any) -> Mapping[str, Any]:
    """The provider event inside Codex's ``event_msg`` journal envelope, or a direct event object."""
    if not isinstance(event, Mapping):
        return {}
    payload = event.get("payload")
    if event.get("type") == "event_msg" and isinstance(payload, Mapping):
        return payload
    return event


_PARENT_STARTED = ("thread.started", "thread_started")


def _is_parent_started(event: Mapping[str, Any]) -> bool:
    return str(event.get("type") or "") in _PARENT_STARTED


def _collaboration_shaped(item_type: str) -> bool:
    """Whether an unrecognised item is recorded as an unknown thread edge instead of ignored."""
    return "collab" in item_type.lower() or "agenttoolcall" in item_type.lower()


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")
