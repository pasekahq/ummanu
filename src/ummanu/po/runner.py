"""Run PO turns as scoped local-PTY children of the installation PO service.

Raw output stays outside the writable workspace; only owner input and final answers are published.
Claude resumes its session UUID, Codex its stored native thread id. Resolved models come from Claude's
modelUsage or the Codex rollout's turn_context. See docs/operations/po-head.md.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ummanu._fsutil import fsync_directory
from ummanu.head_health import HeadHealth, HeadReadiness, failure_status, failure_until, until_text
from ummanu.head_registry import HeadRegistryConfigError, installed_pair
from ummanu.po import PO_REQUEST_ENV, PO_SESSION_ENV
from ummanu.po.context_budget import byte_excerpt
from ummanu.po.models import DEFAULT_EFFORTS, EffortRefused, require_explicit_effort
from ummanu.po.recovery_admission import PoRecoveryAdmission
from ummanu.po.restore_context import UNCERTAIN, RestoredContexts
from ummanu.po.store import (
    CLIS,
    COMPLETED,
    DEFAULT_EFFORT,
    FAILED,
    INTERRUPTED,
    OWNER,
    RUNNING,
    SESSION_CREATE,
    FeedEntry,
    PoStore,
    PoStoreError,
    Session,
    Turn,
)
from ummanu.po.workspace import workspace_dir
from ummanu.runtime.codex_preflight import CodexHomeLoginMissing, resolve_codex_home
from ummanu.runtime.head.local_pty import protocol
from ummanu.runtime.head.local_pty.client import HeadHandle, spawn_head
from ummanu.runtime.head.local_pty.journal import RUN_EXITED, RUN_STARTED, RUN_STOPPING, read_events
from ummanu.runtime.head.local_pty.scoped_lifecycle import ScopedHeadLifecycle
from ummanu.runtime.head.memory import MemoryScopeError
from ummanu.runtime.head.spec import HeadSpec, load_head_specs
from ummanu.runtime.heads import HeadRegistryError, Registry, load_registry
from ummanu.runtime.procfs import STARTTIME, proc_stat_fields
from ummanu.runtime.provider_errors import (
    CODEX_QUOTA_ERROR_INFOS,
    KIND_AUTH,
    KIND_PLAN,
    KIND_QUOTA,
    ProviderError,
    classify_provider_error,
    reset_time,
    summarize_provider_error,
)
from ummanu.runtime.provider_models import codex_rollout_path, codex_session_models

if TYPE_CHECKING:
    from ummanu.board.po_restore import PoRestorePlan

RUNS_DIR_NAME = "po-runs"
STOPPED_REASON = "stopped by the owner"
RECOVERED_REASON = "the PO service restarted while this turn was running"
# Recorded on a running turn the PO service re-runs at start (`PoStore.mark_rerun`).
RERUN_REASON = "re-run: the PO service restarted while this turn was running"
# The settled reason of a re-run that was itself interrupted; it is not re-run a second time.
RERUN_INTERRUPTED_REASON = (
    "the PO service restarted again during this turn's re-run; not re-run a second time"
)
# How much of stderr a failed turn quotes in its reason.
STDERR_TAIL_BYTES = 2000
STOP_JOIN_SECONDS = 10.0
# Claude Code's refusal of `--session-id` for a conversation that already exists (checked on 2.1.270).
CLAUDE_SESSION_IN_USE = "is already in use"
# Its refusal of `--resume` for a conversation it does not have, with exit status 1 (checked on 2.1.339).
CLAUDE_CONVERSATION_MISSING = "No conversation found with session ID"
# The resource each PO CLI draws on when the head registry names none for it.
DEFAULT_CLI_RESOURCES = {"claude": "claude-sub", "codex": "openai-sub"}
# Refusals of the account itself: only the owner can renew its login, plan or quota.
ACCOUNT_FAILURE_KINDS = frozenset({KIND_AUTH, KIND_PLAN, KIND_QUOTA})
# How much of a session's feed a turn moved to another account is given as its context.
FALLBACK_CONTEXT_ENTRIES = 24
FALLBACK_CONTEXT_BYTES = 24_000


class RunnerError(RuntimeError):
    """A PO turn could not be started or addressed."""


def _fallback_history(feed: list[FeedEntry]) -> str:
    if not feed:
        return "(no earlier messages)"
    lines = [
        f"[{entry.role} {entry.turn_seq}] {entry.text.strip()}" for entry in feed[-FALLBACK_CONTEXT_ENTRIES:]
    ]
    separator = "\n\n"
    available = FALLBACK_CONTEXT_BYTES - len(separator) * (len(lines) - 1)
    sizes = [len(line.encode("utf-8")) for line in lines]
    excess = sum(sizes) - available
    # Shorten older messages first, reserving each message an equal share before giving newer ones the rest.
    share = available // len(lines)
    for index, size in enumerate(sizes):
        if excess <= 0:
            break
        if size > share:
            limit = max(share, size - excess)
            lines[index] = byte_excerpt(lines[index], limit, marker="\n[message truncated]")
            excess -= size - len(lines[index].encode("utf-8"))
    return separator.join(lines)


def _history_section(feed: list[FeedEntry]) -> str:
    """The recent feed as a new conversation's prompt carries it, before the turn's own input."""
    return (
        "The session's recent messages, oldest first, are below; answer the last input as the same PO "
        f"would.\n\n--- session history ---\n{_fallback_history(feed)}\n--- end of history ---\n\n"
    )


def runs_dir(data_dir: Path | str) -> Path:
    return Path(data_dir) / RUNS_DIR_NAME


def process_identity(pid: int) -> str | None:
    """Live boot id and start time, or None if unreadable.

    Recovery binds a PID to it so that it never kills a process that reused the number.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    # Field 2 (comm) may contain spaces and parentheses; the rest starts after the last ')'.
    fields = proc_stat_fields(stat)
    if len(fields) <= STARTTIME:
        return None
    return f"{boot_id}:{fields[STARTTIME]}"


def still_running(pid: int | None, identity: str | None) -> bool:
    """Whether the process recorded as (`pid`, `identity`) still runs.

    A killed process its parent has not reaped keeps its identity but does not count.
    """
    if not pid or not identity or process_identity(pid) != identity:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return proc_stat_fields(stat)[:1] not in (["Z"], ["X"])


def turn_environment(
    environ: Mapping[str, str] | None = None, *, interpreter: str | None = None
) -> dict[str, str]:
    """The service environment with its interpreter first on PATH and its source first on PYTHONPATH.

    Product commands then resolve with their dependencies. BOARD_ACTOR defaults to `po`.
    """
    env = dict(os.environ if environ is None else environ)
    env["BOARD_ACTOR"] = str(env.get("BOARD_ACTOR") or "").strip() or "po"
    bin_dir = str(Path(interpreter or sys.executable).parent)
    path = [entry for entry in env.get("PATH", "").split(os.pathsep) if entry and entry != bin_dir]
    env["PATH"] = os.pathsep.join([bin_dir, *path])
    source = str(Path(__file__).resolve().parents[2])
    pythonpath = [entry for entry in env.get("PYTHONPATH", "").split(os.pathsep) if entry and entry != source]
    env["PYTHONPATH"] = os.pathsep.join([source, *pythonpath])
    return env


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def claude_final_answer(stdout: str) -> tuple[str | None, str | None]:
    """The final answer from ``--output-format json``, or ``None`` and why there is none."""
    for document in _json_documents(stdout):
        if not isinstance(document, dict) or document.get("type", "result") != "result":
            continue
        result = document.get("result")
        if document.get("is_error"):
            return None, f"claude reported an error: {result or document.get('subtype') or 'no detail'}"
        if isinstance(result, str) and result.strip():
            return result.strip(), None
        return None, "claude's result object carries no final answer"
    return None, "claude printed no result object"


def claude_resolved_model(stdout: str) -> str | None:
    """The first modelUsage key: the session's own model id precedes subagent models."""
    for document in _json_documents(stdout):
        if not isinstance(document, dict) or document.get("type", "result") != "result":
            continue
        usage = document.get("modelUsage")
        if isinstance(usage, dict):
            return next((key for key in usage if isinstance(key, str) and key.strip()), None)
        return None
    return None


def codex_resolved_model(codex_home: Path | str, thread_id: str | None) -> str | None:
    """The model the last turn of a Codex thread ran, from its rollout's ``turn_context``."""
    path = codex_rollout_path(codex_home, thread_id or "")
    if path is None:
        return None
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None
    return codex_session_models(_json_documents(text, whole=False)).model or None


def _json_documents(text: str, *, whole: bool = True) -> list[Any]:
    """The JSON value `text` is, else every line that parses: last line first, or in order without `whole`.

    Last first, because a turn relaunched with `--resume` appends a second result object that counts.
    """
    text = text.strip()
    if whole:
        try:
            return [json.loads(text)]
        except ValueError:
            pass
    found: list[Any] = []
    for line in text.splitlines():
        try:
            found.append(json.loads(line))
        except ValueError:
            continue
    return list(reversed(found)) if whole else found


def codex_thread_id(stdout: str) -> str | None:
    """The first ``thread_id`` named by Codex's ``--json`` event stream."""

    def find(value: Any) -> str | None:
        if isinstance(value, dict):
            found = value.get("thread_id")
            if isinstance(found, str) and found:
                return found
            for item in value.values():
                found = find(item)
                if found:
                    return found
        elif isinstance(value, list):
            for item in value:
                found = find(item)
                if found:
                    return found
        return None

    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        found = find(event)
        if found:
            return found
    return None


@dataclass(frozen=True)
class TurnFiles:
    directory: Path
    prompt: Path
    stdout: Path
    stderr: Path
    last_message: Path


@dataclass(frozen=True)
class OutputStart:
    """Where the current process's output begins in a turn's files, to which every process of it appends."""

    stdout: int = 0
    stderr: int = 0

    @classmethod
    def now(cls, files: TurnFiles) -> OutputStart:
        def size(path: Path) -> int:
            try:
                return path.stat().st_size
            except OSError:
                return 0

        return cls(size(files.stdout), size(files.stderr))


@dataclass(frozen=True)
class PoAccount:
    """One login a PO CLI runs a turn on: the registry resource held red for it and, for claude, the
    settings file that selects it (None: the runtime user's own login)."""

    resource: str
    claude_settings: str | None = None


@dataclass(frozen=True)
class TurnMove:
    """A PO turn moved from account `left` to `joined`, of the same CLI or of the other one.

    `failure` is the provider's refusal, or None when `left` was held red before the launch; `until` is
    when `left` comes back (0.0: unknown). `fresh`: the turn starts a new conversation.
    """

    picked: Session
    running: Session
    seq: int
    left: str
    joined: str
    why: str
    failure: ProviderError | None
    until: float
    fresh: bool


@dataclass(frozen=True)
class _Prepared:
    session: Session
    account: PoAccount
    argv: list[str]
    files: TurnFiles
    # The CLI's first account's red verdict when this turn passes that account over.
    passed: HeadReadiness | None = None


@dataclass
class _Live:
    process: Any
    thread: threading.Thread


class ScopedPoProcess:
    """The PO service's waitable view of a head owned by the scoped supervisor."""

    def __init__(self, handle: HeadHandle) -> None:
        self.handle = handle
        self.pid = handle.head_pid
        self._supervisor_identity = process_identity(handle.supervisor_pid)
        self.head_loss_reason: str | None = None
        # The supervisor was told to stop this head, as systemd does when the service or the host goes down.
        self.stopped = False

    def wait(self, timeout: float | None = None) -> int:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            reading = read_events(self.handle.journal_path)
            if reading.malformed or not reading.ordered:
                raise RunnerError("PO head journal is damaged; exit outcome is unavailable")
            if not reading.truncated_tail:
                starts = reading.of_kind(RUN_STARTED)
                if self.handle.journal_started_seq and (
                    not starts or starts[-1]["seq"] != self.handle.journal_started_seq
                ):
                    raise RunnerError("PO head journal incarnation changed; exit outcome is unavailable")
                for event in reversed(reading.events):
                    if event.get("kind") == RUN_STARTED:
                        break  # No exit from a previous incarnation answers for this handle.
                    if event.get("kind") == RUN_EXITED and event.get("run_id") == self.handle.run_id:
                        if event.get("head_pid") != self.handle.head_pid:
                            break
                        self.head_loss_reason = event.get("head_loss_reason")
                        started = max((start["seq"] for start in starts), default=0)
                        self.stopped = any(stop["seq"] > started for stop in reading.of_kind(RUN_STOPPING))
                        code = event.get("exit_code")
                        number = event.get("signal")
                        return int(code) if code is not None else -int(number or 0)
            # An append in progress is pending while the supervisor runs. No older complete exit may
            # answer through that torn record.
            if not still_running(self.handle.supervisor_pid, self._supervisor_identity):
                raise RunnerError(
                    f"PO head supervisor {self.handle.supervisor_pid} exited without a run.exited record"
                )
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                raise subprocess.TimeoutExpired("PO head", timeout)
            time.sleep(0.05 if left is None else min(0.05, left))


class PoRunner:
    """Sessions of the PO head, each turn one process; sessions run their turns in parallel."""

    def __init__(
        self,
        store: PoStore,
        data_dir: Path | str,
        *,
        executables: Mapping[str, str] | None = None,
        env: Mapping[str, str] | None = None,
        on_settled: Callable[[str, int], None] | None = None,
        efforts: Mapping[str, tuple[str, ...]] | None = None,
        head_specs: Mapping[str, HeadSpec] | None = None,
        turn_launcher: Callable[..., Any] | None = None,
        scope_owner_unit: str = "ummanu-po.service",
        fallback_choice: Callable[[Session], tuple[str, str, str] | None] | None = None,
        on_move: Callable[[TurnMove], None] | None = None,
        on_no_account: Callable[[Session, int, dict[str, HeadReadiness]], None] | None = None,
    ) -> None:
        self.store = store
        # The CLI, model and effort a session falls over to when no other account of its own CLI is
        # ready; None keeps a refused turn where it is.
        self.fallback_choice = fallback_choice
        self.on_move = on_move
        # Told (session, seq, each usable account resource with its red verdict) when a refused turn
        # fails because none of them is ready.
        self.on_no_account = on_no_account
        # What a new session's effort is checked against unless its create passes its own list.
        self.efforts: Mapping[str, tuple[str, ...]] = (
            dict(efforts) if efforts is not None else DEFAULT_EFFORTS
        )
        # Told (session id, seq) after a waiter settled a turn: the PO service starts the next input.
        self.on_settled = on_settled
        self.data_dir = Path(data_dir)
        self.admission = PoRecoveryAdmission(self.data_dir, store)
        self.restored_contexts = RestoredContexts(self.data_dir, store)
        self.workspace = workspace_dir(self.data_dir)
        self.runs = runs_dir(self.data_dir)
        self.executables = {"claude": "claude", "codex": "codex", **dict(executables or {})}
        self.head_specs = dict(head_specs) if head_specs is not None else load_head_specs()
        self._turn_launcher = turn_launcher or self._scoped_launch
        self.scope_owner_unit = scope_owner_unit
        # A turn gets `turn_environment()` unless the caller passes its own.
        self.env = dict(env) if env is not None else turn_environment()
        # Held only while a turn is started, stopped or recovered, never while one runs.
        self._lock = threading.RLock()
        self._live: dict[tuple[str, int], _Live] = {}
        # Why a re-run failed to launch after its allowance was spent: the next recovery pass settles
        # the row `failed` with this reason if `_abandon` could not.
        self._rerun_failures: dict[tuple[str, int], str] = {}

    @classmethod
    def for_instance(cls, instance_dir: Path | str, data_dir: Path | str, **kwargs: Any) -> PoRunner:
        try:
            registry_path = installed_pair(Path(instance_dir)).snapshot
        except HeadRegistryConfigError as exc:
            raise HeadRegistryError(str(exc)) from None
        registry: Registry = load_registry(registry_path)
        kwargs.setdefault("head_specs", load_head_specs(registry))
        return cls(PoStore.for_instance(instance_dir), data_dir, **kwargs)

    def _head_spec(self, session: Session) -> HeadSpec:
        for spec in self.head_specs.values():
            if (spec.adapter, spec.model, spec.effort) == (session.cli, session.model, session.effort):
                return spec
        return HeadSpec.from_profile(
            f"po-{session.cli}-{session.model}-{session.effort}",
            {"adapter": session.cli, "model": session.model, "effort": session.effort},
        )

    def _scoped_launch(
        self,
        session: Session,
        seq: int,
        argv: list[str],
        files: TurnFiles,
        environment: Mapping[str, str],
        spec: HeadSpec,
    ) -> ScopedPoProcess:
        # The shell exec keeps the heartbeat PID equal to the CLI PID; redirection keeps the PO feed's
        # structured stdout apart from the PTY.
        command = (
            f"{shlex.join(argv)} < {shlex.quote(str(files.prompt))} "
            f">> {shlex.quote(str(files.stdout))} 2>> {shlex.quote(str(files.stderr))}"
        )
        scope_dir = self._scope_dir(session.session_id, seq)
        scope_dir.parent.mkdir(parents=True, exist_ok=True)
        previous = ScopedHeadLifecycle.from_run_dir(scope_dir)
        with previous.ownership() if previous is not None else nullcontext(None) as record:
            if previous is not None:
                if self._owner_outcome(record) is not None:
                    raise RunnerError("the turn's retained terminal intent must settle before any relaunch")
                previous.stop_owned(record)
            lifecycle = ScopedHeadLifecycle(
                uuid.uuid4().hex[:24], spec.memory_limit_mib, self.scope_owner_unit
            )
            # Ownership of the previous scope is held through the pointer replacement, so concurrent
            # callers holding that owner keep its resolved directory.
            run_dir = protocol.run_dir_for(self.data_dir / "po-heads", lifecycle.run_id)
            run_dir.mkdir(parents=True, exist_ok=True)
            if scope_dir.is_symlink():
                scope_dir.unlink()
            scope_dir.symlink_to(run_dir, target_is_directory=True)
            fsync_directory(scope_dir.parent)
            handle = spawn_head(
                root=self.data_dir / "po-heads",
                run_id=lifecycle.run_id,
                role="po",
                task=f"po:{spec.profile_id}:{session.session_id}:{seq}",
                command=command,
                cwd=session.cwd,
                env=environment,
                memory_limit_mib=spec.memory_limit_mib,
                owner_unit=self.scope_owner_unit,
            )
            return ScopedPoProcess(handle)

    def _cleanup_turn_scope(self, session_id: str, seq: int) -> bool:
        """Stop the persisted scope, which owns every descendant of the turn; False when there is none."""
        lifecycle = ScopedHeadLifecycle.from_run_dir(self._scope_dir(session_id, seq))
        if lifecycle is None:
            return False
        lifecycle.stop_and_prove_empty()
        return True

    def _scope_dir(self, session_id: str, seq: int) -> Path:
        return self.files(session_id, seq).directory / f"turn-{seq:04d}.scope"

    def _pending_outcome(self, session_id: str, seq: int) -> dict[str, Any] | None:
        owner = ScopedHeadLifecycle.from_run_dir(self._scope_dir(session_id, seq))
        if owner is None:
            return None
        assert owner.directory is not None
        with owner.ownership() as record:
            return self._owner_outcome(record)

    def _remember_outcome(self, session_id: str, seq: int, outcome: dict[str, Any]) -> None:
        """Save a turn's outcome with its scope owner, without asking the store.

        A turn without a scope has nowhere to keep one.
        """
        self._terminal(session_id, seq, outcome, settle=False)

    @staticmethod
    def _owner_outcome(record: dict[str, Any]) -> dict[str, Any] | None:
        outcome = record.get("outcome")
        if outcome is None:
            return None
        if not isinstance(outcome, dict) or outcome.get("state") not in (COMPLETED, FAILED, INTERRUPTED):
            raise MemoryScopeError("scope owner has invalid terminal intent")
        field = "answer" if outcome["state"] == COMPLETED else "reason"
        if not isinstance(outcome.get(field), str):
            raise MemoryScopeError("scope owner has incomplete terminal intent")
        return dict(outcome)

    def _terminal(
        self,
        session_id: str,
        seq: int,
        proposed: dict[str, Any] | None,
        *,
        settle: bool = True,
    ) -> bool:
        """Select the outcome, prove the scope empty and commit, all under the owner lock.

        A recorded outcome wins over a later proposal unless that is an interruption. With `settle` off the
        proposal is only recorded, and the store is not asked. The runner lock serializes turns that have no
        scope.
        """
        with self.admission.locked(), self._lock:
            owner = ScopedHeadLifecycle.from_run_dir(self._scope_dir(session_id, seq))
            if owner is None:
                if not settle or proposed is None:
                    return False
                return self._commit_outcome(session_id, seq, proposed)
            with owner.ownership() as record:
                if settle and self.store.turn(session_id, seq).state != RUNNING:
                    return False
                selected = self._owner_outcome(record)
                if proposed is not None and (selected is None or proposed["state"] == INTERRUPTED):
                    record["outcome"] = proposed
                    selected = self._owner_outcome(record)
                    owner.update_owner(owner.directory, record)
                if not settle:
                    return False
                if selected is None:
                    raise MemoryScopeError("scope owner has no terminal intent")
                owner.stop_owned(record)
                if not record["cleanup_complete"]:
                    raise MemoryScopeError("scope owner has no durable empty proof")
                return self._commit_outcome(session_id, seq, selected)

    def _commit_outcome(self, session_id: str, seq: int, outcome: dict[str, Any]) -> bool:
        """Commit for `_terminal` only, whose locks must cover the store commit."""
        state = outcome["state"]
        resolved = outcome.get("resolved_model")
        if state == COMPLETED:
            changed = self.store.complete_turn(session_id, seq, outcome["answer"], resolved_model=resolved)
        else:
            extra = {"resolved_model": resolved} if resolved is not None else {}
            changed = self.store.finish_turn(session_id, seq, state, outcome["reason"], **extra)
        if changed:
            self.restored_contexts.settled(session_id, seq, outcome)
        return changed

    # --- sessions ---------------------------------------------------------------------------

    def prepare_restored_context(
        self,
        records: dict[str, list[dict[str, Any]]],
        plan: PoRestorePlan,
    ) -> None:
        """Prepare imported sessions against their persisted frozen plan; never imports or launches."""
        with self.admission.locked(), self._lock:
            self.restored_contexts.prepare(records, plan)

    def create_session(
        self, cli: str, model: str, effort: str, *, efforts: Mapping[str, tuple[str, ...]] | None = None
    ) -> Session:
        """A new session at an explicit effort offered for `cli` (`require_explicit_effort`).

        `efforts` is the offered list, this runner's own when not given; `default` is never accepted.
        """
        return self._create(cli, model, effort, None, efforts=efforts)[0]

    def create_session_request(
        self,
        cli: str,
        model: str,
        request_id: str,
        effort: str,
        *,
        efforts: Mapping[str, tuple[str, ...]] | None = None,
        operation: str = SESSION_CREATE,
        fingerprint: str | None = None,
        title: str | None = None,
    ) -> tuple[Session, bool]:
        """Claim a session under the form request id and report whether it was created.

        `operation` and `fingerprint` bind the id to one session-opening operation and its input.
        """
        return self._create(
            cli,
            model,
            effort,
            request_id,
            efforts=efforts,
            operation=operation,
            fingerprint=fingerprint,
            title=title,
        )

    def _create(
        self,
        cli: str,
        model: str,
        effort: str,
        request_id: str | None,
        *,
        efforts: Mapping[str, tuple[str, ...]] | None = None,
        operation: str = SESSION_CREATE,
        fingerprint: str | None = None,
        title: str | None = None,
    ) -> tuple[Session, bool]:
        with self.admission.mutation():
            if cli not in CLIS:
                raise RunnerError(f"a PO session runs {' or '.join(CLIS)}, not {cli!r}")
            if not model.strip():
                raise RunnerError("a PO session needs a model")
            try:
                effort = require_explicit_effort(cli, effort, self.efforts if efforts is None else efforts)
            except EffortRefused as exc:
                raise RunnerError(str(exc)) from None
            if cli == "codex":
                try:
                    self.codex_home()
                except CodexHomeLoginMissing as exc:
                    raise RunnerError(f"a codex PO session cannot start: {exc}") from None
            return self.store.claim_session(
                session_id=str(uuid.uuid4()),
                cli=cli,
                model=model.strip(),
                cwd=str(self.workspace),
                cli_session_id=str(uuid.uuid4()) if cli == "claude" else None,
                request_id=request_id,
                effort=effort,
                operation=operation,
                fingerprint=fingerprint,
                title=title,
            )

    def files(self, session_id: str, seq: int) -> TurnFiles:
        directory = self.runs / session_id
        stem = f"turn-{seq:04d}"
        return TurnFiles(
            directory=directory,
            prompt=directory / f"{stem}.prompt",
            stdout=directory / f"{stem}.stdout",
            stderr=directory / f"{stem}.stderr",
            last_message=directory / f"{stem}.last-message",
        )

    def argv(
        self, session: Session, files: TurnFiles, account: PoAccount, *, established: bool = False
    ) -> list[str]:
        """One turn's command on `account`. `established`: a Claude conversation is known to exist under its id."""
        executable = self.executables[session.cli]
        if session.cli == "claude":
            assert session.cli_session_id is not None
            argv = [
                executable,
                "-p",
                "--output-format",
                "json",
                *(["--settings", account.claude_settings] if account.claude_settings else []),
                "--model",
                session.model,
                *self._effort_options(session),
                "--dangerously-skip-permissions",
            ]
            if established:
                return [*argv, "--resume", session.cli_session_id]
            return [*argv, "--session-id", session.cli_session_id]
        options = [
            "--json",
            "-m",
            session.model,
            *self._effort_options(session),
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "-o",
            str(files.last_message),
        ]
        if session.cli_session_id:
            return [executable, "exec", "resume", *options, session.cli_session_id, "-"]
        return [executable, "exec", *options, "-C", session.cwd, "-"]

    @staticmethod
    def _effort_options(session: Session) -> list[str]:
        """The effort flag of this session's CLI, or none for `default`."""
        if session.effort == DEFAULT_EFFORT:
            return []
        if session.cli == "claude":
            return ["--effort", session.effort]
        return ["-c", f"model_reasoning_effort={session.effort}"]

    # --- turns ------------------------------------------------------------------------------

    def send(self, session_id: str, text: str) -> Turn:
        """Start one turn, or refuse with nothing written when one is already running."""
        return self._send(session_id, text, None)[0]

    def send_request(
        self,
        session_id: str,
        text: str,
        request_id: str,
        *,
        card: dict[str, Any] | None = None,
        note: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[Turn, bool]:
        """Claim by request id and launch only a newly created turn, after its transaction commits.

        A replay returns the turn; different inputs raise RequestConflict. `card` binds the id;
        `note` reaches the prompt and feed without binding it.
        """
        return self._send(session_id, text, request_id, card, note, metadata)

    def _send(
        self,
        session_id: str,
        text: str,
        request_id: str | None,
        card: dict[str, Any] | None = None,
        note: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[Turn, bool]:
        if not text.strip():
            raise RunnerError("an empty message starts no turn")
        prompt = f"{text.rstrip()}\n\n{note.strip()}\n" if note and note.strip() else text
        with self.admission.mutation(), self._lock:
            if request_id is None or self.store.request(request_id) is None:
                self.restored_contexts.admit(session_id)
            turn, created = self.store.claim_turn(
                session_id,
                text,
                lambda seq: self.files(session_id, seq).stdout,
                request_id=request_id,
                card=card,
                prompt=prompt,
                metadata=metadata,
            )
            if not created:
                return turn, False
            self._start(session_id, turn.seq, prompt)
        return self.store.turn(session_id, turn.seq), True

    def _start(self, session_id: str, seq: int, text: str) -> None:
        """Launch the process of a claimed `running` turn and its waiter; the caller holds `_lock`."""
        try:
            prepared = self._prepare(session_id, seq, text)
        except Exception as exc:
            self._abandon(session_id, seq, None, f"could not prepare the turn: {type(exc).__name__}: {exc}")
            raise
        self._run(session_id, seq, prepared)

    def _prepare(self, session_id: str, seq: int, text: str) -> _Prepared:
        """Read and write everything a launch needs, before anything is launched."""
        files = self.files(session_id, seq)
        # Read after the claim: the previous turn may have recorded Codex's thread id.
        session = self.store.session(session_id)
        restored = self.restored_contexts.prompt(session, seq, text)
        if restored is None:
            # Ordinary sessions can probe an uncertain first attempt with `_resume_instead`.
            established = any(
                earlier.state == COMPLETED for earlier in self.store.turns(session_id) if earlier.seq < seq
            )
        else:
            established, text = restored
        account, passed = self._launch_account(session.cli, session.model)
        argv = self.argv(session, files, account, established=established)
        files.directory.mkdir(parents=True, exist_ok=True)
        files.prompt.write_text(text, encoding="utf-8")
        return _Prepared(session, account, argv, files, passed)

    def _run(self, session_id: str, seq: int, prepared: _Prepared) -> None:
        """Launch a prepared turn and start its waiter; any failure settles it `failed` (`_abandon`)."""
        process = self._launch(prepared.session, seq, prepared.argv, prepared.files)
        try:
            thread = threading.Thread(
                target=self._wait,
                args=(
                    prepared.session,
                    seq,
                    process,
                    prepared.argv,
                    prepared.files,
                    prepared.account,
                    prepared.passed,
                ),
                name=f"po-turn-{session_id}-{seq}",
                daemon=True,
            )
            self._live[(session_id, seq)] = _Live(process, thread)
            thread.start()
        except BaseException as exc:
            self._live.pop((session_id, seq), None)
            self._abandon(
                session_id,
                seq,
                process,
                f"the turn's waiter did not start: {type(exc).__name__}: {exc}",
            )
            raise

    def _launch(self, session: Session, seq: int, argv: list[str], files: TurnFiles) -> Any:
        """Start one CLI process for a turn and record it, or leave no live process group behind.

        Output is appended, so a turn relaunched by `_resume_instead` keeps both attempts' raw output.
        """
        try:
            self.restored_contexts.launching(session, seq)
            process = self._turn_launcher(
                session,
                seq,
                argv,
                files,
                self.session_environment(session, seq),
                self._head_spec(session),
            )
        except (OSError, RuntimeError) as exc:
            reason = f"could not start {argv[0]}: {exc}"
            if getattr(exc, "cleanup_complete", True) is False:
                # The scope may still own a head: a turn recorded failed here could still execute.
                self._remember_outcome(session.session_id, seq, {"state": FAILED, "reason": reason})
                raise RunnerError(reason) from None
            self._abandon(session.session_id, seq, None, reason)
            raise RunnerError(reason) from None
        try:
            if not self.store.record_process(
                session.session_id, seq, process.pid, process_identity(process.pid)
            ):
                raise RunnerError(
                    f"turn {seq} of PO session {session.session_id} was settled while it started"
                )
        except BaseException as exc:
            self._abandon(
                session.session_id,
                seq,
                process,
                f"the turn's process could not be recorded, so it was killed: {type(exc).__name__}: {exc}",
            )
            raise
        return process

    def session_environment(self, session: Session, seq: int | None = None) -> dict[str, str]:
        """The launch environment with the session id and, when known, the input's request id.

        A request id that cannot be read leaves PO_REQUEST_ENV unset instead of refusing the turn. A
        codex turn without a login in `codex_home()` raises `CodexHomeLoginMissing`.
        """
        environment = {key: value for key, value in self.env.items() if key != PO_REQUEST_ENV}
        environment[PO_SESSION_ENV] = session.session_id
        if session.cli == "codex":
            environment["CODEX_HOME"] = str(self.codex_home())
        if seq is not None:
            try:
                request_id = self.store.turn_request_id(session.session_id, seq)
            except Exception as exc:  # noqa: BLE001 - a turn is not refused for its provenance
                print(
                    f"ummanu po: turn {session.session_id}/{seq} starts without ${PO_REQUEST_ENV}: "
                    f"{type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                request_id = None
            if request_id:
                environment[PO_REQUEST_ENV] = request_id
        return environment

    def _finish(self, session_id: str, seq: int, state: str, reason: str) -> bool:
        """Settle a turn failed or interrupted through `_terminal`."""
        return self._terminal(session_id, seq, {"state": state, "reason": reason})

    def _abandon(self, session_id: str, seq: int, process: Any | None, reason: str) -> None:
        """Kill the process group, settle the turn failed and reap.

        If the store does not answer, the row stays running for recovery. An unproven scope raises, so
        ownership and the row are kept.
        """
        if process is not None and ScopedHeadLifecycle.from_run_dir(self._scope_dir(session_id, seq)) is None:
            _kill_group(process.pid)
        try:
            self._finish(session_id, seq, FAILED, reason)
        except MemoryScopeError:
            raise  # retain ownership and the running row for service recovery
        except Exception as exc:  # noqa: BLE001 - the unsettled row is recover()'s to settle
            print(
                f"ummanu po: turn {session_id}/{seq} left running for recovery: {reason}; "
                f"settling it failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
        if process is not None:
            try:
                process.wait(STOP_JOIN_SECONDS)
            except (subprocess.TimeoutExpired, RunnerError):
                pass

    def stop(self, session_id: str) -> Turn | None:
        """Kill the running turn's process group; the turn is `interrupted`, the session goes on."""
        return self._interrupt(session_id, None)

    def stop_turn(self, session_id: str, seq: int) -> Turn | None:
        """`stop`, but only while turn `seq` is the one running, so a stale stop form stops nothing newer.

        Check and kill share one lock, so a turn started in between is never hit.
        """
        return self._interrupt(session_id, seq)

    def _interrupt(self, session_id: str, seq: int | None) -> Turn | None:
        session = self.store.session(session_id)
        with self.admission.mutation(), self._lock:
            running = self.store.running_turns(session_id)
            if not running or (seq is not None and running[0].seq != seq):
                return None
            turn = running[0]
            live = self._live.get((session_id, turn.seq))
            scoped = ScopedHeadLifecycle.from_run_dir(self._scope_dir(session_id, turn.seq)) is not None
            if not scoped and live is not None:
                _kill_group(live.process.pid)
            elif (
                not scoped
                and turn.pid
                and turn.process_identity
                and process_identity(turn.pid) == turn.process_identity
            ):
                _kill_group(turn.pid)
            self._capture_thread_id(session, Path(turn.stdout_path))
            self._finish(session_id, turn.seq, INTERRUPTED, STOPPED_REASON)
        if live is not None:
            live.thread.join(STOP_JOIN_SECONDS)
        return self.store.turn(session_id, turn.seq)

    def recover(self, *, rerun: bool = False) -> list[Turn]:
        """Settle or re-run each running turn no waiter owns, at service start; one bad row stops no other.

        Kills only the recorded process identity. Without `rerun` the turn is settled interrupted; with
        it the same prompt and conversation run once more, and an interrupted re-run is never repeated.
        The launch is prepared before `mark_rerun` spends that allowance: a store failure there leaves
        the row for the next pass, any other failure settles it failed. Unhandled rows stay visible in
        `orphaned_turns`.
        """
        with self.admission.mutation():
            recovered: list[Turn] = []
            for turn in self.store.running_turns():
                key = (turn.session_id, turn.seq)
                with self._lock:
                    try:
                        if key in self._live and self._pending_outcome(turn.session_id, turn.seq) is None:
                            continue
                        done = self._recover_one(turn, rerun)
                    except Exception as exc:  # noqa: BLE001 - this row stays for the next pass
                        print(
                            f"ummanu po: turn {turn.session_id}/{turn.seq} not recovered yet: "
                            f"{type(exc).__name__}: {exc}",
                            file=sys.stderr,
                        )
                        continue
                if done:
                    try:
                        recovered.append(self.store.turn(turn.session_id, turn.seq))
                    except PoStoreError:
                        pass
            return recovered

    def _recover_one(self, turn: Turn, rerun: bool) -> bool:
        """Settle or re-run one turn this runner does not own; False when nothing changed. Needs `_lock`."""
        key = (turn.session_id, turn.seq)
        restored = self.restored_contexts.context(turn.session_id)
        if restored is not None and turn.seq <= restored["boundary"]:
            raise RunnerError("captured source turns cannot be recovered or re-run")
        outcome = self._pending_outcome(turn.session_id, turn.seq)
        if outcome is not None:
            return self._commit_ended(turn.session_id, turn.seq, outcome)
        alive = still_running(turn.pid, turn.process_identity)
        scoped = self._cleanup_turn_scope(turn.session_id, turn.seq)
        if restored is not None:
            if alive and not scoped:
                _kill_group(int(turn.pid))
            reason = (
                "completion and external effects are unknown; no automatic retry"
                if restored["phase"] == "established"
                else UNCERTAIN
            )
            return self._finish(turn.session_id, turn.seq, INTERRUPTED, f"{RECOVERED_REASON}; {reason}")
        if not rerun or turn.reason is not None:
            failed = self._rerun_failures.get(key)
            if failed is not None:
                state, reason = FAILED, failed
            elif rerun:
                state, reason = (
                    INTERRUPTED,
                    f"{RERUN_INTERRUPTED_REASON} (it was re-run because: {turn.reason})",
                )
            else:
                state, reason = INTERRUPTED, RECOVERED_REASON
            reason += "; its process was killed" if alive else ""
            if alive and not scoped:
                _kill_group(int(turn.pid))
            settled = self._finish(turn.session_id, turn.seq, state, reason)
            if settled:
                self._rerun_failures.pop(key, None)
                self._capture_thread_id(self.store.session(turn.session_id), Path(turn.stdout_path))
            return settled
        # Everything the re-run needs, before the allowance is spent.
        self._capture_thread_id(self.store.session(turn.session_id), Path(turn.stdout_path))
        try:
            prepared = self._prepare(turn.session_id, turn.seq, self._owner_text(turn.session_id, turn.seq))
        except PoStoreError:
            raise
        except Exception as exc:  # noqa: BLE001 - not a passing store failure: the row can never re-run
            if alive and not scoped:
                _kill_group(int(turn.pid))
            return self._finish(
                turn.session_id,
                turn.seq,
                FAILED,
                f"{RERUN_REASON}, but its re-run could not be prepared: {type(exc).__name__}: {exc}",
            )
        if alive and not scoped:
            _kill_group(int(turn.pid))
        why = RERUN_REASON + ("; its process was killed first" if alive else "")
        if not self.store.mark_rerun(turn.session_id, turn.seq, why):
            return False
        try:
            self._run(turn.session_id, turn.seq, prepared)
        except Exception as exc:  # noqa: BLE001 - `_abandon` settled it failed, or the next pass will
            self._rerun_failures[key] = f"{why}; the re-run did not start: {type(exc).__name__}: {exc}"
            print(
                f"ummanu po: re-run of turn {turn.session_id}/{turn.seq} did not start: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
        return True

    def orphaned_turns(self) -> list[Turn]:
        """`running` rows with no waiter of this runner: those recovery has not settled or re-run."""
        running = self.store.running_turns()
        with self._lock:
            return [
                turn
                for turn in running
                if (turn.session_id, turn.seq) not in self._live
                or self._pending_outcome(turn.session_id, turn.seq) is not None
            ]

    def _owner_text(self, session_id: str, seq: int) -> str:
        """The owner's message that started turn `seq`, from the feed the claim wrote it to."""
        for entry in self.store.feed(session_id):
            if entry.turn_seq == seq and entry.role == OWNER:
                return entry.text
        raise RunnerError(f"turn {seq} of PO session {session_id} has no owner message to re-run")

    def wait(self, session_id: str, seq: int, timeout: float | None = None) -> Turn:
        """Block until this runner's waiter has settled the turn."""
        with self._lock:
            live = self._live.get((session_id, seq))
        if live is not None:
            live.thread.join(timeout)
        return self.store.turn(session_id, seq)

    # --- settling ---------------------------------------------------------------------------

    def _wait(
        self,
        session: Session,
        seq: int,
        process: Any,
        argv: list[str],
        files: TurnFiles,
        account: PoAccount,
        passed: HeadReadiness | None = None,
    ) -> None:
        """Settle a launched turn; `passed` is the red verdict of the CLI's own account it skipped."""
        try:
            if passed is not None:
                self._moved(
                    TurnMove(
                        session,
                        session,
                        seq,
                        passed.resource,
                        account.resource,
                        f"is held {passed.status}: {passed.reason}",
                        None,
                        passed.until,
                        fresh=False,
                    )
                )
            code = process.wait()
            relaunched = self._resume_instead(session, account, seq, code, argv, files)
            if relaunched is not None:
                code = relaunched.wait()
            final_process = relaunched if relaunched is not None else process
            start = OutputStart()
            prompt: str | None = None
            renewed = self._start_anew(session, account, seq, code, files)
            if renewed is not None:
                session, final_process, start, prompt = renewed
                code = final_process.wait()
            tried = {account.resource}
            # Each move leaves a resource tried and red, so the walk ends within the registry's accounts.
            while True:
                fallen = self._fall_over(session, account, seq, code, files, start, tried, prompt)
                if fallen is None:
                    break
                session, account, final_process, start, prompt = fallen
                tried.add(account.resource)
                code = final_process.wait()
            self._settle(
                session,
                seq,
                code,
                files,
                head_loss_reason=getattr(final_process, "head_loss_reason", None),
                stopped=getattr(final_process, "stopped", False),
                start=start,
            )
        except Exception as exc:  # noqa: BLE001 - a waiter must never leave a turn running without a word
            try:
                if self._pending_outcome(session.session_id, seq) is None:
                    self._finish(
                        session.session_id,
                        seq,
                        FAILED,
                        f"the runner could not settle this turn: {type(exc).__name__}: {exc}",
                    )
                else:
                    print(
                        f"ummanu po: turn {session.session_id}/{seq} has a saved outcome for recovery to "
                        f"commit: {type(exc).__name__}: {exc}",
                        file=sys.stderr,
                    )
            except Exception as nested:  # noqa: BLE001 - the store itself is what failed
                print(
                    f"ummanu po: turn {session.session_id}/{seq} left running: "
                    f"{type(exc).__name__}: {exc}; then {type(nested).__name__}: {nested}",
                    file=sys.stderr,
                )
        finally:
            with self._lock:
                self._live.pop((session.session_id, seq), None)
            if self.on_settled is not None:
                try:
                    self.on_settled(session.session_id, seq)
                except Exception as exc:  # noqa: BLE001 - a listener never unsettles a turn
                    print(
                        f"ummanu po: after turn {session.session_id}/{seq}: {type(exc).__name__}: {exc}",
                        file=sys.stderr,
                    )

    def live_count(self) -> int:
        """How many turns this runner's waiters still hold."""
        with self._lock:
            return len(self._live)

    def _can_retry(self, session_id: str, seq: int) -> bool:
        """Under the admission and runner locks, only an unsettled turn can change providers or resume."""
        return (
            self.store.turn(session_id, seq).state == RUNNING
            and self._pending_outcome(session_id, seq) is None
        )

    def _resume_instead(
        self, session: Session, account: PoAccount, seq: int, code: int, argv: list[str], files: TurnFiles
    ) -> Any | None:
        """Relaunch a Claude turn with --resume, only when the CLI refused its session id as in use.

        A missing-conversation refusal is `_start_anew`'s; no completed turn is required.
        """
        if session.cli != "claude" or code != 1 or "--session-id" not in argv:
            return None
        if self.restored_contexts.context(session.session_id) is not None:
            return None
        if CLAUDE_SESSION_IN_USE not in self._stderr_tail(files):
            return None
        with self.admission.locked(), self._lock:
            if not self._can_retry(session.session_id, seq):
                return None
            process = self._launch(session, seq, self.argv(session, files, account, established=True), files)
            live = self._live.get((session.session_id, seq))
            if live is not None:
                live.process = process
        return process

    def _start_anew(
        self, session: Session, account: PoAccount, seq: int, code: int, files: TurnFiles
    ) -> tuple[Session, Any, OutputStart, str] | None:
        """Relaunch a turn whose Claude conversation is gone in a new one that begins with the recent feed.

        Claude has no conversation under the id when the turns since it was chosen were stopped before
        Claude saved them, or when Claude's own cleanup removed it. The refused turn did no work. The
        refusal has to name the session's present id: a re-run appends to the files of the attempt before
        it. The last item of the answer is the turn's own input, for `_fall_over`.
        """
        refusal = f"{CLAUDE_CONVERSATION_MISSING}: {session.cli_session_id}"
        if session.cli != "claude" or code != 1 or refusal not in self._stderr_tail(files):
            return None
        if self.restored_contexts.context(session.session_id) is not None:
            return None
        with self.admission.locked(), self._lock:
            if not self._can_retry(session.session_id, seq):
                return None
            prompt = files.prompt.read_text(encoding="utf-8")
            feed = [entry for entry in self.store.feed(session.session_id) if entry.turn_seq < seq]
            renewed = self.store.switch_cli(
                session.session_id,
                cli=session.cli,
                model=session.model,
                effort=session.effort,
                cli_session_id=str(uuid.uuid4()),
            )
            files.prompt.write_text(
                "[ummanu] Claude no longer has this PO session's earlier conversation, so the session "
                f"continues here in a new one. {_history_section(feed)}{prompt}",
                encoding="utf-8",
            )
            start = OutputStart.now(files)
            process = self._launch(renewed, seq, self.argv(renewed, files, account), files)
            live = self._live.get((session.session_id, seq))
            if live is not None:
                live.process = process
        print(
            f"ummanu po: turn {session.session_id}/{seq}: claude has no conversation {session.cli_session_id}; "
            f"the session continues in the new conversation {renewed.cli_session_id}",
            file=sys.stderr,
        )
        return renewed, process, start, prompt

    def _settle(
        self,
        session: Session,
        seq: int,
        code: int,
        files: TurnFiles,
        *,
        head_loss_reason: str | None = None,
        stopped: bool = False,
        start: OutputStart,
    ) -> None:
        """Commit the outcome of an ended turn, saved first so that a store that fails here loses nothing.

        The failure of a CLI that was stopped from outside is not saved: when the store went down with it,
        recovery re-runs the turn the shutdown cut off.
        """
        with self.admission.locked(), self._lock:
            outcome = self._read_outcome(session, code, files, head_loss_reason=head_loss_reason, start=start)
            cut_off = stopped or code in (-signal.SIGTERM, 128 + signal.SIGTERM)
            if outcome["state"] != FAILED or not cut_off:
                self._remember_outcome(session.session_id, seq, outcome)
            if self.store.turn(session.session_id, seq).state == RUNNING:
                self._commit_ended(session.session_id, seq, outcome)

    def _commit_ended(self, session_id: str, seq: int, outcome: dict[str, Any]) -> bool:
        """Commit what `_read_outcome` answered for a running turn, with what it tells about the session."""
        if outcome.get("thread_id"):
            self.store.set_cli_session_id(session_id, outcome["thread_id"])
        native = outcome.get("restore_native_id")
        if native is not None and native != self.store.session(session_id).cli_session_id:
            outcome = {"state": INTERRUPTED, "reason": UNCERTAIN}
        return self._terminal(session_id, seq, outcome)

    def _read_outcome(
        self,
        session: Session,
        code: int,
        files: TurnFiles,
        *,
        head_loss_reason: str | None,
        start: OutputStart,
    ) -> dict[str, Any]:
        """How an ended turn came out, from its files alone: the store is not asked.

        `thread_id` is the Codex conversation the session does not know yet, for whoever commits the outcome.
        """
        stdout = files.stdout.read_bytes()[start.stdout :].decode("utf-8", errors="replace")
        thread_id = codex_thread_id(stdout) if session.cli == "codex" else None
        if session.cli == "claude":
            answer, missing = claude_final_answer(stdout)
            resolved = claude_resolved_model(stdout)
        else:
            answer, missing = self._codex_final_answer(files)
            try:
                resolved = codex_resolved_model(self.codex_home(), session.cli_session_id or thread_id)
            except CodexHomeLoginMissing:
                resolved = None  # the model's name is not worth the answer
        outcome: dict[str, Any] = {"resolved_model": resolved}
        if thread_id and not session.cli_session_id:
            outcome["thread_id"] = thread_id
        if code != 0:
            reason = f"{session.cli} exited with status {code}"
            if head_loss_reason:
                reason = f"{head_loss_reason}: {reason}"
            tail = self._stderr_tail(files, start.stderr)
            return {**outcome, "state": FAILED, "reason": f"{reason}: {tail}" if tail else reason}
        if answer is None:
            return {**outcome, "state": FAILED, "reason": missing or "no final answer"}
        restored = self.restored_contexts.context(session.session_id)
        if restored is not None and restored["phase"] == "launching":
            native = (
                thread_id
                if session.cli == "codex"
                else next(
                    (
                        document.get("session_id")
                        for document in _json_documents(stdout)
                        if isinstance(document, dict) and document.get("type") == "result"
                    ),
                    None,
                )
            )
            if (
                not isinstance(native, str)
                or not native
                or (session.cli == "claude" and native != session.cli_session_id)
            ):
                return {**outcome, "state": INTERRUPTED, "reason": UNCERTAIN}
            outcome["restore_native_id"] = native
        return {**outcome, "state": COMPLETED, "answer": answer}

    # --- provider fallback ---------------------------------------------------------------------

    def accounts(self, cli: str) -> list[PoAccount]:
        """The accounts a CLI's PO turns may run on, its own first.

        Its own is the first resource its registry profiles name. Another counts only when a profile
        reaches it through its own `claude_settings` login. No profile: the product's default.
        """
        found: dict[str, PoAccount] = {}
        for spec in self.head_specs.values():
            if spec.adapter != cli or not spec.resource or spec.resource in found:
                continue
            if not found or spec.claude_settings:
                found[spec.resource] = PoAccount(spec.resource, spec.claude_settings)
        return list(found.values()) or [PoAccount(DEFAULT_CLI_RESOURCES[cli])]

    def _red(self, model: str) -> dict[str, HeadReadiness]:
        """The resources that would refuse a turn on `model` now."""
        return HeadHealth(None, self.data_dir).red_resources(model=model)

    def _launch_account(self, cli: str, model: str) -> tuple[PoAccount, HeadReadiness | None]:
        """The CLI's first account not held red for `model`, with the red verdict of its own account when that one is
        passed over; its own account when every one is held red."""
        accounts = self.accounts(cli)
        red = self._red(model)
        ready = next((account for account in accounts if account.resource not in red), accounts[0])
        return ready, (None if ready == accounts[0] else red[accounts[0].resource])

    def _ready_account(self, cli: str, model: str, tried: set[str]) -> PoAccount | None:
        red = self._red(model)
        return next(
            (account for account in self.accounts(cli) if account.resource not in tried | red.keys()), None
        )

    def _provider_failure(
        self, session: Session, code: int, files: TurnFiles, start: OutputStart
    ) -> ProviderError | None:
        """The provider refusal in a failed turn's output, or None. Reads the turn's files only."""
        try:
            stdout = files.stdout.read_bytes()[start.stdout :].decode("utf-8", errors="replace")
        except OSError:
            stdout = ""
        if session.cli == "claude":
            answer, _missing = claude_final_answer(stdout)
        else:
            answer, _missing = self._codex_final_answer(files)
        if code == 0 and answer is not None:
            return None
        return po_provider_error(session.cli, stdout, self._stderr_tail(files, start.stderr))

    def _hold_red(self, session: Session, account: PoAccount, failure: ProviderError) -> None:
        """Mark `account`'s resource red until the refusal's reset or a bounded backoff."""
        resource = account.resource
        now = time.time()
        try:
            HeadHealth(None, self.data_dir, owner_events=self.store).record(
                resource,
                failure_status(failure.kind),
                f"provider error in a PO turn on {session.cli}/{session.model}: {failure.summary}",
                now=now,
                until=failure_until(failure.kind, failure.reset_at, now),
            )
        except Exception as exc:  # noqa: BLE001 - the fallback does not depend on it
            print(
                f"ummanu po: could not record {resource} red: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )

    def _fall_over(
        self,
        session: Session,
        account: PoAccount,
        seq: int,
        code: int,
        files: TurnFiles,
        start: OutputStart,
        tried: set[str],
        prompt: str | None,
    ) -> tuple[Session, PoAccount, Any, OutputStart, str] | None:
        """Retry a provider-refused turn in a fresh conversation prefixed with the session's recent feed.

        Another ready account of the same CLI comes first when the refusal is the account's or its
        resource was already red; then `fallback_choice`'s CLI. `prompt` is the turn's own input, None to
        read it from the prompt file. None means the turn stays where it is; without a refusal that is
        answered before the first store call, so `_settle` saves the outcome whatever state the store is in.
        """
        if self.fallback_choice is None:
            return None
        if self.restored_contexts.context(session.session_id) is not None:
            return None
        failure = self._provider_failure(session, code, files, start)
        if failure is None:
            return None
        # Stop kills the process before it commits the interruption. A retry notice in
        # that process's output is not a provider refusal.
        with self.admission.locked(), self._lock:
            if not self._can_retry(session.session_id, seq):
                return None
            already = self._red(session.model)
            self._hold_red(session, account, failure)
        choice = self.fallback_choice(session)
        other = choice if choice is not None and choice[0] != session.cli else None
        refused = f"turn {session.session_id}/{seq} refused by {session.cli} on {account.resource} ({failure.summary})"
        target: tuple[str, str, str, PoAccount] | None = None
        if failure.kind in ACCOUNT_FAILURE_KINDS or account.resource in already:
            same = self._ready_account(session.cli, session.model, tried)
            if same is not None:
                target = (session.cli, session.model, session.effort, same)
        if target is None and other is not None:
            target = self._other_cli(other, tried, refused)
        if target is None:
            self._no_account(session, seq, ((session.cli, session.model), *((other[:2],) if other else ())))
            return None
        cli, model, effort, joined = target
        with self.admission.locked(), self._lock:
            if not self._can_retry(session.session_id, seq):
                return None
            if prompt is None:
                try:
                    prompt = files.prompt.read_text(encoding="utf-8")
                except OSError:
                    return None
            moved = self.store.switch_cli(
                session.session_id,
                cli=cli,
                model=model,
                effort=effort,
                cli_session_id=str(uuid.uuid4()) if cli == "claude" else None,
            )
            files.prompt.write_text(
                self._fallback_prompt(session, account, moved, joined, seq, failure, prompt), encoding="utf-8"
            )
            start = OutputStart.now(files)
            process = self._launch(moved, seq, self.argv(moved, files, joined, established=False), files)
            live = self._live.get((session.session_id, seq))
            if live is not None:
                live.process = process
        print(
            f"ummanu po: {refused}; the session continues on {cli}/{model} on {joined.resource}",
            file=sys.stderr,
        )
        held = self._red(session.model).get(account.resource)
        self._moved(
            TurnMove(
                session,
                moved,
                seq,
                account.resource,
                joined.resource,
                f"refused it ({failure.kind}): {failure.summary}",
                failure,
                held.until if held is not None else 0.0,
                fresh=True,
            )
        )
        return moved, joined, process, start, prompt

    def _other_cli(
        self, choice: tuple[str, str, str], tried: set[str], refused: str
    ) -> tuple[str, str, str, PoAccount] | None:
        """fallback_choice's CLI, model and effort on its first ready account, or None with a journal line."""
        cli, model, effort = choice
        ready = self._ready_account(cli, model, tried)
        if ready is None:
            red = self._red(model)
            states = ", ".join(
                f"{account.resource} {red[account.resource].status} until {until_text(red[account.resource].until)}"
                if account.resource in red
                else f"{account.resource} already tried"
                for account in self.accounts(cli)
            )
            print(
                f"ummanu po: {refused}; no {cli} account is ready ({states}), so the turn fails",
                file=sys.stderr,
            )
            return None
        if cli == "codex":
            # Before the switch commits: a codex launch with no login would fail the turn on codex.
            try:
                self.codex_home()
            except CodexHomeLoginMissing as exc:
                print(
                    f"ummanu po: {refused}; codex cannot run it ({exc}), so the turn fails", file=sys.stderr
                )
                return None
        return cli, model, effort, ready

    def _no_account(self, session: Session, seq: int, choices: tuple[tuple[str, str], ...]) -> None:
        """Tell on_no_account when every account of each CLI and model in `choices` is held red."""
        if self.on_no_account is None:
            return
        held: dict[str, HeadReadiness] = {}
        for cli, model in choices:
            red = self._red(model)
            for account in self.accounts(cli):
                if account.resource not in red:
                    return
                held.setdefault(account.resource, red[account.resource])
        try:
            self.on_no_account(session, seq, held)
        except Exception as exc:  # noqa: BLE001 - a listener never unsettles a turn
            print(
                f"ummanu po: after turn {session.session_id}/{seq} found no account: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )

    def _moved(self, move: TurnMove) -> None:
        if self.on_move is None:
            return
        try:
            self.on_move(move)
        except Exception as exc:  # noqa: BLE001 - a listener never fails the turn it is told about
            print(
                f"ummanu po: after moving turn {move.picked.session_id}/{move.seq}: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )

    def _fallback_prompt(
        self,
        previous: Session,
        left: PoAccount,
        moved: Session,
        joined: PoAccount,
        seq: int,
        failure: ProviderError,
        prompt: str,
    ) -> str:
        """The rerun turn's prompt: why the CLI or account changed, the session's recent feed, then the input."""
        try:
            feed = [entry for entry in self.store.feed(previous.session_id) if entry.turn_seq < seq]
        except Exception:  # noqa: BLE001 - the rerun goes ahead without its history
            feed = []
        return (
            f"[ummanu] This PO session ran on {previous.cli}/{previous.model} ({left.resource}) until its "
            f"provider refused this turn ({failure.summary}). It continues here on {moved.cli}/{moved.model} "
            f"({joined.resource}) in a new conversation. {_history_section(feed)}{prompt}"
        )

    def codex_home(self) -> Path:
        """The CODEX_HOME codex turns run with and rollouts are read from, resolved as for pipeline heads.

        Raises `CodexHomeLoginMissing` when it holds no login.
        """
        return Path(resolve_codex_home({}, data_dir=self.data_dir).path)

    @staticmethod
    def _codex_final_answer(files: TurnFiles) -> tuple[str | None, str | None]:
        try:
            answer = files.last_message.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None, "codex wrote no last message"
        return (answer, None) if answer else (None, "codex's last message is empty")

    @staticmethod
    def _stderr_tail(files: TurnFiles, start: int = 0) -> str:
        try:
            with files.stderr.open("rb") as stream:
                stream.seek(max(start, stream.seek(0, os.SEEK_END) - STDERR_TAIL_BYTES))
                data = stream.read(STDERR_TAIL_BYTES)
        except OSError:
            return ""
        return data.decode("utf-8", errors="replace").strip()

    def _capture_thread_id(self, session: Session, stdout_path: Path, stdout: str | None = None) -> None:
        """Keep Codex's thread id from any turn that reached it, so the next turn can resume."""
        if session.cli != "codex" or session.cli_session_id:
            return
        if stdout is None:
            try:
                stdout = stdout_path.read_bytes().decode("utf-8", errors="replace")
            except OSError:
                return
        thread_id = codex_thread_id(stdout)
        if thread_id:
            self.store.set_cli_session_id(session.session_id, thread_id)


def po_provider_error(cli: str, stdout: str, stderr: str) -> ProviderError | None:
    """The last classifiable Claude error result or Codex error or turn.failed event, else stderr's.

    The last one is the CLI's final error, not a retry notice before it. Answer text is never read as
    an error record.
    """
    found: ProviderError | None = None
    for document in _json_documents(stdout, whole=False):
        if not isinstance(document, dict):
            continue
        text = ""
        if cli == "claude" and document.get("type", "result") == "result" and document.get("is_error"):
            text = str(document.get("result") or document.get("subtype") or "")
        elif cli == "codex" and document.get("type") in ("error", "turn.failed"):
            error = document.get("error")
            message = error.get("message") if isinstance(error, dict) else document.get("message")
            info = error.get("codex_error_info") if isinstance(error, dict) else None
            if str(info or "") in CODEX_QUOTA_ERROR_INFOS:
                text = str(message or info)
                found = ProviderError(
                    KIND_QUOTA, None, summarize_provider_error(text), reset_at=reset_time(text)
                )
                continue
            text = str(message or "")
        classified = classify_provider_error(text) if text.strip() else None
        if classified is not None:
            found = classified
    if found is None and (stderr or "").strip():
        found = classify_provider_error(stderr)
    return found


__all__ = [
    "PO_REQUEST_ENV",
    "PO_SESSION_ENV",
    "RECOVERED_REASON",
    "RERUN_INTERRUPTED_REASON",
    "RERUN_REASON",
    "RUNS_DIR_NAME",
    "STOPPED_REASON",
    "PoAccount",
    "PoRunner",
    "RunnerError",
    "TurnFiles",
    "TurnMove",
    "claude_final_answer",
    "claude_resolved_model",
    "codex_resolved_model",
    "codex_thread_id",
    "po_provider_error",
    "process_identity",
    "runs_dir",
    "still_running",
    "turn_environment",
]
