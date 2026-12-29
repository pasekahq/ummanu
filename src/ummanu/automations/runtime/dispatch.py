"""Drive one supervised local-PTY head per triggered agent under its run lock.

An unusable profile fails closed: the reason is recorded, the tick exits 1 and existing heads and
reports are kept. A paused pipeline exits 0. `head_run.json` carries the head to later ticks: a
working head refuses a second bring-up, and only a positively quiescent idle head or one its provider
refused is retired. Any `terminal_handle.json` fences the launch until an operator removes it.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from ummanu.head_health import (
    HeadHealth,
    failure_status,
    failure_until,
    reset_passed,
    resolve_head_chain,
    until_text,
)
from ummanu.runtime import claude_env
from ummanu.runtime.codex_preflight import (
    CodexPreflightError,
    preflight_codex_launch,
)
from ummanu.runtime.head import (
    HEAD_ALIVE,
    HEAD_BUSY,
    HEAD_GONE,
    STANDING_BINDING,
    HeadRun,
    HeadSpec,
    NudgePointer,
    StopInitiator,
    TaskRef,
    new_run_id,
    render_head_command,
    with_pid_heartbeat,
)
from ummanu.runtime.head.identity import head_process_status
from ummanu.runtime.head_runtime_backends import build_head_runtime
from ummanu.runtime.head_runtimes import LOCAL_PTY_RUNTIME
from ummanu.runtime.paths import env_value
from ummanu.runtime.redact import scrub_secrets
from ummanu.runtime.state import AgentState

from .production_telemetry import data_dir as _installation_data_dir

_REPO_ROOT = Path(__file__).resolve().parents[4]
CLAUDE_JSON = Path(env_value("UMMANU_CLAUDE_JSON", str(Path.home() / ".claude.json")))

#: The `runs.jsonl` action of a tick that failed closed with no supervised head to raise.
NO_SUPERVISED_HEAD = "no-supervised-head"
#: The `runs.jsonl` action of a tick refused because a pane is still recorded as this role's head.
SUPERVISED_OWNER_CONFLICT = "supervised-owner-conflict"
#: Nonzero, so the unit of a tick that refused to raise a head records a failure.
REFUSED_EXIT = 1


@dataclass(frozen=True)
class DispatchCommand:
    skill: str
    launch: str
    profile: str | None
    card_ref: str | None = None
    prompt_after_start: bool = False
    head_profile: dict | None = None


class StewardReportBoard(Protocol):
    """The report-card port of the triggered-agent head driver."""

    def create_report(self, *, project: str, title: str, slug: str) -> str: ...

    def move_report(self, *, reference: str, target: Literal["done", "blocked"], reason: str) -> None: ...


class NoSupervisedHead(Exception):
    """No usable local-PTY head to launch; `_tick` turns it into `_fail_closed`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _workspace(agent: str) -> str:
    return env_value("UMMANU_WORKSPACE", nonempty=True) or str(Path.home() / "orca/workspaces/ummanu" / agent)


def _load_spec(agent: str) -> dict:
    return tomllib.loads(
        (_REPO_ROOT / "src" / "ummanu" / "automations" / "agents" / agent / "automation.toml").read_text()
    )


def _pipeline_paused() -> bool:
    """Whether either pause mode is set. A pause state that raises on read also counts as paused.

    A flag file with broken JSON does not raise: `pause.load` reads it as not paused. The lazy import
    avoids a process-start cycle with the pipeline package.
    """
    try:
        from ..agents.pipeline import pause as pipeline_pause

        return pipeline_pause.is_paused()
    except Exception as exc:  # noqa: BLE001 - an unreadable pause state refuses the dispatch
        print(
            f"dispatch: pipeline pause state is unreadable; refusing dispatch ({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        return True


@dataclass(frozen=True)
class RegistrySnapshot:
    """The one registry reading a tick uses for routing, health fallback and resolution.

    An unreadable registry is None with its error, and the dispatch fails closed on it.
    """

    registry: Any | None
    error: str = ""


def _registry_snapshot() -> RegistrySnapshot:
    """Read the head registry file; probes no resource and never raises."""
    try:
        from ummanu.runtime import heads as pipeline_heads

        return RegistrySnapshot(pipeline_heads.load_registry())
    except Exception as exc:  # noqa: BLE001 - an unreadable registry is reported, not raised
        return RegistrySnapshot(None, f"{type(exc).__name__}: {exc}")


def _preferred_head(agent: str, spec: dict, snapshot: RegistrySnapshot | None = None) -> str | None:
    """The role default from the tick snapshot, with the spec's `head` as last resort.

    A route to an undefined profile raises.
    """
    registry = (_registry_snapshot() if snapshot is None else snapshot).registry
    if registry is None:
        return spec.get("head")
    routed = registry.role_default(agent)
    if routed:
        return routed
    fallback = spec.get("head")
    return registry.resolve(fallback) if fallback else fallback


class _RegistryCatalog:
    """The head catalog `HeadHealth` asks, answered from a loaded registry."""

    def __init__(self, registry: Any) -> None:
        self.registry = registry

    def head_profile(self, head: str) -> dict:
        return self.registry.profile(head)

    def resource(self, resource: str) -> dict:
        return self.registry.resources[resource]


def _head_health(registry: Any) -> HeadHealth:
    """Resource health over the same on-disk probe cache the card heads use."""
    return HeadHealth(_RegistryCatalog(registry), _installation_data_dir())


def _head_fallback(registry: Any, head: str) -> list[str] | None:
    """`head`'s fallback chain, or None when the registry does not describe it."""
    from ummanu.runtime.heads import HeadRegistryError

    try:
        return list(registry.profile(head).get("fallback") or [])
    except HeadRegistryError:
        return None


@dataclass(frozen=True)
class LaunchResolution:
    """The usable supervised head, selected before any report card is created."""

    #: The role's skill text from its spec, without a `--card` argument.
    skill: str
    #: The resolved profile name and its registry data.
    profile: str
    head_profile: dict


def _resolve_launch(
    agent: str, variant: str | None = None, snapshot: RegistrySnapshot | None = None
) -> LaunchResolution:
    """Resolve a local-PTY profile against live health, using the tick snapshot.

    Raises `NoSupervisedHead` when nothing resolves or renders; there is no bare-CLI fallback.
    `variant` selects the skill of `spec["variants"][variant]`.
    """
    snapshot = _registry_snapshot() if snapshot is None else snapshot
    spec = _load_spec(agent)
    skill = spec["variants"][variant]["skill"] if variant else spec["skill"]
    registry = snapshot.registry
    if registry is None:
        raise NoSupervisedHead(f"the head registry would not load ({snapshot.error or 'unreadable'})")
    try:
        head = _preferred_head(agent, spec, snapshot)
    except Exception as exc:  # noqa: BLE001 - any routing failure is no supervised head
        raise NoSupervisedHead(f"no head profile is routed to {agent} ({exc})") from None
    if not head:
        raise NoSupervisedHead(f"no head profile is routed to {agent}")
    try:
        health = _head_health(registry)
        choice = resolve_head_chain(head, health.check, lambda pid: _head_fallback(registry, pid))
        resolved = choice.head or head
        profile = dict(registry.profile(resolved))
    except Exception as exc:  # noqa: BLE001 - any profile failure is no supervised head
        raise NoSupervisedHead(f"head {head!r} could not be resolved to a profile ({exc})") from None
    try:
        # `from_profile` refuses every runtime but `local-pty`.
        HeadSpec.from_profile(resolved, profile)
    except Exception as exc:  # noqa: BLE001 - any spec failure is no supervised head
        raise NoSupervisedHead(f"head profile {resolved!r} will not make a head spec ({exc})") from None
    resolution = LaunchResolution(skill, resolved, profile)
    # Rendered here without a card, so a profile whose command will not render is refused before
    # `_TickReports.command` creates a report card for it.
    _render_launch(agent, resolution)
    return resolution


def _render_launch(
    agent: str,
    resolution: LaunchResolution,
    card_ref: str | None = None,
) -> tuple[str, str, bool]:
    """Return the skill with its `--card` argument, the launch command and prompt-after-start.

    Raises `NoSupervisedHead` when the command will not render.
    """
    skill = f"{resolution.skill} --card {card_ref}" if card_ref else resolution.skill
    try:
        rendered = render_head_command(
            resolution.head_profile,
            prompt=skill,
            role=agent,
            workspace=_workspace(agent),
            binding=STANDING_BINDING,
        )
    except Exception as exc:  # noqa: BLE001 - any render failure is no supervised head
        raise NoSupervisedHead(
            f"the command for head profile {resolution.profile!r} will not render ({exc})"
        ) from None
    return skill, rendered.command, rendered.prompt_after_start


def _launch_cmd(
    agent: str,
    variant: str | None = None,
    card_ref: str | None = None,
    snapshot: RegistrySnapshot | None = None,
) -> tuple[str, str, str, bool, dict]:
    """Resolve then render: skill, command, profile name, prompt-after-start and profile data."""
    resolution = _resolve_launch(agent, variant, snapshot)
    skill, launch, after_start = _render_launch(agent, resolution, card_ref)
    return skill, launch, resolution.profile, after_start, resolution.head_profile


def _steward_report_card(
    agent: str, variant: str | None, *, report_board: StewardReportBoard | None = None
) -> str | None:
    """Create the steward's claimed report card in In progress; other agents get None."""
    if agent != "steward":
        return None
    if report_board is None:
        raise RuntimeError("steward report board must be supplied by the composition root")
    now = datetime.now(UTC)
    kind = variant or "hourly"
    slug = f"steward-sweep-{now:%Y%m%d-%H%M%S}"
    return report_board.create_report(
        project=os.environ.get("UMMANU_META_PROJECT", "ummanu"),
        title=f"steward: {kind} sweep {now:%Y-%m-%d %H:%M UTC}",
        slug=slug,
    )


def _ensure_head_ready(ws: str, cmd: DispatchCommand, *, role: str = "service") -> None:
    """Prepare the workspace for its head adapter before the launch.

    Claude preparation is best-effort; the trust preflight of a prompt-after-start Codex head raises.
    """
    if cmd.prompt_after_start and str((cmd.head_profile or {}).get("adapter") or "") == "codex":
        spec = HeadSpec.from_profile(str(cmd.profile or role), cmd.head_profile)
        preflight_codex_launch(
            cmd.head_profile,
            ws,
            HeadRun(
                run_id=new_run_id(),
                spec=spec,
                workspace=ws,
                task_ref=TaskRef.standing(role),
                role=role,
            ),
        )
        return
    _ensure_claude_ready(ws)


def _ensure_claude_ready(ws: str) -> None:
    """Pre-answer folder trust and the theme picker, which would leave a fresh `claude` waiting forever.

    Best-effort: a config error is printed.
    """
    try:
        claude_env.ensure_trust(CLAUDE_JSON, ws)
        claude_env.ensure_theme(CLAUDE_JSON)
    except claude_env.ClaudeConfigError as e:
        print(f"dispatch: claude config prep failed ({e})")


def _standing_memory_run(agent: str, spec: HeadSpec, workspace: str, run_id: str) -> HeadRun:
    """The run of a scheduled head, with its pid heartbeat path under the installation data dir."""
    return HeadRun(
        run_id=run_id,
        spec=spec,
        workspace=workspace,
        task_ref=TaskRef.standing(agent),
        role=agent,
        pid_file=str(_installation_data_dir() / "memory" / "access-grants" / "heads" / f"{run_id}.pid"),
    )


def _memory_bound_launch(agent: str, run: HeadRun, command: str) -> str:
    """Attach a scheduled role's launch-bound Memory grant to its head command."""
    if agent not in {"curator", "retro", "steward"}:
        return command
    product_root = Path(os.environ.get("UMMANU_REPO") or _REPO_ROOT)
    grant = " ".join(
        (
            f"PYTHONPATH={shlex.quote(str(product_root / 'src'))}",
            "python3 -m ummanu.memory.grant_env",
            f"--head-run {shlex.quote(json.dumps(run.to_json(), separators=(',', ':')))}",
            f"--subject {shlex.quote(json.dumps({'kind': 'standing', 'ref': agent}, separators=(',', ':')))}",
            f"--data-dir {shlex.quote(str(_installation_data_dir()))}",
        )
    )
    # `exec env`, not bare `exec`: the rendered command leads with environment assignments, and POSIX
    # `exec` would take the first one as the program name and exit 127.
    launch = f'grant="$({grant})"; export "$grant"; exec env {command}'
    return f"/bin/sh -c {shlex.quote(launch)}"


def _memory_heartbeat(run: HeadRun, command: str) -> str:
    return with_pid_heartbeat(
        command,
        run.pid_file,
        identity={"run_id": run.run_id, "role": run.role, "task": f"{run.task_ref.kind}:{run.task_ref.ref}"},
    )


def _move_report(
    state: AgentState,
    event: str,
    reference: str | None,
    *,
    target: Literal["done", "blocked"],
    reason: str,
    action: str,
    report_board: StewardReportBoard | None,
    cause: BaseException | None = None,
) -> None:
    """Settle one steward report card no head will write: forget it, move it, log the outcome.

    A failed move is logged, never raised, so the caller's own outcome stands. `cause` is the failure
    the move answers, when the log should name it. Without a reference there is nothing to settle.
    """
    if not reference:
        return
    state.clear_active_report(reference)
    try:
        if report_board is None:
            raise RuntimeError("steward report board must be supplied by the composition root")
        report_board.move_report(reference=reference, target=target, reason=reason)
        named = {} if cause is None else {"error": str(cause)}
        state.log_run(event, action=action, result=target, reference=reference, **named)
    except Exception as error:  # noqa: BLE001 - a failed move is logged, not raised
        detail = str(error) if cause is None else f"{cause} (escalation failed: {error})"
        state.log_run(event, action=action, result="failed", reference=reference, error=detail)


def _active_reference(state: AgentState) -> str | None:
    """The recorded steward report's reference; other roles have none."""
    return (state.load_active_report() or {}).get("reference")


class _TickReports:
    """Own the report card this tick creates and any report inherited from a head it stops.

    Every exit from the scope settles what is outstanding, so no report is left without a writer,
    except on a refused tick (`hold_still`). One tick creates at most one report card.
    """

    NOTHING_DISPATCHED = (
        "this tick dispatched nothing after all, so the report card it made is closed unwritten."
    )

    def __init__(
        self, agent: str, state: AgentState, event: str, *, report_board: StewardReportBoard | None = None
    ) -> None:
        self.agent = agent
        self.state = state
        self.event = event
        self.report_board = report_board
        #: This tick's command, and whether its report card is discharged.
        self.cmd: DispatchCommand | None = None
        self.settled = True
        #: Set by a refused tick: it leaves every standing record and report as it found them.
        self.hold_still = False

    def __enter__(self) -> _TickReports:  # noqa: PYI034 - a final class; Self buys nothing here
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self.cmd is not None and not self.settled:
            if isinstance(exc, CodexPreflightError):
                self.preflight_failed(self.cmd, exc)
            elif exc is not None:
                self.failed(self.cmd, exc)
            else:
                self.undispatched(self.cmd, self.NOTHING_DISPATCHED)
        self._close_an_orphan()
        return False

    def command(self, variant: str | None, resolution: LaunchResolution) -> DispatchCommand:
        """Render the command with its new steward report and record that report as outstanding.

        Called only after a usable resolution. If the render with the card refuses, the unwritten card
        is closed before the refusal propagates.
        """
        card_ref = _steward_report_card(self.agent, variant, report_board=self.report_board)
        self.cmd = DispatchCommand(resolution.skill, "", resolution.profile, card_ref)
        self.settled = card_ref is None
        try:
            skill, launch, after_start = _render_launch(self.agent, resolution, card_ref)
        except NoSupervisedHead as refusal:
            self.undispatched(self.cmd, f"{self.NOTHING_DISPATCHED}\n\nrefusal: {refusal.reason}")
            raise
        self.cmd = DispatchCommand(
            skill,
            launch,
            resolution.profile,
            card_ref,
            prompt_after_start=after_start,
            head_profile=resolution.head_profile,
        )
        return self.cmd

    def taken(self, cmd: DispatchCommand, handle: str | None) -> None:
        """A head has this card now; the record names whose it is to write."""
        self.state.save_active_report(cmd.card_ref, handle)
        self.settled = True

    def undispatched(self, cmd: DispatchCommand, note: str) -> None:
        _move_report(
            self.state,
            self.event,
            cmd.card_ref,
            target="done",
            reason=note,
            action="dispatch-release",
            report_board=self.report_board,
        )
        self.settled = True

    def busy_stale(self, cmd: DispatchCommand, note: str) -> None:
        _move_report(
            self.state,
            self.event,
            cmd.card_ref,
            target="blocked",
            reason=note,
            action="dispatch-busy-escalation",
            report_board=self.report_board,
        )
        self.settled = True

    def failed(self, cmd: DispatchCommand, failure: BaseException) -> None:
        _move_report(
            self.state,
            self.event,
            cmd.card_ref,
            target="done",
            reason=(
                f"steward dispatch failed before the head accepted the report-card run.\n\nfailure: {failure}"
            ),
            action="dispatch-recovery",
            report_board=self.report_board,
        )
        self.settled = True

    def preflight_failed(self, cmd: DispatchCommand, failure: BaseException) -> None:
        _move_report(
            self.state,
            self.event,
            cmd.card_ref,
            target="blocked",
            reason=(
                "steward dispatch could not prepare the head workspace, so no head was started "
                "and no sweep ran.\n\n"
                f"failure: {failure}"
            ),
            action="dispatch-preflight",
            report_board=self.report_board,
            cause=failure,
        )
        self.settled = True

    def _close_an_orphan(self) -> None:
        """Close an active report only when neither `head_run` nor `terminal_handle` records a writer.

        The existence of `terminal_handle.json` counts as ownership whatever it holds.
        """
        if self.hold_still:
            return
        try:
            if self.state.load_active_report() is None:
                return
            if self.state.terminal_handle_file.exists():
                return
            if self.state.load_head_run() is not None:
                return
        except Exception:  # noqa: BLE001 - an unreadable head record leaves the report alone
            return
        _move_report(
            self.state,
            self.event,
            _active_reference(self.state),
            target="done",
            reason="the head that was writing this report is no longer this role's recorded head, so "
            "the report was closed unwritten by the tick that found it ownerless.",
            action="owner-report-release",
            report_board=self.report_board,
        )


def _codex_skill_prompt(skill: str) -> str:
    """Render the slash-named automation skill for Codex's composer."""
    if not skill.startswith("/"):
        return skill
    name, separator, arguments = skill[1:].partition(" ")
    # A bare `$name` opens Codex's skill picker, which consumes Enter. The trailing space accepts the
    # mention, so the delivery path's one Enter submits the turn.
    return f"${name} {arguments}" if separator else f"${name} "


class LocalPtyDispatchError(RuntimeError):
    """A supervised head could not be brought up."""


def _local_pty_runtime() -> Any:
    """The supervised backend over the installation's `heads/` root, as the dispatcher builds it."""
    return build_head_runtime(
        LOCAL_PTY_RUNTIME,
        local_pty_root=lambda: _installation_data_dir() / "heads",
        head_process_status=head_process_status,
    )


#: The initiator every stop by this driver names.
HANDOVER_INITIATOR = "triggered-agent-dispatch"
FAILED_BRING_UP_REASON = "this tick's bring-up failed, so the head it raised is nobody's"
IDLE_HEAD_REASON = "its turn ended and it sat idle, so this tick retires it and raises a fresh head"
PROVIDER_FAILURE_REASON = (
    "its provider refused its turn, so this tick records the resource red and raises the role on the "
    "next head of its chain"
)
#: The `runs.jsonl` action of a tick that retired the previous tick's finished, idle head.
SUPERVISED_IDLE_STOP = "supervised-idle-stop"
#: The `runs.jsonl` action of a tick that retired a head its provider refused.
SUPERVISED_PROVIDER_FAILURE = "supervised-provider-failure"
#: How long a standing head's turn must have been over before a tick may retire it. An adapter that
#: never exits on its own (Codex's TUI) would otherwise make every later tick a busy-skip; the grace
#: keeps a head that only paused inside its turn from being taken for finished.
IDLE_HEAD_GRACE_SECONDS = 600.0
#: How long after its launch a head may refuse ticks as busy before the tick's report card goes
#: Blocked instead of Done: two periods of the steward's three-hourly sweep. An idle head is retired
#: long before, so a head this old is stuck inside its turn.
STALE_BUSY_HEAD_SECONDS = 6 * 3600
#: How long a tick watches a head launched with its prompt for an exit before reporting it raised.
LAUNCH_CONFIRM_SECONDS = 10.0
LAUNCH_CONFIRM_POLL_SECONDS = 0.2
#: How long the tick waits for a retired head's supervisor to release its socket.
IDLE_STOP_SUPERVISOR_EXIT_SECONDS = 10.0
#: The launch identity a supervised head writes beside its socket: the substrate's `PID_FILE_NAME`,
#: which this driver may not import.
HEAD_PID_FILE_NAME = "head.pid"


@dataclass(frozen=True)
class _StandingPromptTransport:
    """Deliver a standing skill through the supervised backend, without a `before_send` hook."""

    before_send: Callable[[], Any] | None = None


_STANDING_PROMPT_TRANSPORT = _StandingPromptTransport()


def _fail_closed(
    agent: str, state: AgentState, event: str, reports: _TickReports, refusal: NoSupervisedHead
) -> int:
    """Record the refusal and return nonzero, leaving every head, report and standing record as found."""
    reports.hold_still = True
    state.log_run(event, action=NO_SUPERVISED_HEAD, result="error", error=refusal.reason)
    print(f"dispatch[{agent}]: no supervised head to raise — {refusal.reason}", file=sys.stderr)
    return REFUSED_EXIT


def _retire_idle_head(
    agent: str, runtime: Any, prior: dict | None, state: AgentState, event: str, reports: _TickReports
) -> None:
    """Retire the recorded head only when it is positively idle for `IDLE_HEAD_GRACE_SECONDS`.

    `stop_if_quiescent` guards against a turn that starts meanwhile. An unreadable, busy or refused
    head is left alone; a retired head's steward report is closed.
    """
    if not prior:
        return
    try:
        run = HeadRun.from_json(prior)
        seen = runtime.observe(run)
    except Exception as exc:  # noqa: BLE001 - an unreadable head is the bring-up's to refuse
        print(f"dispatch[{agent}]: could not observe the recorded head ({type(exc).__name__}: {exc})")
        return
    if not seen.ok or seen.busy is not False or not seen.last_output_at:
        return
    idle = datetime.now(UTC).timestamp() - float(seen.last_output_at)
    if idle < IDLE_HEAD_GRACE_SECONDS:
        return
    stopped = runtime.stop_if_quiescent(
        run,
        StopInitiator(actor=HANDOVER_INITIATOR, reason=IDLE_HEAD_REASON),
        expected_activity_epoch=seen.epoch,
        head_process_alive=True,
    )
    if not stopped.ok:
        print(
            f"dispatch[{agent}]: the idle head {run.run_id} was not stopped ({stopped.reason or stopped.status})"
        )
        return
    _forget_stopped_head(runtime, run)
    state.log_run(event, action=SUPERVISED_IDLE_STOP, reference=run.run_id, idle_seconds=int(idle))
    print(f"dispatch[{agent}]: retired the idle head {run.run_id} after {int(idle)}s")
    _move_report(
        state,
        event,
        _active_reference(state),
        target="done",
        reason="the head that was writing this report finished its turn and was retired idle, "
        "so the report was closed by the tick that raised its successor.",
        action="owner-report-release",
        report_board=reports.report_board,
    )


def _forget_stopped_head(runtime: Any, run: HeadRun) -> None:
    """Clear what a confirmed-stopped head leaves, so the bring-up can reuse its run id and directory."""
    # The stop left this runtime holding the head's admission closed.
    runtime.forget_head(run.run_id)
    # The supervisor unlinks its socket only after the head's exit; the bring-up must not probe the
    # old one.
    socket = Path(run.handle) if run.handle else None
    deadline = time.monotonic() + IDLE_STOP_SUPERVISOR_EXIT_SECONDS
    while socket is not None and socket.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    # A launch is confirmed by an identity record naming the run id, so the dead head's record would
    # confirm the new head before it wrote its own.
    for record in (
        socket.parent / HEAD_PID_FILE_NAME if socket is not None else None,
        Path(run.pid_file) if run.pid_file else None,
    ):
        if record is not None:
            for path in (record, Path(f"{record}.leaf")):
                path.unlink(missing_ok=True)


def _retire_refused_head(
    agent: str, registry: Any, state: AgentState, event: str, reports: _TickReports
) -> None:
    """Retire a provider-refused head and mark its resource red before a replacement is resolved.

    Red lasts until the provider's reset or a bounded backoff. A refusal whose reset has passed
    records nothing, and the resource's own probe decides. Unreadable evidence changes nothing.
    """
    from ummanu.dispatch.provider_failure import provider_failure_for_persisted_run

    try:
        prior = state.load_head_run()
        if not prior:
            return
        reading = provider_failure_for_persisted_run(prior, local_pty_root=_installation_data_dir() / "heads")
    except Exception:  # noqa: BLE001 - an unreadable prior head is no verdict
        return
    if reading.get("state") != "failed":
        return
    error = reading.get("error") if isinstance(reading.get("error"), dict) else {}
    kind = str(error.get("kind") or "")
    summary = " ".join(str(error.get("summary") or kind or "provider error").split())[:200]
    resource = str(reading.get("resource") or "")
    now = time.time()
    refused_at, reset_at = float(error.get("at") or 0.0), float(error.get("reset_at") or 0.0)
    passed = reset_passed(reset_at, now, at=refused_at)
    until = failure_until(kind, reset_at, now, at=refused_at)
    hold = f"its reset {until_text(reset_at)} has passed" if passed else f"red until {until_text(until)}"
    if resource and not passed:
        try:
            _head_health(registry).record(
                resource,
                failure_status(kind),
                f"provider error in a turn of {agent} head {reading.get('head') or ''}: {summary}",
                now=now,
                until=until,
            )
        except Exception as exc:  # noqa: BLE001 - the stop below does not depend on it
            print(f"dispatch[{agent}]: could not record {resource} red ({type(exc).__name__}: {exc})")
    runtime = _local_pty_runtime()
    try:
        run = HeadRun.from_json(prior)
        stopped = runtime.stop(run, StopInitiator(actor=HANDOVER_INITIATOR, reason=PROVIDER_FAILURE_REASON))
    except Exception as exc:  # noqa: BLE001 - an unstoppable head is the bring-up's to refuse
        print(f"dispatch[{agent}]: could not stop the refused head ({type(exc).__name__}: {exc})")
        return
    if not stopped.ok:
        print(
            f"dispatch[{agent}]: the refused head {run.run_id} was not stopped ({stopped.reason or stopped.status})"
        )
        return
    _forget_stopped_head(runtime, run)
    state.log_run(
        event,
        action=SUPERVISED_PROVIDER_FAILURE,
        reference=run.run_id,
        error=f"{resource or '(unnamed resource)'} refused the turn: {summary}; {hold}",
    )
    print(f"dispatch[{agent}]: {resource} refused head {run.run_id} ({summary}); {hold}")
    _move_report(
        state,
        event,
        _active_reference(state),
        target="done",
        reason=f"the head writing this report was refused by its provider ({resource}: {summary}), so it "
        "was retired and the role was raised on the next head of its chain.",
        action="owner-report-release",
        report_board=reports.report_board,
    )


def _launch_death(runtime: Any, run: HeadRun) -> str | None:
    """Why a head launched with its prompt is not alive after `LAUNCH_CONFIRM_SECONDS`, or None.

    Output does not end the wait: a failing launch prints its error before it exits.
    """
    deadline = time.monotonic() + LAUNCH_CONFIRM_SECONDS
    while True:
        seen = runtime.observe(run)
        if seen.status == HEAD_GONE:
            return f"the head {run.run_id} exited at launch ({seen.reason}: {seen.evidence})"
        if time.monotonic() >= deadline:
            return (
                None
                if seen.ok
                else f"the head {run.run_id} could not be observed after launch ({seen.reason})"
            )
        time.sleep(LAUNCH_CONFIRM_POLL_SECONDS)


def _head_launched_at(state: AgentState) -> float | None:
    """When this role's `head_run` record was written, or None without one."""
    try:
        return state.head_run_file.stat().st_mtime
    except FileNotFoundError:
        return None


def _supervised_bring_up(
    agent: str,
    ws: str,
    state: AgentState,
    event: str,
    cmd: DispatchCommand,
    *,
    reports: _TickReports | None = None,
) -> int:
    """Launch the supervised head with its skill and act on the backend's typed receipt.

    The start reuses the recorded run id, so a still working head answers `HEAD_BUSY` before a second
    one is spawned.
    """
    reports = _TickReports(agent, state, event) if reports is None else reports
    try:
        _ensure_head_ready(ws, cmd, role=agent)
    except CodexPreflightError as exc:
        reports.preflight_failed(cmd, exc)
        raise
    runtime = _local_pty_runtime()
    prior = state.load_head_run()
    _retire_idle_head(agent, runtime, prior, state, event, reports)
    spec = HeadSpec.from_profile(str(cmd.profile or agent), dict(cmd.head_profile or {}))
    # Run id and task binding must be the same every tick: the head's launch-identity record is
    # compared against them. The steward's report card therefore travels in the prompt.
    task_ref = TaskRef.standing(agent)
    run_id = str((prior or {}).get("run_id") or "") or new_run_id()
    run = _standing_memory_run(agent, spec, ws, run_id)
    # An adapter that takes its prompt on the command line is launched with it. One that starts with an
    # empty composer gets it as a pointer, and the transport makes that pointer a submitted prompt
    # confirmed by a turn starting.
    pointer = NudgePointer.line(_codex_skill_prompt(cmd.skill)) if cmd.prompt_after_start else None
    receipt = runtime.start(
        spec,
        ws,
        task_ref,
        command=f"/bin/sh -c {shlex.quote(_memory_heartbeat(run, _memory_bound_launch(agent, run, cmd.launch)))}",
        title=f"triggered-agent:{agent}",
        pointer=pointer,
        transport=_STANDING_PROMPT_TRANSPORT if pointer is not None else None,
        run_id=run_id,
        role=agent,
        run=run,
        subject=f"{agent}-dispatch",
    )
    if receipt.status == HEAD_BUSY:
        # The refusal comes before anything is spawned or sent. This tick's own report card is closed,
        # because no head will write it; the working head and its report stay untouched.
        refusal = str((receipt.evidence or {}).get("refusal") or "busy")
        launched = _head_launched_at(state)
        stale = launched is None or time.time() - launched > STALE_BUSY_HEAD_SECONDS
        if stale:
            launch_text = (
                "unrecorded" if launched is None else datetime.fromtimestamp(launched, UTC).isoformat()
            )
            reports.busy_stale(
                cmd,
                f"the head of this role has been working since its launch longer than "
                f"{STALE_BUSY_HEAD_SECONDS // 3600}h, so this tick raised none and delivered nothing; the "
                f"head may be stuck mid-turn.\n\nrun: {run_id}\nlaunched: {launch_text}\n"
                f"refusal: {refusal}\n{receipt.reason}",
            )
        else:
            reports.undispatched(
                cmd,
                "the head of this role is still working, so this tick raised none and delivered "
                f"nothing.\n\nrefusal: {refusal}\n{receipt.reason}",
            )
        state.log_run(
            event, action="supervised-busy-skip", reference=cmd.card_ref, error=refusal, stale=stale
        )
        print(f"dispatch[{agent}]: head {run_id} is still up ({refusal}) — no dispatch")
        return 0
    if not receipt.ok:
        # `start` has already stopped a head whose prompt started no turn; one it could not confirm is
        # stopped once more here. If that is not confirmed either, the run stays recorded as
        # `stop_unconfirmed`, so the next tick reuses its run id and is refused busy instead of raising
        # a second head beside it.
        if receipt.status == HEAD_ALIVE and receipt.run is not None:
            stopped = runtime.stop(
                receipt.run,
                StopInitiator(actor=HANDOVER_INITIATOR, reason=FAILED_BRING_UP_REASON),
            )
            if not stopped.ok:
                state.save_head_run({**receipt.run.to_json(), "stop_unconfirmed": True})
                print(
                    f"dispatch[{agent}]: the head {receipt.run.run_id} this tick failed to point at "
                    f"its skill would not confirm it stopped ({stopped.reason or stopped.status}); "
                    "it stays recorded as this role's head"
                )
        failure = LocalPtyDispatchError(receipt.reason or receipt.status)
        reports.failed(cmd, failure)
        state.log_run(
            event,
            action="supervised-start-failed",
            result="error",
            reference=cmd.card_ref,
            error=receipt.reason or receipt.status,
        )
        raise failure
    live = receipt.run
    if pointer is None:
        died = _launch_death(runtime, live)
        if died is not None:
            failure = LocalPtyDispatchError(died)
            reports.failed(cmd, failure)
            state.log_run(
                event, action="supervised-start-failed", result="error", reference=cmd.card_ref, error=died
            )
            raise failure
    state.save_head_run(live.to_json())
    reports.taken(cmd, live.handle)
    state.log_run(event, action="supervised-started", reference=cmd.card_ref)
    print(f"dispatch[{agent}]: raised a supervised head {live.run_id} -> {cmd.skill}")
    return 0


def run(
    agent: str,
    variant: str | None = None,
    cleanup_only: bool = False,
    *,
    report_board: StewardReportBoard | None = None,
) -> int:
    """Run one tick under the run lock, with every report settled on exit by `_TickReports`.

    `variant` selects the prompt and the telemetry event. `cleanup_only` is accepted for systemd
    callers and returns 0 before any state exists: the supervisor reaps heads.
    """
    if cleanup_only:
        return 0
    if agent == "steward" and report_board is None:
        raise RuntimeError("steward report board must be supplied by the composition root")
    ws = _workspace(agent)
    state = AgentState(agent)
    event = variant or "dispatch"
    with state.lock(), _TickReports(agent, state, event, report_board=report_board) as reports:
        try:
            return _tick(agent, variant, ws, state, event, reports)
        except LocalPtyDispatchError:
            raise  # recorded where it was raised
        except Exception as exc:
            reason = scrub_secrets(f"{type(exc).__name__}: {exc}")
            state.log_run(event, action="supervised-start-failed", result="error", error=reason)
            raise


def _tick(
    agent: str,
    variant: str | None,
    ws: str,
    state: AgentState,
    event: str,
    reports: _TickReports,
) -> int:
    """Dispatch in contract order, under the run lock and the `reports` scope.

    Read the registry once, retire a provider-refused head, resolve or fail closed, fence on a recorded
    pane owner, and only then render the command, which creates the report card.
    """
    if _pipeline_paused():
        state.log_run(event, action="paused")
        print(f"dispatch[{agent}]: pipeline paused — no dispatch")
        return 0
    registry = _registry_snapshot()
    if registry.registry is not None:
        _retire_refused_head(agent, registry.registry, state, event, reports)
    try:
        resolution = _resolve_launch(agent, variant, registry)
    except NoSupervisedHead as refusal:
        return _fail_closed(agent, state, event, reports, refusal)
    if state.terminal_handle_file.exists():
        # The retired pane backend's record of this role's head. This driver can neither confirm that
        # pane gone nor delete the record, and must never leave a role with two live heads. Even an
        # empty or unreadable record fences.
        reports.hold_still = True
        reason = (
            "a pane is still recorded as this role's head (terminal_handle.json); "
            "remove it once that pane is confirmed gone"
        )
        state.log_run(event, action=SUPERVISED_OWNER_CONFLICT, result="error", error=reason)
        print(f"dispatch[{agent}]: raising no supervised head — {reason}", file=sys.stderr)
        return REFUSED_EXIT
    try:
        cmd = reports.command(variant, resolution)
    except NoSupervisedHead as refusal:
        return _fail_closed(agent, state, event, reports, refusal)
    return _supervised_bring_up(agent, ws, state, event, cmd, reports=reports)
