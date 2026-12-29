"""Durable cleanup obligations, their file layout and replay eligibility.

Board, tasks and sprints request settlement here; only CleanupOwner in dispatch.cleanup performs it.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import hashlib
import json
import math
import os
import shutil
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from ummanu.dispatch.ownership import Deferred, _allowance, _check, journal_mutation, serialized
from ummanu.dispatch.tick_telemetry import tick_count
from ummanu.dispatch.types import HostError

# Any of these naming a value means a head may have run for the attempt.
_HEAD_FIELDS = (
    "head",
    "review_head",
    "handle",
    "review_handle",
    "leaf",
    "worker_leaf",
    "review_leaf",
    "pid_file",
    "worker_pid_file",
    "review_pid_file",
    "head_run",
    "worker_head_run",
    "review_head_run",
)


def _merge_head(heads: list[dict[str, Any]], raw: dict[str, Any]) -> None:
    """Keep one entry per (run_id, scope_generation): the latest view replaces it.

    A confirmed exit is never replaced by an older, still-running view of that run.
    """
    key = (raw.get("run_id"), raw.get("scope_generation") or "")
    for index, old in enumerate(heads):
        if (old.get("run_id"), old.get("scope_generation") or "") == key:
            if old.get("lifecycle") != "exited" or raw.get("lifecycle") == "exited":
                heads[index] = copy.deepcopy(raw)
            return
    heads.append(copy.deepcopy(raw))


def _compact_heads(heads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    compact: list[dict[str, Any]] = []
    for raw in heads:
        _merge_head(compact, raw)
    return compact


#: An open obligation is attempted at most once per this many seconds, by every entrypoint, across
#: restarts and concurrent owners.
RETRY_COOLDOWN = 3600.0
#: How long a settled obligation stays among the files every replay scan reads.
SETTLED_AFTER = 30 * 86400.0
#: The most settled obligations one replay moves aside, so the ownership lock is held briefly.
SETTLED_BATCH = 200
#: Final outcomes decided from current facts: dead ends or a proved transfer of the old obligation.
TERMINAL_KINDS = (
    "workspace-disappeared",
    "registration-without-directory",
    "project-unregistered",
    "follows",
    "attempt-replaced",
)


def _terminal(intent: dict[str, Any]) -> dict[str, Any] | None:
    """The intent's terminal outcome, if it has a well-formed one; anything else is no outcome."""
    terminal = intent["progress"].get("terminal")
    if (
        intent["status"] == "preserved"
        and isinstance(terminal, dict)
        and terminal.get("kind") in TERMINAL_KINDS
    ):
        return terminal
    return None


#: A refusal before any effect, so it buys no cooldown. Matched in stored journals: never reword it.
CLOSE_UNFINISHED = "observer closeout has no completed close handoff"


def _card_settled(intent: dict[str, Any]) -> bool:
    """Whether the obligation holds nothing back: completed, or preserved with its stop and claim proof."""
    progress = intent["progress"]
    return bool(
        intent["status"] == "completed"
        or (
            intent["status"] == "preserved"
            and (progress.get("preservation_verified") or _terminal(intent))
            and progress.get("heads_stopped")
            and progress.get("claim_settled")
        )
    )


def _next_attempt(intent: dict[str, Any]) -> float | None:
    """The stored due time, or None when it is absent, malformed or does not apply."""
    if intent.get("reason") == CLOSE_UNFINISHED:
        return None
    retry = intent.get("retry")
    due = retry.get("next_attempt_at") if isinstance(retry, dict) else None
    if isinstance(due, bool) or not isinstance(due, (int, float)):
        return None
    try:
        # An integer beyond float range is malformed, not a crash.
        value = float(due)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def _attempt_open(intent: dict[str, Any]) -> bool:
    """Whether a replay may act on this obligation at all, whenever its next attempt is due."""
    return intent["status"] in {"pending", "preserved"} and _terminal(intent) is None


def _attempt_due(intent: dict[str, Any], now: float) -> bool:
    """The one replay eligibility policy: only an open obligation is ever due.

    Without a usable due time the attempt is due now. A due time more than one cooldown ahead cannot
    come from this clock, so it is distrusted: one early attempt re-anchors it and nothing stays
    hidden.
    """
    if not _attempt_open(intent):
        return False
    due = _next_attempt(intent)
    return due is None or due <= now or due > now + RETRY_COOLDOWN


def _never_launched(intent: dict[str, Any]) -> bool:
    """An observer record stating that no launch was attempted; a missing field is no such proof."""
    record = intent["record"]
    return (
        intent["task"].get("kind") == "observer"
        and not intent["heads"]
        and record.get("launches") == 0
        and record.get("head_possible") is False
        and not any(
            record.get(field) for field in ("handle", "leaf", "pid_file", "head_run", "launch_intent")
        )
    )


def _begin_attempt(intent: dict[str, Any]) -> None:
    """Revoke the previous settlement signal before any effect of a new attempt.

    `heads_proven` keeps an earlier proof until this attempt looks at the heads itself: a refusal
    before that, or a crash, says nothing about them and gives the signal back.
    """
    intent["status"] = "pending"
    intent["reason"] = ""
    if intent["progress"].get("heads_stopped"):
        intent["progress"]["heads_proven"] = True
    intent["progress"]["heads_stopped"] = False
    intent["progress"]["preservation_verified"] = False
    intent["progress"].pop("awaits_cards", None)
    intent["progress"].pop("terminal", None)


def _json_names(directory: Path, what: str) -> list[str]:
    """The sorted stems of `directory`'s `*.json` files; a missing directory has none.

    The allowance is checked per entry and a scan cut short raises `Deferred`, so no caller takes a
    partial listing for the whole directory.
    """
    names: list[str] = []
    try:
        scan = os.scandir(directory)
    except FileNotFoundError:
        return names
    with scan:
        for entry in scan:
            _check(what)
            if entry.name.endswith(".json"):
                names.append(entry.name[: -len(".json")])
    return sorted(names)


#: Bound on every active journal file, checked at the one publication seam; the archived v1 document
#: is exempt.
INTENT_FILE_LIMIT = 1_000_000
_LAYOUT_VERSION = 2
_HEX = "0123456789abcdef"
_MAX_GENERATED_DEPTH = 64
# The fan-out attestation a cleanup head keeps: its verdict, the binding a HeadRun read checks, and
# the first events. The rest is launch telemetry that no stop, fence or settlement reads.
_FANOUT_KEPT = (
    "version",
    "state",
    "terminal_state",
    "reason",
    "run_id",
    "role",
    "model",
    "binary_path",
    "binary_digest",
    "cli_version",
    "tool_schema_digest",
    "provider_schema_verdict",
    "event_count",
)
_FANOUT_EVENTS_KEPT = 8
_HEAD_RUN_FIELDS = ("head_run", "worker_head_run", "review_head_run")
# The dispatcher record fields CleanupOwner, admission, stop and settlement read; the rest is the
# record's own telemetry. `gate_pr_authorship` names the card's pull request to a cancel that comes
# after the record is gone; `gate_published_ref` proves to a later attempt which commit of the
# card's remote branch is the gate's own.
_RECORD_KEPT = (
    "attempt_id",
    "worker",
    "workspace",
    "sprint",
    "generation",
    "launches",
    "launched_at",
    "head_possible",
    "launch_intent",
    "gate_pr_authorship",
    "gate_published_ref",
    *_HEAD_FIELDS,
)


def _compact_run(raw: Any) -> Any:
    """A cleanup copy of one persisted HeadRun: identity, lifecycle and stop receipt intact."""
    if not isinstance(raw, dict) or not isinstance(raw.get("fanout_policy"), dict):
        return raw
    from ummanu.runtime.head import HeadRun, HeadRunError, TaskRefError

    try:
        # The verdict as a HeadRun read sees it, so dropping the source can never upgrade it.
        policy = HeadRun.from_json(raw).fanout_policy
    except (HeadRunError, TaskRefError):
        policy = raw["fanout_policy"]
    compact = {name: policy[name] for name in _FANOUT_KEPT if name in policy}
    if isinstance(compact.get("reason"), str):
        compact["reason"] = compact["reason"][:500]
    events = policy.get("events")
    if isinstance(events, list):
        # A non-empty log stays non-empty, so a read never upgrades it to a clean policy.
        compact["events"] = events[:_FANOUT_EVENTS_KEPT]
        if len(events) > _FANOUT_EVENTS_KEPT:
            compact["event_count"] = len(events)
    elif "events" in policy:
        compact["events"] = events
    return {**raw, "fanout_policy": compact}


def _compact_record_runs(record: dict[str, Any]) -> dict[str, Any]:
    record = dict(record)
    for field in _HEAD_RUN_FIELDS:
        if isinstance(record.get(field), dict):
            record[field] = _compact_run(record[field])
    launch = record.get("launch_intent")
    if isinstance(launch, dict) and isinstance(launch.get("head_run"), dict):
        record["launch_intent"] = {**launch, "head_run": _compact_run(launch["head_run"])}
    return record


# What makes a workspace the recorded one. `tip` and `admin_head` move with the worker's own commits.
_OWNERSHIP_FIELDS = (
    "repo",
    "common",
    "workspace",
    "device",
    "inode",
    "admin",
    "gitfile",
    "branch",
    "admin_device",
    "admin_inode",
    "admin_gitdir",
    "admin_commondir",
)


def cleanup_record(record: dict[str, Any]) -> dict[str, Any]:
    """The projection of a dispatcher record an obligation keeps (see `_RECORD_KEPT`)."""
    kept = {field: record[field] for field in _RECORD_KEPT if field in record}
    launch = kept.get("launch_intent")
    if isinstance(launch, dict):
        kept["launch_intent"] = {"head_run": launch["head_run"]} if "head_run" in launch else {}
    # Compacted before the copy, so the dropped launch telemetry is never copied.
    return copy.deepcopy(_compact_record_runs(kept))


def move_tip(intent: dict[str, Any], tip: str) -> None:
    """Record `tip` as the one to prove, also beside a conflicting checkout, so no replay moves it back."""
    intent["identity"] = {**intent["identity"], "tip": tip}
    if conflict := intent.get("identity_conflict"):
        intent["identity_conflict"] = {**conflict, "identity": {**conflict["identity"], "tip": tip}}
    intent.pop("commit_proof", None)


def _compact_intent(intent: dict[str, Any]) -> None:
    """In place, so the caller's copy and the stored one compare equal afterwards."""
    # Stored lists can predate keying heads by run and generation.
    intent["heads"] = _compact_heads([_compact_run(head) for head in intent["heads"]])
    intent["record"] = _compact_record_runs(intent["record"])


def _generated_directory(root: Path, depth: int) -> Path:
    return root / ("generated" if depth == 1 else f"generated-{depth}")


def _generated_buckets(generated: dict[str, str], depth: int) -> dict[str, bytes]:
    """Every path -> digest entry, in buckets named by the first `depth` hex digits of its path's hash."""
    buckets: dict[str, dict[str, str]] = {}
    for name, digest in generated.items():
        buckets.setdefault(hashlib.sha256(name.encode()).hexdigest()[:depth], {})[name] = digest
    return {prefix: json.dumps(bucket, sort_keys=True).encode() for prefix, bucket in buckets.items()}


def _generated_layout(generated: dict[str, str], depth: int) -> tuple[int, dict[str, bytes]]:
    """The shallowest depth from `depth` whose every bucket fits the file bound, with its buckets.

    A map that fits at no depth is refused before anything is written.
    """
    while depth <= _MAX_GENERATED_DEPTH:
        buckets = _generated_buckets(generated, depth)
        if all(len(body) <= INTENT_FILE_LIMIT for body in buckets.values()):
            return depth, buckets
        depth += 1
    raise HostError(
        "cleanup generated digests cannot be stored under the "
        f"{INTENT_FILE_LIMIT}-byte file bound; nothing was published"
    )


def _replace_file(path: Path, body: bytes) -> None:
    """Atomic replace with the file and its directory entry durable before return."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".cleanup-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
        _fsync_directory(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _fsync_directory(path: Path) -> None:
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _valid_intent(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("task"), dict)
        and isinstance(value.get("record"), dict)
        and isinstance(value.get("heads"), list)
        and isinstance(value.get("progress"), dict)
        and isinstance(value.get("status"), str)
        and isinstance(value.get("disposition"), str)
    )


class CleanupJournal:
    """One file per obligation under dispatcher/cleanup/, each atomically replaced with fsync.

    `meta.json` holds the replay cursor and the generated depth d, `intents/<key>.json` one intent,
    and `generated/` (d=1) or `generated-<d>/` the generated-file digests, in buckets named by the
    first d hex digits of each path's hash. A bucket that would outgrow the file bound deepens the
    whole map: the meta switch publishes the new depth and only then is the old one removed.

    `settled/<key>.json` holds the obligations settled over `SETTLED_AFTER` ago. Every read by key or
    card finds them, the replay scan does not; a write moves one back, and until its old file is gone
    the one in `intents/` counts. The empty `cards/<card hash>-<key>` files only say whose an intent
    is, so that a read for one card opens no other's: an intent without one is opened instead.

    One rename publishes the directory, so it exists only complete. A v1 `cleanup.json` is migrated
    into it once under the ownership lock, then archived beside it and never read again.
    """

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        root = self.data_dir / "dispatcher"
        self.path = root / "cleanup"
        self.legacy = root / "cleanup.json"
        self.archive = root / "cleanup.v1-archive.json"
        self._settled = self.path / "settled"
        self._cards = self.path / "cards"
        self._staging = root / ".cleanup-migrating"
        self._targets: contextvars.ContextVar[set[str] | None] = contextvars.ContextVar(
            "cleanup_targets", default=None
        )
        # Completed replacements made through this instance, by file class, and the bytes they
        # wrote.
        self.writes: dict[str, int] = {"intent": 0, "meta": 0, "generated": 0, "bytes": 0}
        # What `due_keys` last read of each intent file, keyed by the file's stat identity, and how
        # many files its last scan found.
        self._due: dict[str, tuple[tuple[int, ...], dict[str, Any]]] = {}
        # What that scan found settled long enough to move aside, with the file identity it saw.
        self.aged: dict[str, tuple[int, ...]] = {}
        self.selection_size = 0

    # Layout

    def _intent_path(self, key: str, root: Path | None = None) -> Path:
        if len(key) != 64 or any(character not in _HEX for character in key):
            raise HostError("cleanup intent key is malformed")
        return (root or self.path) / "intents" / (key + ".json")

    def _generated_depth(self) -> int:
        depth = self._meta().get("generated_depth", 1)
        if isinstance(depth, bool) or not isinstance(depth, int) or not 1 <= depth <= _MAX_GENERATED_DEPTH:
            raise HostError("cleanup evidence has an unsupported shape: generated depth")
        return depth

    def _published(self) -> bool:
        if self.path.is_dir():
            return True
        if os.path.lexists(self.path):
            raise HostError("cleanup evidence unreadable: " + str(self.path) + " is not a journal directory")
        return False

    @staticmethod
    def _load(path: Path) -> Any:
        try:
            return json.loads(path.read_bytes())
        except (OSError, ValueError) as exc:
            raise HostError(f"cleanup evidence unreadable: {exc}") from exc

    def _read_legacy(self) -> dict[str, Any] | None:
        try:
            value = json.loads(self.legacy.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise HostError(f"cleanup evidence unreadable: {exc}") from exc
        if (
            not isinstance(value, dict)
            or value.get("version") != 1
            or not isinstance(value.get("intents"), dict)
            or not isinstance(value.get("generated"), dict)
        ):
            raise HostError("cleanup evidence has an unsupported shape")
        return value

    def _meta(self) -> dict[str, Any]:
        meta = self._load(self.path / "meta.json")
        if not isinstance(meta, dict) or meta.get("version") != _LAYOUT_VERSION:
            raise HostError("cleanup evidence has an unsupported shape")
        return meta

    # Reads

    def read(self) -> dict[str, Any]:
        """The whole journal as one value, for inventory, replay selection and whole-journal proofs."""
        if not self._published():
            legacy = self._read_legacy()
            if legacy is not None:
                return legacy
            # A concurrent migration may have archived the legacy file after publishing the layout.
            if not self._published():
                return {"version": _LAYOUT_VERSION, "intents": {}, "generated": {}, "replay_cursor": ""}
        meta = self._meta()
        return {
            "version": _LAYOUT_VERSION,
            "intents": self._stored_all(self._keys()),
            "generated": self.generated_digests(),
            "replay_cursor": str(meta.get("replay_cursor") or ""),
        }

    def _keys(self) -> set[str]:
        """The key of every published intent, moved aside or not."""
        # `settled/` is listed on both sides, so an intent moved either way meanwhile is in one listing.
        return {
            key
            for directory in (self._settled, self.path / "intents", self._settled)
            for key in _json_names(directory, "cleanup journal read")
        }

    def _stored(self, key: str) -> dict[str, Any] | None:
        """The published intent `key` names, moved aside or not; None when there is none."""
        name = key + ".json"
        # Looked for in `intents/` again last: it may be written back there between the first two reads.
        for directory in (self.path / "intents", self._settled, self.path / "intents"):
            try:
                intent = self._load(directory / name)
            except HostError as exc:
                if isinstance(exc.__cause__, FileNotFoundError):
                    continue
                raise
            if not _valid_intent(intent):
                raise HostError("cleanup evidence has an unsupported shape: " + name)
            return intent
        return None

    def _stored_all(self, keys: Iterable[str]) -> dict[str, dict[str, Any]]:
        intents = {}
        for key in sorted(keys):
            _check("cleanup journal read")
            intent = self._stored(key)
            if intent is not None:
                intents[key] = intent
        return intents

    def active_intents(self) -> dict[str, dict[str, Any]]:
        """Every intent but those moved aside, which are all settled."""
        if not self._published():
            return self.read()["intents"]
        self._meta()  # refuses a layout this release does not know
        return self._stored_all(_json_names(self.path / "intents", "cleanup journal read"))

    def card_intents(self, reference: str) -> dict[str, dict[str, Any]]:
        """Every intent of one card, or of one sprint's observers, opening no indexed file of another."""
        if self._published():
            self._meta()  # refuses a layout this release does not know
            # Read before the intents: one published meanwhile then counts as not indexed.
            index = self._index()
            card = _card_hash(reference)
            intents = self._stored_all(key for key in self._keys() if index.get(key, card) == card)
        else:
            intents = self.read()["intents"]
        return {key: intent for key, intent in intents.items() if intent["task"].get("ref") == reference}

    def _index(self) -> dict[str, str]:
        """The card hash each marked key belongs to."""
        index: dict[str, str] = {}
        try:
            scan = os.scandir(self._cards)
        except FileNotFoundError:
            return index
        with scan:
            for entry in scan:
                _check("cleanup journal read")
                card, _, key = entry.name.partition("-")
                index[key] = card
        return index

    def _mark(self, key: str, reference: str) -> None:
        """Name the card of `key`. A lost mark costs a read, so nothing waits for it to be durable."""
        with contextlib.suppress(OSError):
            self._cards.mkdir(exist_ok=True)
            (self._cards / f"{_card_hash(reference)}-{key}").touch()

    def load_intent(self, key: str) -> dict[str, Any] | None:
        """One intent, reading only its own file (or the unmigrated v1 document)."""
        if not self._published():
            legacy = self._read_legacy()
            if legacy is not None or not self._published():
                return copy.deepcopy((legacy or {"intents": {}})["intents"].get(key))
        self._intent_path(key)  # refuses a malformed key
        return self._stored(key)

    def intent(self, key: str) -> dict[str, Any]:
        intent = self.load_intent(key)
        if intent is None:
            raise KeyError(key)
        return intent

    def due_keys(self, now: float, cursor: str = "", read: list[str] | None = None) -> Iterator[str]:
        """Yield the keys `_attempt_due` admits at `now`, in rotation order from `cursor`.

        Every key read is appended to `read`, which is always a prefix of the rotation: the
        allowance is checked before each read, and the next replay continues after it, so slow reads
        never starve the attempts. An intent file is read again only when its stat identity changed.

        The scan also marks each intent it opens with its card, and notes what `move_settled` may move.
        """
        read = [] if read is None else read
        if not self._published():
            keys = sorted(key for key, intent in self.read()["intents"].items() if _attempt_due(intent, now))
            for key in [key for key in keys if key > cursor] + [key for key in keys if key <= cursor]:
                read.append(key)
                yield key
            return
        names = _json_names(self.path / "intents", "intent selection")
        self.selection_size = len(names)
        self.aged = {}
        index = self._index()
        for key in [key for key in names if key > cursor] + [key for key in names if key <= cursor]:
            try:
                _check("intent selection")
            except Deferred:
                return
            try:
                stat = (self.path / "intents" / (key + ".json")).stat()
            except FileNotFoundError:
                read.append(key)
                continue  # never published, or replaced by a rename while this scan read the directory
            state = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
            cached = self._due.get(key)
            if cached is None or cached[0] != state:
                intent = self._stored(key)
                if intent is None:
                    read.append(key)
                    continue
                if key not in index:
                    self._mark(key, str(intent["task"].get("ref") or ""))
                cached = (
                    state,
                    {
                        "status": intent["status"],
                        "retry": intent.get("retry"),
                        "reason": intent.get("reason"),
                        "progress": {"terminal": intent["progress"].get("terminal")},
                        "settled": _card_settled(intent) and not _attempt_open(intent),
                    },
                )
                self._due[key] = cached
            read.append(key)
            if cached[1]["settled"] and now - stat.st_mtime > SETTLED_AFTER:
                self.aged[key] = state
            if _attempt_due(cached[1], now):
                yield key

    def replay_cursor(self) -> str:
        if not self._published():
            return str((self._read_legacy() or {}).get("replay_cursor") or "")
        return str(self._meta().get("replay_cursor") or "")

    def intent_state(self, key: str) -> tuple[int, ...] | None:
        """The stored file's identity: any replacement by any producer changes it. No bytes are read."""
        try:
            stat = self._intent_path(key).stat()
        except FileNotFoundError:
            return None
        return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size

    def generated_digests(self) -> dict[str, str]:
        """The generated-file digests, without reading any intent file.

        An unlocked reader sees the depth the meta names and retries when a deepening is published
        meanwhile.
        """
        if not self._published():
            return self.read()["generated"]
        for _ in range(3):
            depth = self._generated_depth()
            generated: dict[str, str] = {}
            try:
                directory = _generated_directory(self.path, depth)
                for name in _json_names(directory, "generated digest read"):
                    _check("generated digest read")
                    file = directory / (name + ".json")
                    bucket = self._load(file)
                    if not isinstance(bucket, dict):
                        raise HostError("cleanup evidence has an unsupported shape: generated/" + file.name)
                    generated.update(bucket)
            except HostError:
                if self._generated_depth() == depth:
                    raise
                continue
            if self._generated_depth() == depth:
                return generated
        raise HostError("cleanup generated digests kept changing depth while being read")

    # Writes

    def _replace(self, path: Path, body: bytes) -> None:
        """The one publication seam of every journal file, migration staging included.

        The file bound is checked before the replace, and only a completed replace is counted.
        """
        if len(body) > INTENT_FILE_LIMIT:
            raise HostError(
                f"cleanup journal file {path.name} would be {len(body)} bytes, over the "
                f"{INTENT_FILE_LIMIT}-byte bound; nothing was published"
            )
        _replace_file(path, body)
        kind = (
            "intent" if path.parent.name == "intents" else "meta" if path.name == "meta.json" else "generated"
        )
        self.writes[kind] += 1
        self.writes["bytes"] += len(body)
        if kind == "intent":
            tick_count("cleanup_intent_writes")
        tick_count("cleanup_bytes_written", len(body))

    def _encode_intent(self, key: str, intent: dict[str, Any]) -> bytes:
        _compact_intent(intent)
        body = json.dumps(intent, sort_keys=True).encode()
        if len(body) > INTENT_FILE_LIMIT:
            # Shed the record fields no cleanup path reads; ownership evidence is never shed.
            intent["record"] = cleanup_record(intent["record"])
            body = json.dumps(intent, sort_keys=True).encode()
        if len(body) > INTENT_FILE_LIMIT:
            raise HostError(
                f"cleanup intent {key} needs {len(body)} bytes after compaction, over the "
                f"{INTENT_FILE_LIMIT}-byte bound; its stored obligation is unchanged"
            )
        return body

    def _write_intent(self, key: str, intent: dict[str, Any]) -> None:
        body = self._encode_intent(key, intent)
        path = self._intent_path(key)
        settled = self._settled / path.name
        for stored in (path, settled):
            try:
                if stored.read_bytes() == body:
                    return
                break
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise HostError(f"cleanup evidence unreadable: {exc}") from exc
        else:
            self._mark(key, str(intent["task"]["ref"]))
        self._replace(path, body)
        settled.unlink(missing_ok=True)

    @journal_mutation
    def move_settled(self) -> int:
        """Move aside what the last replay scan found settled for `SETTLED_AFTER`; the number moved.

        One changed since the scan stays, and is judged again by the next one. A journal too long for one
        scan spends the allowance on it every time, so this runs in the tail kept for publications.
        """
        moved = 0
        allowance = _allowance()
        try:
            for key, state in list(self.aged.items())[:SETTLED_BATCH]:
                if allowance is not None and allowance.remaining(publication=True) <= 0:
                    break
                if self.intent_state(key) != state:
                    continue
                self._settled.mkdir(exist_ok=True)
                os.rename(self._intent_path(key), self._settled / (key + ".json"))
                moved += 1
        finally:
            self.aged = {}
            if moved:
                _fsync_directory(self._settled)
                _fsync_directory(self.path / "intents")
        return moved

    def _write_meta(self, **changes: Any) -> None:
        meta = {**self._meta(), **changes}
        self._replace(self.path / "meta.json", json.dumps(meta, sort_keys=True).encode())

    def _ensure(self) -> None:
        """Publish the layout, migrating a v1 journal once. The caller holds the ownership lock."""
        if self._published():
            if os.path.lexists(self.legacy):
                # A crash after publication: the legacy file is already fully migrated.
                self._archive_legacy()
            return
        legacy = self._read_legacy()
        self._stage(legacy or {"version": 1, "intents": {}, "generated": {}})
        self._publish()
        if legacy is not None:
            self._archive_legacy()

    def _stage(self, value: dict[str, Any]) -> None:
        """Build the complete layout beside the journal, discarding an earlier unpublished copy.

        Until publication the v1 document stays the only evidence.
        """
        if os.path.lexists(self._staging):
            shutil.rmtree(self._staging)
        root = self._staging
        files: list[tuple[Path, bytes]] = []
        for key, intent in sorted(value["intents"].items()):
            if not _valid_intent(intent):
                raise HostError("cleanup evidence has an unsupported shape: intent " + str(key))
            migrated = {**intent, "record": cleanup_record(intent["record"])}
            files.append((self._intent_path(key, root), self._encode_intent(key, migrated)))
        depth, buckets = _generated_layout(value["generated"], 1)
        generated = _generated_directory(root, depth)
        files += [(generated / (prefix + ".json"), body) for prefix, body in sorted(buckets.items())]
        meta = {
            "version": _LAYOUT_VERSION,
            "replay_cursor": str(value.get("replay_cursor") or ""),
            "generated_depth": depth,
        }
        files.append((root / "meta.json", json.dumps(meta, sort_keys=True).encode()))
        (root / "intents").mkdir(parents=True)
        generated.mkdir()
        for path, body in files:
            self._replace(path, body)
        _fsync_directory(generated)
        _fsync_directory(root)

    def _publish(self) -> None:
        os.rename(self._staging, self.path)
        _fsync_directory(self.path.parent)

    def _archive_legacy(self) -> None:
        """Keep the v1 document under a name nothing reads; never delete it."""
        target, index = self.archive, 1
        while os.path.lexists(target):
            target = self.archive.with_name(f"cleanup.v1-archive.{index}.json")
            index += 1
        os.rename(self.legacy, target)
        _fsync_directory(self.legacy.parent)

    @serialized
    def migrate(self) -> bool:
        """Migrate a v1 journal if there is one; True when this call migrated it. Otherwise nothing
        is written.
        """
        if not os.path.lexists(self.legacy):
            return False
        allowance = _allowance()
        if allowance is not None:
            # A whole-document migration is not automatic replay's work: replay waits for an
            # ordinary writer.
            raise allowance.defer("v1 cleanup journal migration")
        pending = not self._published()
        self._ensure()
        return pending

    @contextlib.contextmanager
    def targeted(self, keys: set[str]) -> Iterator[None]:
        """Limit saves inside to these intents; every other stored value stays as it was read."""
        token = self._targets.set(set(keys))
        try:
            yield
        finally:
            self._targets.reset(token)

    @serialized
    def save(self, value: dict[str, Any], *, generated: bool = False) -> None:
        """Write each selected intent whose bytes differ, durable before the caller's effects.

        Only intents named by the value, or the current targets, are written.
        """
        self._ensure()
        targets = self._targets.get()
        selected = [
            key
            for key in (value["intents"] if targets is None else sorted(targets))
            if key in value["intents"]
        ]
        for key in selected:
            self._write_intent(key, value["intents"][key])
        if (
            targets is None
            and "replay_cursor" in value
            and str(value["replay_cursor"] or "") != str(self._meta().get("replay_cursor") or "")
        ):
            self._write_meta(replay_cursor=str(value["replay_cursor"] or ""))
        if generated:
            for name, digest in value["generated"].items():
                self._record_generated(name, digest)

    def _record_generated(self, name: str, digest: str) -> None:
        depth = self._generated_depth()
        directory = _generated_directory(self.path, depth)
        path = directory / (hashlib.sha256(name.encode()).hexdigest()[:depth] + ".json")
        bucket = self._load(path) if path.exists() else {}
        if not isinstance(bucket, dict):
            raise HostError("cleanup evidence has an unsupported shape: generated/" + path.name)
        if bucket.get(name) == digest:
            return
        bucket[name] = digest
        body = json.dumps(bucket, sort_keys=True).encode()
        if len(body) <= INTENT_FILE_LIMIT:
            self._replace(path, body)
            return
        self._deepen_generated(depth, {**self.generated_digests(), name: digest})

    def _deepen_generated(self, depth: int, generated: dict[str, str]) -> None:
        """Rebuild the whole map deeper, publish it by the meta switch, then drop the old depth.

        Until the switch the old depth stays authoritative and complete.
        """
        deeper, buckets = _generated_layout(generated, depth + 1)
        directory = _generated_directory(self.path, deeper)
        if os.path.lexists(directory):
            shutil.rmtree(directory)  # an interrupted deepening; never named by the meta
        directory.mkdir()
        for prefix, body in sorted(buckets.items()):
            self._replace(directory / (prefix + ".json"), body)
        _fsync_directory(directory)
        self._write_meta(generated_depth=deeper)
        for stale in self.path.glob("generated*"):
            if stale != directory and stale.is_dir():
                shutil.rmtree(stale)
        _fsync_directory(self.path)

    @journal_mutation
    def generated(self, path: Path, body: str | bytes) -> None:
        data = body if isinstance(body, bytes) else body.encode()
        self._record_generated(str(path.absolute()), hashlib.sha256(data).hexdigest())

    @journal_mutation
    def forget_generated(self) -> None:
        """Drop the digests of files in workspaces that are gone.

        A digest is recorded after its file is written, so a missing workspace leaves only stale ones.
        """
        roots = [root / "workspaces" for root in (self.data_dir.absolute(), self.data_dir.resolve())]
        gone: dict[Path, bool] = {}
        directory = _generated_directory(self.path, self._generated_depth())
        for name in _json_names(directory, "generated digest read"):
            _check("generated digest read")
            path = directory / (name + ".json")
            bucket = self._load(path)
            if not isinstance(bucket, dict):
                raise HostError("cleanup evidence has an unsupported shape: generated/" + path.name)
            kept = {}
            for file, digest in bucket.items():
                workspace = _workspace_of(Path(file), roots)
                if workspace not in gone:
                    gone[workspace] = _missing(workspace)
                if not gone[workspace]:
                    kept[file] = digest
            if len(kept) != len(bucket):
                self._replace(path, json.dumps(kept, sort_keys=True).encode())

    @journal_mutation
    def set_replay_cursor(self, cursor: str) -> None:
        if str(self._meta().get("replay_cursor") or "") != cursor:
            self._write_meta(replay_cursor=cursor)

    def _single(self, key: str) -> dict[str, Any]:
        """A journal value holding just this intent, as read under the caller's lock."""
        intent = self.load_intent(key)
        return {"intents": {} if intent is None else {key: intent}}

    @journal_mutation
    def remember(
        self,
        task: dict[str, Any],
        record: dict[str, Any],
        *,
        identity: dict[str, Any] | None = None,
        disposition: str = "owned",
    ) -> str:
        key = _intent_key(str(task["ref"]), str(record.get("attempt_id") or ""))
        value = self._single(key)
        key, changed = self.remember_into(value, task, record, identity=identity, disposition=disposition)
        if changed:
            self.save(value)
        return key

    @staticmethod
    def remember_into(
        value: dict[str, Any],
        task: dict[str, Any],
        record: dict[str, Any],
        *,
        identity: dict[str, Any] | None = None,
        disposition: str = "owned",
    ) -> tuple[str, bool]:
        """Stage the obligation in `value` only; the effect manifest plans against this same copy."""
        key = _intent_key(str(task["ref"]), str(record.get("attempt_id") or ""))
        # Only what cleanup reads is retained, so record telemetry never changes the obligation or
        # its file.
        record = cleanup_record(record)
        previous = value["intents"].get(key)
        if previous and previous.get("disposition") != "owned":
            run = record.get("head_run")
            if (
                task.get("kind") == "observer"
                and isinstance(run, dict)
                and run.get("run_id")
                and all(run["run_id"] != head.get("run_id") for head in previous["heads"])
            ):
                # An aborted bring-up keeps its launch count, so a new head can arrive under a
                # settled key.
                _merge_head(previous["heads"], run)
                previous.update(
                    record=copy.deepcopy(record),
                    identity=identity,
                    disposition=disposition,
                    status="pending",
                    reason="",
                    progress={},
                )
                previous.pop("retry", None)
                previous.pop("commit_proof", None)
                return key, True
            if not previous.get("identity") and identity and not previous["progress"].get("removal_started"):
                previous["identity"] = identity
                return key, True
            return key, False
        published = previous["record"].get("gate_published_ref") if previous else None
        if published and not record.get("gate_published_ref"):
            # A record rebuilt after state loss does not know what the attempt published.
            record["gate_published_ref"] = copy.deepcopy(published)
        # Each save fsyncs the file, so report a change only when the intent differs.
        before = copy.deepcopy(previous)
        intent = previous or {
            "task": copy.deepcopy(task),
            "record": copy.deepcopy(record),
            "identity": identity,
            "heads": [],
            "progress": {},
            "status": "owned",
            "reason": "",
            "disposition": "owned",
        }
        if identity is not None:
            old = intent.get("identity") or identity
            changed = [field for field in _OWNERSHIP_FIELDS if old.get(field) != identity.get(field)]
            if changed and disposition != "owned":
                raise HostError("cleanup ownership changed within the recorded attempt")
            if changed:
                # Another checkout stands at the recorded path. The first identity stays, so no replay
                # removes this one; the live attempt still journals its record and heads.
                intent["identity_conflict"] = {"changed": changed, "identity": identity}
            else:
                intent.pop("identity_conflict", None)
                intent["identity"] = identity
        intent["record"] = record
        launch = record.get("launch_intent") or {}
        for head in (
            *(record.get(field) for field in ("worker_head_run", "review_head_run", "head_run")),
            launch.get("head_run"),
        ):
            if isinstance(head, dict) and head.get("run_id"):
                # Includes heads replaced during this attempt.
                _merge_head(intent["heads"], head)
        intent["disposition"] = disposition
        if disposition != "owned":
            intent["status"] = "pending"
        value["intents"][key] = intent
        return key, intent != before

    @journal_mutation
    def commit_intent(self, key: str, intent: dict[str, Any]) -> None:
        """Commit one replay result into the latest journal, keeping heads other producers added.

        Refused when identity, record or disposition changed meanwhile: a replay planned on older
        evidence must not overwrite it or publish a stale settlement.
        """
        value = self._single(key)
        previous = value["intents"].get(key)
        # A direct exact-run stop may checkpoint a receipt with no stored obligation, but a missing
        # admitted obligation is never resurrected.
        if (previous is None and "disposition" in intent) or (
            previous is not None
            and any(
                previous.get(field) != intent.get(field) for field in ("identity", "record", "disposition")
            )
        ):
            raise HostError("cleanup intent ownership changed while work was unlocked")
        merged = copy.deepcopy(intent)
        for head in (previous or {}).get("heads", []):
            _merge_head(merged["heads"], head)
        value["intents"][key] = merged
        with self.targeted({key}):
            self.save(value)

    @journal_mutation
    def adopt_tip(self, key: str, intent: dict[str, Any], tip: str) -> None:
        """Record a new tip in the identity of an obligation that is otherwise still the caller's.

        `commit_intent` refuses any identity change, so this is the one way a requested obligation's
        recorded tip moves.
        """
        value = self._single(key)
        stored = value["intents"].get(key)
        if stored is None or any(
            stored.get(field) != intent.get(field) for field in ("identity", "record", "disposition")
        ):
            raise HostError("cleanup intent ownership changed while work was unlocked")
        move_tip(stored, tip)
        with self.targeted({key}):
            self.save(value)

    @journal_mutation
    def defer_intent(self, key: str, attempted: dict[str, Any], reason: str) -> dict[str, Any]:
        """Keep a failed replay pending with its reason, without reverting a concurrent owner's
        update.
        """
        value = self._single(key)
        current = value["intents"].get(key)
        if current is None:
            raise HostError("cleanup intent disappeared while recording replay refusal")
        if all(current.get(field) == attempted.get(field) for field in ("identity", "record", "disposition")):
            pending = copy.deepcopy(attempted)
            for head in current["heads"]:
                _merge_head(pending["heads"], head)
        else:
            pending = copy.deepcopy(current)
            # An exact stop receipt stays true under a changed owner; destructive progress never
            # carries over.
            for head in attempted["heads"]:
                if head.get("lifecycle") == "exited" and any(
                    all(
                        head.get(field) == old.get(field)
                        for field in ("run_id", "scope_generation", "spec", "workspace", "task_ref", "role")
                    )
                    for old in pending["heads"]
                ):
                    _merge_head(pending["heads"], head)
        pending["status"] = "pending"
        pending["reason"] = reason[:1000]
        value["intents"][key] = pending
        with self.targeted({key}):
            self.save(value)
        return pending

    @journal_mutation
    def reserve_attempt(self, key: str, now: float, *, force: bool = False) -> dict[str, Any] | None:
        """Reserve this intent's next attempt, or return None, writing nothing, when it is not due.

        The ownership lock lets only one concurrent owner reserve. The due time is durable before
        any effect, so a crash waits out the cooldown like a refusal. `force` admits an open
        obligation early and leaves its due time unchanged.
        """
        intent = self.load_intent(key)
        if intent is None:
            return None
        due = _attempt_due(intent, now)
        if not due and not (force and _attempt_open(intent)):
            return None
        # A spent allowance raises `Deferred` before anything is reserved, so the due time stays.
        _check("attempt reservation")
        intent["retry"] = {
            "last_attempt_at": now,
            "next_attempt_at": now + RETRY_COOLDOWN if due else _next_attempt(intent),
        }
        _begin_attempt(intent)
        self._write_intent(key, intent)
        return intent

    @journal_mutation
    def request(self, task: dict[str, Any], disposition: str, record: dict[str, Any] | None = None) -> str:
        if record is None:
            state = self.data_dir / "dispatcher" / "production-state.json"
            try:
                payload = json.loads(state.read_text())
                records = payload.get("records", {})
                if not isinstance(records, dict):
                    raise TypeError("invalid records")
                record = records.get(task["ref"], {})
            except FileNotFoundError:
                record = {}
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                raise HostError("cleanup cannot read dispatcher ownership") from exc
        if not record:
            # A completed or preserved intent keeps its settlement; only a live owned one is
            # requested.
            value = {"intents": self.card_intents(task["ref"])}
            matches = [
                key
                for key, intent in value["intents"].items()
                if intent["task"]["id"] == task["id"] and intent["task"].get("kind") != "observer"
            ]
            owned = [key for key in matches if value["intents"][key]["disposition"] == "owned"]
            for key in owned:
                value["intents"][key]["disposition"] = disposition
                value["intents"][key]["status"] = "pending"
            if owned:
                self.save({"intents": {key: value["intents"][key] for key in owned}})
            if matches:
                return (owned or matches)[-1]
        return self.remember(task, record or {}, disposition=disposition)

    @journal_mutation
    def observer_handoff(self, sprint: dict[str, Any]) -> str | None:
        """Stage the external observer obligation in the existing close transaction."""
        try:
            payload = json.loads((self.data_dir / "dispatcher" / "production-state.json").read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise HostError("observer close handoff cannot read current ownership") from exc
        observers = payload.get("observers", {})
        if not isinstance(observers, dict):
            raise HostError("observer close handoff has unreadable ownership")
        record = observers.get(sprint["ref"])
        if not record:
            return None
        raw = copy.deepcopy(record)
        raw.update(
            attempt_id=str(record.get("generation", "")) + ":" + str(record.get("launches", 0)),
            worker=record.get("generation", ""),
        )
        task = {
            "id": sprint["id"],
            "ref": sprint["ref"],
            "sprint": sprint["ref"],
            "project": "observers",
            "kind": "observer",
            "claim": {},
        }
        return self.remember(task, raw, disposition="observer-close")

    @journal_mutation
    def release_handoff(self, key: str) -> None:
        """Turn a close handoff into a plain stop that no longer waits for the close that staged it.

        The dispatcher calls this when it stops the launch while the sprint is open; a rolled back
        close leaves its handoff here, outside its transaction.
        """
        intent = self.intent(key)
        if intent["disposition"] == "observer-close" and intent["status"] in {"pending", "preserved"}:
            intent["disposition"] = "observer-stop"
            self._write_intent(key, intent)

    def summary(self, *, sprint: str = "", project: str = "") -> list[dict[str, Any]]:
        return [
            _summary_row(key, intent)
            for key, intent in sorted(self.read()["intents"].items())
            if (not sprint or intent["task"].get("sprint") == sprint)
            and (not project or _project_intent(intent, project))
        ]

    def admission_refusal(self, reference: str) -> str:
        """Why no head may start for `reference`: an open obligation whose heads may still be alive."""
        for intent in self.card_intents(reference).values():
            if (
                intent["status"] in {"pending", "preserved"}
                and not intent["progress"].get("heads_stopped")
                and not _never_launched(intent)
            ):
                return "previous cleanup has not verified head settlement for " + reference
        return ""


def _intent_key(ref: str, attempt: str) -> str:
    return hashlib.sha256((ref + ":" + attempt).encode()).hexdigest()


def _card_hash(reference: str) -> str:
    return hashlib.sha256(reference.encode()).hexdigest()[:16]


def _missing(path: Path) -> bool:
    """Whether nothing is there; a path that cannot be looked at is not missing."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _workspace_of(file: Path, roots: list[Path]) -> Path:
    """The card workspace (`<root>/<project>/<worker>`) of a generated file; elsewhere, its directory."""
    for root in roots:
        if file.is_relative_to(root) and len(parts := file.relative_to(root).parts) > 2:
            return root / parts[0] / parts[1]
    return file.parent


def _summary_row(key: str, intent: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": key,
        "ref": intent["task"]["ref"],
        "status": intent["status"],
        "disposition": intent["disposition"],
        "reason": intent["reason"],
        "identity": intent.get("identity"),
        "commit_proof": intent.get("commit_proof"),
        "progress": intent["progress"],
        # Names retained residue that no replay will act on.
        "terminal": (_terminal(intent) or {}).get("kind", ""),
        "next_attempt_at": _next_attempt(intent) if _attempt_open(intent) else None,
    }


def _project_intent(intent: dict[str, Any], project: str) -> bool:
    return intent["task"].get("project") == project and intent["task"].get("kind") != "observer"
