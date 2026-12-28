"""Workspace-local structured receipt for one broad check run.

Runs the command once with its output visible and writes a bounded artifact: the check set and its
digest, where it ran and what it imported, times, exit status, parsed verdict and counts, output tail.

A receipt is evidence about content: it names the git tree the worktree would commit to. An incomplete
run, a corrupt artifact, an unresolvable identity or other content is refused with its reason. Only the
module shape, launched by this wrapper, records an observed import; a shell command may `cd` first.

The machinery-owned attestation of an exact SHA is `dispatch.gate_receipt`, not this.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import re
import selectors
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from signal import NSIG, SIG_IGN, SIGHUP, SIGKILL, SIGTERM, getsignal, signal
from typing import IO, Any

from ummanu._fsutil import write_text_atomic
from ummanu.runtime.role_env import dispatcher_workspace_namespace

SCHEMA_VERSION = 1
# Marks a process inside the head sandbox; must equal `ummanu.runtime.redact.HEAD_SANDBOX_ENV` (this
# module stays in the cleanup journal's parser closure, which may not reach `ummanu.runtime.redact`).
HEAD_SANDBOX_ENV = "UMMANU_HEAD_SANDBOX"
RECEIPT_DIR_NAME = Path("state") / "checks"
#: In a dispatcher workspace the receipt is the pipeline's own output, kept in its owned namespace.
DISPATCHER_RECEIPT_DIR_NAME = Path("checks")
#: Bounds of the retained output tail.
TAIL_BYTES = 8192
TAIL_LINES = 120
MAX_COMMAND_CHARS = 4096
#: Bound parser state; runner summaries and verdict details fit within these limits.
_MAX_LINE_BYTES = 4096
#: The widest normal exit status a POSIX process can hand back.
_MAX_EXIT_STATUS = 255
_MAX_DETAIL_CHARS = 512
_READ_CHUNK = 65536
_GIT_TIMEOUT = 60
_TMPDIR_PROVENANCE_KEY = "TMPDIR"
_TMPDIR_PROVENANCE_MAX_BYTES = 2048

_STATUS_COMPLETE = "complete"
_STATUS_INCOMPLETE = "incomplete"
_VERDICT_PASSED = "passed"
_VERDICT_FAILED = "failed"
_VERDICT_UNKNOWN = "unknown"

_RAN_RE = re.compile(r"^Ran (\d+) tests? in ([0-9.]+)s$", re.MULTILINE)
_OK_RE = re.compile(r"^OK(?: \((?P<detail>[^)]*)\))?\s*$", re.MULTILINE)
_FAILED_RE = re.compile(r"^FAILED \((?P<detail>[^)]*)\)\s*$", re.MULTILINE)
_DETAIL_RE = re.compile(r"(?P<name>[a-z][a-z ]*)=(?P<count>\d+)")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


class BroadCheckError(Exception):
    """A refusal to produce or trust a receipt; the message names what failed closed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ContentIdentity:
    """The exact content of a checkout, as one git tree object id.

    Committing a dirty worktree unchanged moves HEAD but not the tree, so the receipt still matches.
    """

    tree_sha: str

    @property
    def resolved(self) -> bool:
        return bool(self.tree_sha)

    def as_dict(self) -> dict[str, str]:
        return {"tree_sha": self.tree_sha}

    def matches(self, other: ContentIdentity) -> bool:
        return self.resolved and other.resolved and self.as_dict() == other.as_dict()


#: Give the candidate import precedence, then record what the check process actually imported.
#
# The candidate's roots go to the front of `sys.path` before the first project import: the launching
# head's `PYTHONPATH` or an editable install of another checkout would otherwise bind the package, and
# the candidate's tests would run against foreign sources. The recorded import is what `importlib`
# returned; `import_roots` is only what the process was told to prefer.
_PROVENANCE_BOOTSTRAP = """\
import importlib, json, os, runpy, sys

_record, _module, _package, _roots = sys.argv[1:5]
sys.argv = [_module, *sys.argv[5:]]
_import_roots = [_entry for _entry in _roots.split(os.pathsep) if _entry]
for _entry in _import_roots:
    while _entry in sys.path:
        sys.path.remove(_entry)
sys.path[:0] = _import_roots
try:
    _project = importlib.import_module(_package)
    _imported = getattr(_project, "__file__", "") or ""
except Exception:
    _imported = ""
with open(_record, "w", encoding="utf-8") as _handle:
    json.dump(
        {
            "python": sys.executable,
            "environment_prefix": sys.prefix,
            "cwd": os.getcwd(),
            "imported_package": _package,
            "imported_project": _imported,
            "import_roots": _import_roots,
        },
        _handle,
    )
runpy.run_module(_module, run_name="__main__", alter_sys=True)
"""


def candidate_import_roots(root: Path) -> list[str]:
    """The paths a check process must prefer so that the project means this checkout, in order.

    The workspace root first, as `python -m` in the checkout has it, then `src/`: without it a src-layout
    project resolves from wherever else it is installed. Both are passed whether or not they exist.
    """
    resolved = Path(root).resolve()
    return [str(resolved), str(resolved / "src")]


_CHECK_SET_SCHEMA = 1
_SHAPE_MODULE = "module"
_SHAPE_SHELL = "shell"
_ORIGIN_CHECK_PROCESS = "check-process"
_ORIGIN_UNOBSERVABLE = "unobservable"
_UNOBSERVED_PROVENANCE = {
    "origin": _ORIGIN_UNOBSERVABLE,
    "python": "",
    "environment_prefix": "",
    "cwd": "",
    "imported_package": "",
    "imported_project": "",
    "inside_workspace": False,
    "import_roots": [],
}


@dataclass(frozen=True)
class CheckSpec:
    """One accepted shape of a broad check, and what its receipt may claim.

    ``module`` runs in a process that reports its own import provenance. ``shell`` accepts any command
    and attests no import, because it may change directory or environment first.
    """

    shape: str
    module: str = ""
    module_args: tuple[str, ...] = ()
    command: str = ""
    interpreter: str = sys.executable
    import_package: str = "ummanu"

    @classmethod
    def for_module(
        cls,
        module: str,
        args: Iterable[str] = (),
        *,
        interpreter: str = sys.executable,
        import_package: str = "ummanu",
    ) -> CheckSpec:
        module = module.strip()
        if not module or module.startswith("-"):
            raise BroadCheckError("empty_module", "a module check needs a module name")
        interpreter = interpreter.strip()
        import_package = import_package.strip()
        if not interpreter:
            raise BroadCheckError("empty_interpreter", "a module check needs an interpreter")
        if not import_package:
            raise BroadCheckError("empty_import_package", "a module check needs an import package")
        return cls(
            _SHAPE_MODULE,
            module,
            tuple(args),
            interpreter=interpreter,
            import_package=import_package,
        )

    @classmethod
    def for_shell(cls, command: str) -> CheckSpec:
        if not command.strip():
            raise BroadCheckError("empty_command", "a broad check needs a command")
        return cls(_SHAPE_SHELL, command=command)

    @property
    def check_set(self) -> dict[str, object]:
        """The canonical identity of this check: every route that keys or matches a receipt uses it.

        The arguments stay a list because `--module-arg 'one two'` and `--module-arg one
        --module-arg two` render the same command line.
        """
        if self.shape == _SHAPE_MODULE:
            return {
                "schema": _CHECK_SET_SCHEMA,
                "shape": _SHAPE_MODULE,
                "module": self.module,
                "args": list(self.module_args),
                "interpreter": self.interpreter,
                "import_package": self.import_package,
            }
        return {"schema": _CHECK_SET_SCHEMA, "shape": _SHAPE_SHELL, "command": self.command}

    @property
    def digest(self) -> str:
        return check_set_digest(self.check_set)

    @property
    def identity(self) -> str:
        """A human rendering for reports and logs. Never used to key or match a receipt."""
        if self.shape == _SHAPE_MODULE:
            return " ".join(["python", "-m", self.module, *self.module_args])
        return self.command

    @property
    def attests_provenance(self) -> bool:
        return self.shape == _SHAPE_MODULE

    def argv(self, record: Path | None, root: Path) -> list[str]:
        if self.shape == _SHAPE_MODULE:
            return [
                self.interpreter,
                "-c",
                _PROVENANCE_BOOTSTRAP,
                str(record),
                self.module,
                self.import_package,
                os.pathsep.join(candidate_import_roots(root)),
                *self.module_args,
            ]
        return ["bash", "-lc", self.command]

    def displayed_argv(self) -> list[str]:
        if self.shape == _SHAPE_MODULE:
            return [
                self.interpreter,
                "-c",
                "<provenance bootstrap>",
                "<provenance record>",
                self.module,
                self.import_package,
                "<candidate import roots>",
                *self.module_args,
            ]
        return ["bash", "-lc", self.command]


def as_spec(check: CheckSpec | str) -> CheckSpec:
    return check if isinstance(check, CheckSpec) else CheckSpec.for_shell(check)


def receipt_dir(root: Path) -> Path:
    """Where `root`'s receipts live: the dispatcher's namespace when it owns one, else `state/checks`.

    Writer and readers resolve it here; owned cleanup removes the dispatcher's with its namespace.
    """
    namespace = dispatcher_workspace_namespace(root)
    if namespace is not None:
        return namespace / DISPATCHER_RECEIPT_DIR_NAME
    return Path(root) / RECEIPT_DIR_NAME


def check_set_digest(check_set: Mapping[str, object]) -> str:
    """Digest of the canonical check set."""
    canonical = json.dumps(check_set, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8", "surrogateescape")).hexdigest()


def receipt_path(root: Path, check: CheckSpec | str) -> Path:
    return receipt_dir(root) / f"broad-{as_spec(check).digest[:16]}.json"


def _git(
    root: Path, args: list[str], env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            check=False,
            text=True,
            timeout=_GIT_TIMEOUT,
            env=None if env is None else {**os.environ, **env},
        )
    except (OSError, subprocess.SubprocessError):
        return None


def content_identity(root: Path) -> ContentIdentity:
    """The git tree the worktree would commit to: tracked paths as on disk plus untracked, non-ignored
    files. On a clean checkout this is ``HEAD^{tree}``; an unresolvable identity never matches anything.

    Built in a scratch copy of the index, so the real one is untouched and a tracked path that matches
    an ignore rule still counts.
    """
    located = _git(root, ["rev-parse", "--git-path", "index"])
    if located is None or located.returncode != 0:
        return ContentIdentity("")
    real_index = Path(root) / located.stdout.strip()
    with tempfile.TemporaryDirectory() as scratch_dir:
        scratch = Path(scratch_dir) / "index"
        try:
            if real_index.exists():
                # copy2 keeps the index metadata Git's racy-clean detection needs.
                shutil.copy2(real_index, scratch)
        except OSError:
            return ContentIdentity("")
        env = {"GIT_INDEX_FILE": str(scratch)}
        staged = _git(root, ["add", "-A"], env=env)
        if staged is None or staged.returncode != 0:
            return ContentIdentity("")
        written = _git(root, ["write-tree"], env=env)
    if written is None or written.returncode != 0:
        return ContentIdentity("")
    return ContentIdentity(written.stdout.strip())


def _read_provenance(record: Path | None, root: Path) -> dict[str, object]:
    """What the check process recorded about its own import; without a record, unobserved.

    Never filled in from the wrapper's environment: the check may import from somewhere else.
    """
    if record is None:
        return dict(_UNOBSERVED_PROVENANCE)
    try:
        payload = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return dict(_UNOBSERVED_PROVENANCE)
    if not isinstance(payload, Mapping):
        return dict(_UNOBSERVED_PROVENANCE)
    imported = str(payload.get("imported_project") or "")
    recorded_roots = payload.get("import_roots")
    if not isinstance(recorded_roots, list):
        recorded_roots = []
    inside = False
    if imported:
        try:
            inside = Path(imported).resolve().is_relative_to(Path(root).resolve())
        except (OSError, ValueError):
            inside = False
    return {
        "origin": _ORIGIN_CHECK_PROCESS,
        "python": str(payload.get("python") or ""),
        "environment_prefix": str(payload.get("environment_prefix") or ""),
        "cwd": str(payload.get("cwd") or ""),
        "imported_package": str(payload.get("imported_package") or ""),
        "imported_project": imported,
        "inside_workspace": inside,
        # What the process was told to prefer, for explaining a refusal. The evidence of where the import
        # landed is `imported_project`, the path `candidate_import_refusal()` checks.
        "import_roots": [str(entry) for entry in recorded_roots],
    }


class _BoundedTail:
    """Keep the last bytes of a stream without keeping the stream."""

    def __init__(self, limit: int = TAIL_BYTES) -> None:
        self._limit = limit
        self._buffer = bytearray()
        self.truncated = False
        self.total_bytes = 0
        self.total_lines = 0

    def feed(self, chunk: bytes) -> None:
        self.total_bytes += len(chunk)
        self.total_lines += chunk.count(b"\n")
        self._buffer.extend(chunk)
        if len(self._buffer) > self._limit:
            del self._buffer[: len(self._buffer) - self._limit]
            self.truncated = True

    def text(self) -> str:
        body = bytes(self._buffer).decode("utf-8", "replace")
        lines = body.splitlines()
        if self.truncated and lines:
            # The first retained line is probably cut; quoted in a report it would read as a real one.
            lines = lines[1:]
        if len(lines) > TAIL_LINES:
            lines = lines[-TAIL_LINES:]
            self.truncated = True
        return "\n".join(lines)


class _SummaryScanner:
    """Read the runner's verdict off the stream as it goes by, in constant memory.

    The bounded tail cannot supply it: output printed after the summary can push the summary out.
    """

    def __init__(self) -> None:
        self._carry = bytearray()
        self._dropping = False
        self._tests: int | None = None
        self._runner_duration: float | None = None
        self._summary = ""
        self._detail = ""

    def feed(self, chunk: bytes) -> None:
        start = 0
        while True:
            end = chunk.find(b"\n", start)
            if end < 0:
                break
            self._complete(chunk[start:end])
            start = end + 1
        rest = chunk[start:]
        if rest:
            if len(self._carry) + len(rest) > _MAX_LINE_BYTES:
                # No runner summary is this long: drop the line and resynchronise at the next newline.
                self._carry.clear()
                self._dropping = True
            else:
                self._carry.extend(rest)

    def _complete(self, line: bytes) -> None:
        if self._dropping:
            self._dropping = False
            self._carry.clear()
            return
        if self._carry:
            line = bytes(self._carry) + line
            self._carry.clear()
        if len(line) > _MAX_LINE_BYTES:
            return
        self._line(line.decode("utf-8", "replace").rstrip("\r"))

    def _line(self, text: str) -> None:
        ran = _RAN_RE.match(text)
        if ran is not None:
            self._tests = int(ran.group(1))
            self._runner_duration = float(ran.group(2))
            return
        failed = _FAILED_RE.match(text)
        if failed is not None:
            self._summary, self._detail = "FAILED", failed.group("detail")[:_MAX_DETAIL_CHARS]
            return
        ok = _OK_RE.match(text)
        if ok is not None:
            self._summary = "OK"
            self._detail = (ok.group("detail") or "")[:_MAX_DETAIL_CHARS]

    def finish(self) -> dict[str, object]:
        if self._carry and not self._dropping:
            self._line(bytes(self._carry).decode("utf-8", "replace").rstrip("\r"))
        self._carry.clear()
        parsed: dict[str, object] = {}
        if self._tests is not None:
            parsed["tests"] = self._tests
        if self._runner_duration is not None:
            parsed["runner_duration_seconds"] = self._runner_duration
        if self._summary:
            parsed["summary"] = self._summary
        for match in _DETAIL_RE.finditer(self._detail):
            parsed[match.group("name").strip().replace(" ", "_")] = int(match.group("count"))
        return parsed


def parse_unittest_summary(text: str) -> dict[str, object]:
    """Parse the runner's own verdict where it prints one; its absence is not failure."""
    scanner = _SummaryScanner()
    scanner.feed(text.encode("utf-8", "surrogateescape"))
    return scanner.finish()


def _receipt_digest(payload: Mapping[str, object]) -> str:
    body = {key: value for key, value in payload.items() if key != "receipt_digest"}
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _tmpdir_provenance(environment: Mapping[str, object]) -> dict[str, str]:
    """The only environment value a broad receipt attests."""
    value = environment.get(_TMPDIR_PROVENANCE_KEY, "")
    if (
        not isinstance(value, str)
        or "\x00" in value
        or len(value.encode("utf-8", "surrogateescape")) > _TMPDIR_PROVENANCE_MAX_BYTES
    ):
        raise BroadCheckError("invalid_tmpdir", "TMPDIR must be a bounded string value")
    return {_TMPDIR_PROVENANCE_KEY: value}


def _valid_tmpdir_provenance(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != {_TMPDIR_PROVENANCE_KEY}:
        return False
    tmpdir = value[_TMPDIR_PROVENANCE_KEY]
    return (
        isinstance(tmpdir, str)
        and "\x00" not in tmpdir
        and len(tmpdir.encode("utf-8", "surrogateescape")) <= _TMPDIR_PROVENANCE_MAX_BYTES
    )


def _assert_ignored(root: Path, path: Path) -> None:
    """Refuse to write a receipt anywhere git would offer to commit it."""
    inside = _git(root, ["rev-parse", "--is-inside-work-tree"])
    if inside is None or inside.returncode != 0 or inside.stdout.strip() != "true":
        return
    ignored = _git(root, ["check-ignore", "-q", str(path)])
    if ignored is None or ignored.returncode != 0:
        raise BroadCheckError(
            "receipt_not_ignored",
            f"{path} is not git-ignored; a broad-check receipt must never be committable",
        )


def run_broad_check(
    check: CheckSpec | str,
    *,
    root: Path,
    stream: IO[str] | None = None,
    env: Mapping[str, str] | None = None,
    timeout_seconds: float | None = None,
    record_receipt: bool = True,
) -> tuple[int, dict[str, object]]:
    """Run one broad check, keep its combined output visible, and write its receipt.

    Returns the process's own exit status with the observation. `record_receipt=False`, used by a
    selector, keeps the observation in memory and touches no receipt path.
    """
    spec = as_spec(check)
    if len(json.dumps(spec.check_set)) > MAX_COMMAND_CHARS:
        raise BroadCheckError("command_too_long", f"command exceeds {MAX_COMMAND_CHARS} characters")
    root = Path(root)
    if not root.is_dir():
        raise BroadCheckError("missing_root", f"{root} is not a directory")
    target = receipt_path(root, spec) if record_receipt else None
    if target is not None:
        _assert_ignored(root, target)
    environment = dict(os.environ if env is None else env)
    if spec.attests_provenance:
        environment = _normalize_pythonpath_for_child(environment)
    sink = sys.stderr if stream is None else stream

    # A head's workspace TMPDIR can exceed the Unix socket path limit, so the child gets a short private
    # one owned by this invocation.
    with tempfile.TemporaryDirectory(prefix="u", dir=_scratch_parent()) as scratch:
        environment["TMPDIR"] = scratch
        # Outside the workspace, whose content the receipt names.
        record = Path(scratch) / "provenance.json" if spec.attests_provenance else None
        environment.pop("UMMANU_TEST_TIMING_RECORD", None)
        if record is not None:
            environment["UMMANU_TEST_TIMING_RECORD"] = str(record.with_name("timing.json"))
        with _termination_raises():
            return _run_and_record(
                spec,
                root=root,
                target=target,
                record=record,
                environment=environment,
                sink=sink,
                timeout_seconds=timeout_seconds,
            )


def _scratch_parent() -> str:
    """The directory the per-invocation scratch is made in: `/tmp` except inside the head sandbox.

    The sandbox refuses `/tmp` and allows only the launcher's private TMPDIR, which is short enough for
    Unix socket paths. A sandboxed process without TMPDIR keeps `/tmp` and fails plainly rather than
    drift into the workspace.
    """
    if os.environ.get(HEAD_SANDBOX_ENV) == "1":
        return os.environ.get("TMPDIR") or "/tmp"
    return "/tmp"


def _normalize_pythonpath_for_child(environment: dict[str, str]) -> dict[str, str]:
    """Make relative ``PYTHONPATH`` entries absolute against the wrapper's cwd, keeping their order.

    Python resolves an entry such as ``src`` when the child starts, so a test that changes directory
    into a fixture would import the fixture's ``src/``. An empty entry means the startup cwd.
    """
    pythonpath = environment.get("PYTHONPATH")
    if pythonpath is None:
        return environment
    launch_cwd = Path.cwd()
    normalized: list[str] = []
    for entry in pythonpath.split(os.pathsep):
        path = Path(entry) if entry else launch_cwd
        normalized.append(str(path if path.is_absolute() else launch_cwd / path))
    environment["PYTHONPATH"] = os.pathsep.join(normalized)
    return environment


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    """Kill the check and whatever it left in its process group; call before the check is reaped."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, SIGKILL)


@contextlib.contextmanager
def _termination_raises() -> Iterator[None]:
    """Turn SIGTERM and SIGHUP into `SystemExit` for the block.

    The check runs in its own session, so a signal to the runner or to its group reaches the runner alone,
    which then has to end the check itself. Only the main thread can receive signals this way.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def terminate(number: int, _frame: object) -> None:
        raise SystemExit(128 + number)

    previous = {number: getsignal(number) for number in (SIGTERM, SIGHUP)}
    try:
        for number, handler in previous.items():
            # An ignored signal stays ignored, as under `nohup`.
            if handler is not SIG_IGN:
                signal(number, terminate)
        yield
    finally:
        for number, handler in previous.items():
            signal(number, handler)


def _run_and_record(
    spec: CheckSpec,
    *,
    root: Path,
    target: Path | None,
    record: Path | None,
    environment: dict[str, str],
    sink: IO[str],
    timeout_seconds: float | None,
) -> tuple[int, dict[str, object]]:
    identity = content_identity(root)
    started_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    started = time.monotonic()
    tail = _BoundedTail()
    scanner = _SummaryScanner()
    incomplete_reason = ""
    environment_provenance = _tmpdir_provenance(environment)
    # One pipe preserves stdout/stderr ordering in the diagnostic tail.
    try:
        process = subprocess.Popen(
            spec.argv(record, root),
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=environment,
            start_new_session=True,
        )
    except OSError as exc:
        if spec.shape == _SHAPE_MODULE:
            raise BroadCheckError(
                "interpreter_start_failed",
                f"could not start configured interpreter {spec.interpreter!r}: {exc}",
            ) from exc
        raise BroadCheckError("check_start_failed", f"could not start broad check: {exc}") from exc
    try:
        assert process.stdout is not None
        deadline = None if not timeout_seconds else started + float(timeout_seconds)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    # The wait itself carries the ceiling: a silent hang triggers no read.
                    incomplete_reason = f"timed out after {timeout_seconds}s"
                    _kill_group(process)
                    break
                if not selector.select(timeout=remaining if remaining is not None else 1.0):
                    continue
                chunk = process.stdout.read1(_READ_CHUNK)
                if not chunk:
                    break
                tail.feed(chunk)
                scanner.feed(chunk)
                sink.write(chunk.decode("utf-8", "replace"))
                sink.flush()
        exit_code = process.wait()
    except BaseException as exc:  # a killed or interrupted runner still owes a receipt
        _kill_group(process)
        exit_code = process.wait()
        incomplete_reason = incomplete_reason or f"runner interrupted: {type(exc).__name__}"
        if target is not None:
            _write_receipt(
                target,
                _build_payload(
                    spec=spec,
                    root=root,
                    identity=identity,
                    provenance=_read_provenance(record, root),
                    environment_provenance=environment_provenance,
                    started_at=started_at,
                    duration=time.monotonic() - started,
                    exit_code=exit_code,
                    tail=tail,
                    parsed=_with_timing(scanner.finish(), record, incomplete=True),
                    incomplete_reason=incomplete_reason,
                ),
            )
        raise
    finally:
        if process.stdout is not None:
            process.stdout.close()

    duration = time.monotonic() - started
    if exit_code < 0 and not incomplete_reason:
        incomplete_reason = f"killed by signal {-exit_code}"
    # An edit made and undone while the check ran is not visible to this comparison.
    if (
        target is not None
        and not incomplete_reason
        and identity.resolved
        and not identity.matches(content_identity(root))
    ):
        incomplete_reason = "content changed while the check ran"
    payload = _build_payload(
        spec=spec,
        root=root,
        identity=identity,
        provenance=_read_provenance(record, root),
        environment_provenance=environment_provenance,
        started_at=started_at,
        duration=duration,
        exit_code=exit_code,
        tail=tail,
        parsed=_with_timing(scanner.finish(), record, incomplete=bool(incomplete_reason)),
        incomplete_reason=incomplete_reason,
    )
    if target is not None:
        _write_receipt(target, payload)
    return exit_code, payload


def _with_timing(parsed: dict[str, object], record: Path | None, *, incomplete: bool) -> dict[str, object]:
    from ummanu.projects.test_timing import valid_observation

    observation: dict[str, object] = {"status": "unavailable", "tests": [], "modules": {}}
    if record is not None:
        try:
            data = json.loads(record.with_name("timing.json").read_text(encoding="utf-8"))
            if valid_observation(data):
                observation = data
        except (OSError, ValueError):
            pass
    if incomplete:
        observation["status"] = "incomplete"
    return {**parsed, "timing": observation}


def _build_payload(
    *,
    spec: CheckSpec,
    root: Path,
    identity: ContentIdentity,
    provenance: dict[str, object],
    environment_provenance: dict[str, str],
    started_at: str,
    duration: float,
    exit_code: int,
    tail: _BoundedTail,
    parsed: dict[str, object],
    incomplete_reason: str,
) -> dict[str, object]:
    tail_text = tail.text()
    # The writer records the same model a reader reconstructs, so the two cannot disagree.
    result = RunResult.observe(exit_code, incomplete_reason)
    if result is None:
        raise BroadCheckError(
            "unrepresentable_result",
            f"the check returned {exit_code!r}, which is not a result this wrapper can record",
        )
    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "command": spec.identity,
        "command_shape": spec.shape,
        "check_set": spec.check_set,
        "argv": spec.displayed_argv(),
        "command_or_check_set_digest": spec.digest,
        "cwd": str(Path(root).resolve()),
        "project_provenance": provenance,
        "environment_provenance": environment_provenance,
        "content_identity": identity.as_dict(),
        "started_at": started_at,
        "ended_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "duration_seconds": round(max(duration, 0.0), 3),
        **result.as_fields(),
        "parsed": parsed,
        "output_bytes": tail.total_bytes,
        "output_lines": tail.total_lines,
        "tail_truncated": tail.truncated,
        "tail": tail_text,
    }
    payload["receipt_digest"] = _receipt_digest(payload)
    return payload


def _write_receipt(path: Path, payload: Mapping[str, object]) -> None:
    """Publish the artifact atomically, so a reader never observes a half-written receipt."""
    body = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    try:
        write_text_atomic(path, body)
    except RuntimeError as exc:
        raise BroadCheckError("receipt_unwritable", str(exc)) from None


@dataclass(frozen=True)
class RunResult:
    """The one model of what a check process did; every recorded result field derives from it.

    Two facts define it: the raw ``Popen.returncode`` and the runner's reason for calling the run
    unfinished. Its domain is a status of 0..255 or a negated signal this platform defines.
    """

    exit_code: int
    incomplete_reason: str

    @classmethod
    def observe(cls, exit_code: object, incomplete_reason: object) -> RunResult | None:
        """Build the model from a raw process result, or None for one no run could produce."""
        if not isinstance(exit_code, int) or isinstance(exit_code, bool):
            return None
        if not isinstance(incomplete_reason, str):
            return None
        if exit_code < 0:
            if not (1 <= -exit_code < NSIG):
                return None
            # A signalled run is unfinished by construction; the signal is the default reason.
            reason = incomplete_reason.strip() or f"killed by signal {-exit_code}"
        else:
            if exit_code > _MAX_EXIT_STATUS:
                return None
            reason = incomplete_reason.strip()
        return cls(exit_code, reason)

    @property
    def signal(self) -> int:
        return -self.exit_code if self.exit_code < 0 else 0

    @property
    def status(self) -> str:
        return _STATUS_INCOMPLETE if self.incomplete_reason else _STATUS_COMPLETE

    @property
    def verdict(self) -> str:
        if self.status == _STATUS_INCOMPLETE:
            return _VERDICT_UNKNOWN
        return _VERDICT_PASSED if self.exit_code == 0 else _VERDICT_FAILED

    @property
    def shell_status(self) -> int:
        """The status this result gives a caller: `128+N` for a signal, otherwise its own."""
        return self.exit_code if self.exit_code >= 0 else 128 - self.exit_code

    def as_fields(self) -> dict[str, object]:
        return {
            "exit_code": self.exit_code,
            "signal": self.signal,
            "status": self.status,
            "incomplete_reason": self.incomplete_reason,
            "verdict": self.verdict,
        }

    @classmethod
    def restore(cls, payload: Mapping[str, object]) -> RunResult | None:
        """Reconstruct the model from stored fields, or None when any of them disagrees with it."""
        result = cls.observe(payload.get("exit_code"), payload.get("incomplete_reason"))
        if result is None:
            return None
        fields = result.as_fields()
        if any(payload.get(key) != value for key, value in fields.items()):
            return None
        return result


def recorded_result(receipt: Mapping[str, object]) -> RunResult | None:
    """The model behind an already loaded receipt; readers take their answers from here."""
    return RunResult.restore(receipt)


def result_refusal(payload: Mapping[str, object]) -> str:
    """Why this receipt's recorded result could not have been written by a run, or ``""``.

    The digest proves only that the payload was not edited later, not that its fields describe a
    possible run.
    """
    result = RunResult.observe(payload.get("exit_code"), payload.get("incomplete_reason"))
    if result is None:
        return (
            f"exit code {payload.get('exit_code')!r} with reason "
            f"{payload.get('incomplete_reason')!r} is not a result this wrapper can record"
        )
    disagreements = [
        f"{key}={payload.get(key)!r} (a run would record {value!r})"
        for key, value in result.as_fields().items()
        if payload.get(key) != value
    ]
    if disagreements:
        return "the stored result disagrees with itself: " + ", ".join(disagreements)
    return ""


def load_receipt(path: Path) -> dict[str, object] | None:
    """The receipt at `path`, or None when it is unreadable, undigestible, incomplete or inconsistent.

    `usable_receipt` goes through here first, so a corrupt artifact never authorizes anything.
    """
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return intact_receipt(payload)


def intact_receipt(payload: object) -> dict[str, object] | None:
    """The payload when it is a complete workspace artifact with its original digest, else None."""
    if not isinstance(payload, dict):
        return None
    digest = payload.get("receipt_digest")
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        return None
    if digest != _receipt_digest(payload):
        return None
    if payload.get("schema_version") != SCHEMA_VERSION:
        return None
    required = (
        "command",
        "command_shape",
        "check_set",
        "command_or_check_set_digest",
        "cwd",
        "project_provenance",
        "content_identity",
        "started_at",
        "ended_at",
        "duration_seconds",
        "exit_code",
        "signal",
        "status",
        "incomplete_reason",
        "verdict",
        "parsed",
        "tail",
    )
    if any(key not in payload for key in required):
        return None
    # Every run writes every field the result invariants use, so a missing one is a refusal.
    if RunResult.restore(payload) is None:
        return None
    check_set = payload.get("check_set")
    if not isinstance(check_set, Mapping) or check_set.get("schema") != _CHECK_SET_SCHEMA:
        return None
    # Recompute the digest from the stored check set instead of trusting the file name.
    if check_set_digest(check_set) != payload.get("command_or_check_set_digest"):
        return None
    if "environment_provenance" in payload and not _valid_tmpdir_provenance(
        payload["environment_provenance"]
    ):
        return None
    return payload


@dataclass(frozen=True)
class ReceiptLookup:
    """Whether an existing receipt may stand in for running the broad check again.

    Built only by :func:`usable_receipt`; :meth:`authorized` is the one answer to "may I skip the run?".
    """

    usable: bool
    reason: str
    receipt: dict[str, object] | None
    path: Path

    def authorized(self) -> dict[str, object] | None:
        """The receipt that may replace a run, or None."""
        return self.receipt if self.usable else None

    def authorized_result(self) -> RunResult | None:
        """The result an authorized receipt recorded, for a caller that owes an exit status."""
        receipt = self.authorized()
        return None if receipt is None else recorded_result(receipt)

    def as_dict(self) -> dict[str, object]:
        return {
            "usable": self.usable,
            "reason": self.reason,
            "path": str(self.path),
            "receipt": self.receipt,
        }


def candidate_import_refusal(receipt: Mapping[str, object], root: Path, *, expected_package: str = "") -> str:
    """The candidate-trust boundary: why this receipt's import may not be trusted, or ``""``.

    Only an observed import that resolves inside this workspace, and not in its interpreter
    environment, proves the run was a run of this code.
    """
    provenance = receipt.get("project_provenance")
    if not isinstance(provenance, Mapping):
        return "the receipt records no import provenance"
    if provenance.get("origin") != _ORIGIN_CHECK_PROCESS:
        # A shell check may change directory or environment first, so nothing observed its import.
        return (
            "import provenance was not observed from the check process, so this receipt attests no checkout"
        )
    imported_package = str(provenance.get("imported_package") or "")
    if expected_package and imported_package != expected_package:
        return (
            f"the check process recorded package {imported_package or '(none)'!r}, not the "
            f"configured project package {expected_package!r}"
        )
    imported = str(provenance.get("imported_project") or "")
    if not imported:
        return "the check process imported no project, so it validated no checkout"
    try:
        resolved = Path(imported).resolve()
        resolved_root = Path(root).resolve()
        inside = resolved.is_relative_to(resolved_root)
    except (OSError, ValueError):
        return f"the imported project path could not be resolved: {imported}"
    if not inside:
        # Recomputed for this workspace instead of read from the receipt's own flag.
        return f"the check process imported {imported}, which is outside this candidate workspace"
    environment_prefix = provenance.get("environment_prefix")
    if not isinstance(environment_prefix, str) or not environment_prefix:
        return "the receipt records no interpreter environment provenance"
    try:
        resolved_prefix = Path(environment_prefix).resolve()
        imported_from_environment = resolved_prefix != resolved_root and resolved.is_relative_to(
            resolved_prefix
        )
    except (OSError, ValueError):
        imported_from_environment = False
    if imported_from_environment:
        return (
            f"the check process imported {imported} from its interpreter environment, not "
            "the candidate workspace"
        )
    return ""


def usable_receipt(root: Path, check: CheckSpec | str) -> ReceiptLookup:
    """Whether this check already ran on this checkout's current content.

    Usable means intact, finished, with the candidate's own import and the content on disk now. A red
    result is usable evidence too.
    """
    spec = as_spec(check)
    path = receipt_path(root, spec)
    receipt = load_receipt(path)
    if receipt is None:
        return ReceiptLookup(False, "no intact receipt for this check", None, path)
    if (
        receipt.get("command_or_check_set_digest") != spec.digest
        or receipt.get("check_set") != spec.check_set
    ):
        # The stored check set is compared too, so a vector that renders the same cannot answer for it.
        return ReceiptLookup(False, "receipt is for a different check", receipt, path)
    if receipt.get("status") != _STATUS_COMPLETE:
        reason = str(receipt.get("incomplete_reason") or "run did not finish")
        return ReceiptLookup(False, f"run did not finish: {reason}", receipt, path)
    refusal = receipt_provenance_refusal(receipt, root, spec)
    if refusal:
        return ReceiptLookup(False, refusal, receipt, path)
    recorded = receipt.get("content_identity")
    if not isinstance(recorded, Mapping):
        return ReceiptLookup(False, "receipt records no content identity", receipt, path)
    # A non-tree identity is unresolved and must never produce a false match.
    stored = ContentIdentity(str(recorded.get("tree_sha") or ""))
    current = content_identity(root)
    if not current.resolved:
        return ReceiptLookup(False, "this checkout has no resolvable content identity", receipt, path)
    if not stored.matches(current):
        return ReceiptLookup(False, "content changed since the receipt was written", receipt, path)
    return ReceiptLookup(True, "receipt describes this exact content", receipt, path)


def receipt_provenance_refusal(receipt: Mapping[str, object], root: Path, spec: CheckSpec) -> str:
    """Why the import or interpreter environment is refused, for full artifacts and admission evidence."""
    refusal = candidate_import_refusal(receipt, root, expected_package=spec.import_package)
    if refusal:
        return refusal
    provenance = receipt["project_provenance"]
    workspace = str(root.resolve())
    if (
        receipt.get("cwd") != workspace
        or provenance.get("cwd") != workspace
        or provenance.get("import_roots") != candidate_import_roots(root)
    ):
        return "receipt is for a different checkout/import roots"
    # Do not resolve symlinks: two venvs may link one system Python but hold different dependencies.
    interpreter = spec.interpreter
    if not Path(interpreter).is_absolute():
        interpreter = os.path.abspath(root / interpreter)
    if provenance.get("python") != interpreter:
        return "receipt interpreter provenance differs from the declared interpreter"
    prefix = Path(interpreter).parent.parent
    if (prefix / "pyvenv.cfg").is_file() and provenance.get("environment_prefix") != str(prefix):
        return "receipt interpreter environment differs from the declared environment"
    return ""


ADMISSION_MAX_BYTES = 16 * 1024
_TEXT_MAX_BYTES = 2048
_COUNT_KEYS = ("tests", "skipped", "failures", "errors", "expected_failures", "unexpected_successes")
_PROVENANCE_KEYS = (
    "origin",
    "python",
    "environment_prefix",
    "cwd",
    "imported_package",
    "imported_project",
    "import_roots",
)
_ADMISSION_LEGACY_KEYS = {
    "schema",
    "candidate_sha",
    "tree_sha",
    "path",
    "receipt_digest",
    "check_set",
    "command_or_check_set_digest",
    "cwd",
    "project_provenance",
    "status",
    "exit_code",
    "verdict",
    "counts",
    "summary",
    "snapshot_digest",
}
_ADMISSION_KEYS = _ADMISSION_LEGACY_KEYS | {"environment_provenance"}


def _admission_text(value: object, limit: int = _TEXT_MAX_BYTES) -> bool:
    return isinstance(value, str) and bool(value) and len(value.encode("utf-8", "surrogateescape")) <= limit


def _admission_summary(counts: dict[str, object]) -> str:
    return "complete/passed; exit=0" + "".join(
        f"; {key}={counts[key]}" for key in _COUNT_KEYS if key in counts
    )


def admission_snapshot(
    receipt: dict[str, object], *, candidate_sha: str, tree_sha: str, path: Path
) -> dict[str, object]:
    """Bounded, sealed evidence from an intact full artifact that completion_check authorized.

    `receipt_digest` names that artifact and `snapshot_digest` seals this record. Output, timings and
    other parsed fields stay out.
    """
    if intact_receipt(receipt) is None or not _valid_tmpdir_provenance(receipt.get("environment_provenance")):
        raise BroadCheckError("done_receipt_required", "full receipt has no valid TMPDIR provenance")
    parsed = receipt["parsed"] if isinstance(receipt["parsed"], dict) else {}
    counts = {key: parsed[key] for key in _COUNT_KEYS if key in parsed}
    provenance = receipt["project_provenance"]
    evidence = {
        "schema": "worker-admission-v1",
        "candidate_sha": candidate_sha,
        "tree_sha": tree_sha,
        "path": str(path),
        "receipt_digest": receipt["receipt_digest"],
        "check_set": receipt["check_set"],
        "command_or_check_set_digest": receipt["command_or_check_set_digest"],
        "cwd": receipt["cwd"],
        "project_provenance": {key: provenance.get(key) for key in _PROVENANCE_KEYS},
        "environment_provenance": receipt["environment_provenance"],
        "status": receipt["status"],
        "exit_code": receipt["exit_code"],
        "verdict": receipt["verdict"],
        "counts": counts,
        "summary": _admission_summary(counts),
    }
    evidence["snapshot_digest"] = check_set_digest(evidence)
    if admitted_check(evidence) is None:
        raise BroadCheckError(
            "done_receipt_required",
            "green admission snapshot is invalid or exceeds bounded field/16 KiB limits",
        )
    # Detached from the loaded artifact before it is written as immutable audit data.
    return copy.deepcopy(evidence)


def admitted_check(evidence: object) -> dict[str, object] | None:
    """The snapshot when it is valid, else None; it is not re-decided against the current config or tree."""
    if not isinstance(evidence, dict) or (
        set(evidence) != _ADMISSION_LEGACY_KEYS and set(evidence) != _ADMISSION_KEYS
    ):
        return None
    if (
        evidence["schema"] != "worker-admission-v1"
        or evidence["status"] != "complete"
        or type(evidence["exit_code"]) is not int
        or evidence["exit_code"] != 0
        or evidence["verdict"] != "passed"
    ):
        return None
    for key in (
        "candidate_sha",
        "tree_sha",
        "receipt_digest",
        "command_or_check_set_digest",
        "snapshot_digest",
    ):
        size = r"(?:[0-9a-f]{40}|[0-9a-f]{64})" if key in {"candidate_sha", "tree_sha"} else r"[0-9a-f]{64}"
        if not isinstance(evidence[key], str) or not re.fullmatch(size, evidence[key]):
            return None
    try:
        if not all(_admission_text(evidence[key]) for key in ("path", "cwd")):
            return None
        if not Path(evidence["path"]).is_absolute() or not Path(evidence["cwd"]).is_absolute():
            return None
        counts = evidence["counts"]
        if (
            not isinstance(counts, dict)
            or not set(counts) <= set(_COUNT_KEYS)
            or any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in counts.values())
        ):
            return None
        if not _admission_text(evidence["summary"], 512) or evidence["summary"] != _admission_summary(counts):
            return None
        if "environment_provenance" in evidence and not _valid_tmpdir_provenance(
            evidence["environment_provenance"]
        ):
            return None
        check = evidence["check_set"]
        if not isinstance(check, dict) or set(check) != {
            "schema",
            "shape",
            "module",
            "args",
            "interpreter",
            "import_package",
        }:
            return None
        args = check["args"]
        if (
            not isinstance(args, list)
            or len(args) > 64
            or any(
                not isinstance(arg, str) or len(arg.encode("utf-8", "surrogateescape")) > _TEXT_MAX_BYTES
                for arg in args
            )
            or not all(_admission_text(check[key]) for key in ("module", "interpreter", "import_package"))
        ):
            return None
        spec = CheckSpec.for_module(
            check["module"], args, interpreter=check["interpreter"], import_package=check["import_package"]
        )
        if check != spec.check_set or evidence["command_or_check_set_digest"] != spec.digest:
            return None
        provenance = evidence["project_provenance"]
        if not isinstance(provenance, dict) or set(provenance) != set(_PROVENANCE_KEYS):
            return None
        roots = provenance["import_roots"]
        if (
            not isinstance(roots, list)
            or len(roots) != 2
            or not all(_admission_text(root) for root in roots)
            or not all(_admission_text(provenance[key]) for key in _PROVENANCE_KEYS if key != "import_roots")
        ):
            return None
        canonical = json.dumps(evidence, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if len(canonical.encode("utf-8", "surrogateescape")) > ADMISSION_MAX_BYTES:
            return None
        if evidence["snapshot_digest"] != check_set_digest(
            {key: value for key, value in evidence.items() if key != "snapshot_digest"}
        ):
            return None
        if receipt_provenance_refusal(evidence, Path(evidence["cwd"]), spec):
            return None
    except (BroadCheckError, OSError, ValueError, UnicodeError):
        return None
    return evidence


def summarize(receipt: Mapping[str, Any]) -> str:
    """One-screen rendering for a report body."""
    parsed = receipt.get("parsed")
    counts = ""
    if isinstance(parsed, Mapping) and parsed:
        counts = ", ".join(f"{key}={value}" for key, value in sorted(parsed.items()) if key != "timing")
    identity = receipt.get("content_identity")
    tree = identity.get("tree_sha", "") if isinstance(identity, Mapping) else ""
    provenance = receipt.get("project_provenance")
    if isinstance(provenance, Mapping):
        imported = str(provenance.get("imported_project") or "")
        origin = str(provenance.get("origin") or "")
    else:
        imported, origin = "", ""
    if origin != _ORIGIN_CHECK_PROCESS:
        # `cwd` is where the check was launched, which a shell command may leave.
        imported = "(not observed; this check shape attests no import)"
    elif imported:
        inside = " (inside workspace)" if provenance.get("inside_workspace") else " (outside workspace)"
        imported += inside
    lines = [
        f"- command: {receipt.get('command', '')} [{receipt.get('command_shape', '')}]",
        f"- digest: {receipt.get('command_or_check_set_digest', '')}",
        f"- launched in: {receipt.get('cwd', '')}",
        f"- imported project: {imported or '(unresolved)'}",
        f"- tree_sha: {tree or '(unresolved)'}",
        f"- started_at: {receipt.get('started_at', '')} ({receipt.get('duration_seconds', 0)}s)",
        (
            f"- exit_code: {receipt.get('exit_code', '')} ({receipt.get('status', '')}"
            f"/{receipt.get('verdict', '')})"
        ),
    ]
    if counts:
        lines.append(f"- parsed: {counts}")
    from ummanu.projects.test_timing import summary

    timing = parsed.get("timing", {}) if isinstance(parsed, Mapping) else {}
    lines.append(summary(timing))
    return "\n".join(lines)
