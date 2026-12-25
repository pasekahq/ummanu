"""Whether a registered project's broad-check contract can attest that project.

The worker's resolution (``ummanu check broad``, in ``check_commands``) and the dispatcher's
preflight both ask `decide`, so the rules and refusal shapes live only here. It answers with one of
three named states, and every caller must branch on each by name:

* ``refused(shape)`` stops the card before it is issued: no workspace, no head, no round spent.
* ``undecidable(question)`` issues the card. The adapter schema resolves a relative interpreter
  against the candidate workspace, which does not exist at preflight; testing the registered
  checkout instead would judge another directory. The side that holds the tree answers it there.
* ``fit`` issues the card with the declared contract.

A project that gets cards must declare ``broad_check``. Its ``module`` is optional: without one the
caller names the suite, and only ``check broad`` or ``check show`` without ``--module`` refuses, as
``no_broad_check_module``. Nothing here judges a checkout by its layout: the receipt's import
provenance records what a run actually imported.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ummanu.config import ConfigError, load_config, validate

# Enumerated refusal shapes shared by both sides.
ADAPTER_UNAVAILABLE = "adapter_unavailable"
ADAPTER_INVALID = "adapter_invalid"
BROAD_CHECK_INCOMPLETE = "broad_check_incomplete"
# Its own shape, so a missing declaration is never diagnosed through a substituted contract.
BROAD_CHECK_NOT_DECLARED = "broad_check_not_declared"
INTERPRETER_UNAVAILABLE = "interpreter_unavailable"
CONTRACT_REFUSALS = (
    ADAPTER_UNAVAILABLE,
    ADAPTER_INVALID,
    BROAD_CHECK_INCOMPLETE,
    BROAD_CHECK_NOT_DECLARED,
    INTERPRETER_UNAVAILABLE,
)

# Enumerated answer states.
CONTRACT_FIT = "fit"
CONTRACT_REFUSED = "refused"
CONTRACT_UNDECIDABLE = "undecidable"
CONTRACT_STATES = (CONTRACT_FIT, CONTRACT_REFUSED, CONTRACT_UNDECIDABLE)

# Enumerated open questions: the registry cannot resolve this interpreter yet.
UNDECIDABLE_RELATIVE_INTERPRETER = "relative_interpreter"
# No registered project means no adapter contract to evaluate.
UNDECIDABLE_NO_REGISTERED_PROJECT = "no_registered_project"
# Lookup failure makes no claim about the project binding.
UNDECIDABLE_PROJECT_UNAVAILABLE = "project_unavailable"
UNDECIDABLE_QUESTIONS = (
    UNDECIDABLE_RELATIVE_INTERPRETER,
    UNDECIDABLE_NO_REGISTERED_PROJECT,
    UNDECIDABLE_PROJECT_UNAVAILABLE,
)

# CLI names for refusals; preflight preserves the existing missing-interpreter code.
WORKER_ERROR_CODES = {
    ADAPTER_UNAVAILABLE: "invalid_project_adapter",
    ADAPTER_INVALID: "invalid_project_adapter",
    BROAD_CHECK_INCOMPLETE: "invalid_project_adapter",
    BROAD_CHECK_NOT_DECLARED: "invalid_project_adapter",
    INTERPRETER_UNAVAILABLE: "interpreter_start_failed",
}


@dataclass(frozen=True)
class ModuleContract:
    """The module-check runtime and suite an adapter declares, or the CLI default for no project.

    An empty `module` is no refusal: the caller names the suite. `interpreter_declared` is routing
    metadata, false when the dispatcher or CLI chose the interpreter, and is not in the public source
    record. `reason` is set only on the default ``check_commands`` uses for an unregistered checkout.
    """

    interpreter: str
    import_package: str
    reason: str = ""
    module: str = ""
    args: tuple[str, ...] = ()
    interpreter_declared: bool = True
    local: dict[str, Any] | None = None
    collection_roots: tuple[str, ...] | None = None

    def as_dict(self) -> dict[str, str]:
        if self.reason:
            return {"source": "cli_default", "reason": self.reason}
        return {"source": "adapter"}


class ContractUnusable(Exception):
    """One registered project's broad-check contract, and why it cannot attest that project."""

    def __init__(self, shape: str, adapter: str, message: str) -> None:
        super().__init__(message)
        self.shape = shape
        self.adapter = adapter
        self.message = message

    @property
    def code(self) -> str:
        """The worker CLI's error code for this shape."""
        return WORKER_ERROR_CODES[self.shape]

    def evidence(self) -> dict[str, str]:
        """The adapter, the exact shape and the message, as an outcome carries them."""
        return {"shape": self.shape, "adapter": self.adapter, "detail": self.message}

    def detail(self) -> str:
        return f"{self.message} [broad-check contract refusal: {self.shape}]"


class ContractStateError(Exception):
    """A verdict reached a caller that cannot act on it."""


@dataclass(frozen=True)
class ContractVerdict:
    """The answer `decide` gives; build it only through the `as_*` constructors.

    Only a fit verdict carries `contract`. `declared_contract` keeps the validated metadata of an
    undecidable one, whose interpreter is still the adapter's relative spelling and is not runnable:
    the worker must ask again with its candidate workspace.
    """

    state: str
    adapter: str = ""
    contract: ModuleContract | None = None
    refusal: ContractUnusable | None = None
    question: str = ""
    detail: str = ""
    declared_contract: ModuleContract | None = None

    @classmethod
    def as_fit(cls, contract: ModuleContract, adapter: str) -> ContractVerdict:
        return cls(state=CONTRACT_FIT, adapter=adapter, contract=contract)

    @classmethod
    def as_refused(cls, shape: str, adapter: str, message: str) -> ContractVerdict:
        if shape not in CONTRACT_REFUSALS:
            raise ContractStateError(f"unknown refusal shape {shape!r}")
        return cls(
            state=CONTRACT_REFUSED,
            adapter=adapter,
            refusal=ContractUnusable(shape, adapter, message),
            detail=message,
        )

    @classmethod
    def as_undecidable(
        cls,
        question: str,
        adapter: str,
        detail: str,
        *,
        declared_contract: ModuleContract | None = None,
    ) -> ContractVerdict:
        if question not in UNDECIDABLE_QUESTIONS:
            raise ContractStateError(f"unknown open question {question!r}")
        return cls(
            state=CONTRACT_UNDECIDABLE,
            adapter=adapter,
            question=question,
            detail=detail,
            declared_contract=declared_contract,
        )

    @property
    def fit(self) -> bool:
        return self.state == CONTRACT_FIT

    @property
    def refused(self) -> bool:
        return self.state == CONTRACT_REFUSED

    @property
    def undecidable(self) -> bool:
        return self.state == CONTRACT_UNDECIDABLE

    def evidence(self) -> dict[str, str]:
        """This verdict as an outcome or a log carries it."""
        if self.refused and self.refusal is not None:
            return self.refusal.evidence()
        record = {"state": self.state, "adapter": self.adapter, "detail": self.detail}
        if self.undecidable:
            record["question"] = self.question
        return record


def decide(
    binding: dict[str, Any],
    *,
    instance: Path,
    workspace: Path | None,
    default_interpreter: str = "",
) -> ContractVerdict:
    """The one decision point about one registered project's broad-check contract.

    `workspace` is the tree the check will run in, or ``None`` while no candidate workspace exists.
    A refusal that needs no workspace always wins over `undecidable`. Reads only the binding and its
    adapter file and starts nothing, so the dispatcher can ask before a claim.
    """
    adapter_name = binding.get("adapter")
    if not isinstance(adapter_name, str) or not adapter_name:
        return ContractVerdict.as_refused(ADAPTER_UNAVAILABLE, "", "registered project has no adapter")
    try:
        adapter = load_config(Path(instance) / "adapters" / f"{adapter_name}.yaml")
    except ConfigError:
        return ContractVerdict.as_refused(
            ADAPTER_UNAVAILABLE, adapter_name, f"adapter {adapter_name!r} is unavailable"
        )
    if not isinstance(adapter, dict) or validate(adapter, "adapter", f"{adapter_name}.yaml"):
        return ContractVerdict.as_refused(
            ADAPTER_INVALID, adapter_name, f"adapter {adapter_name!r} is invalid"
        )
    configured = adapter.get("broad_check")
    if configured is None:
        # Never substitute a default: it would attest a contract the project's owner never wrote.
        project = str(binding.get("id") or "")
        return ContractVerdict.as_refused(
            BROAD_CHECK_NOT_DECLARED,
            adapter_name,
            f"project {project!r} declares no broad-check contract: adapter {adapter_name!r} has "
            "no `broad_check` block",
        )
    return _declared_contract(
        configured,
        adapter_name,
        workspace,
        default_interpreter=default_interpreter,
    )


def _declared_contract(
    configured: Any,
    adapter_name: str,
    workspace: Path | None,
    *,
    default_interpreter: str = "",
) -> ContractVerdict:
    """The contract an adapter declares for itself: complete, runnable, or an open question."""
    if not isinstance(configured, dict):  # schema validation above normally catches this.
        return ContractVerdict.as_refused(
            BROAD_CHECK_INCOMPLETE,
            adapter_name,
            f"adapter {adapter_name!r} has no broad-check contract",
        )
    import_package = str(configured.get("import_package") or "").strip()
    # An omitted `module` is a complete contract: the caller names the suite, and `check broad` or
    # `check show` without `--module` refuses by its own name. Refusing here would stop every card of
    # the project at preflight.
    module = str(configured.get("module") or "").strip()
    if not import_package:
        return ContractVerdict.as_refused(
            BROAD_CHECK_INCOMPLETE,
            adapter_name,
            f"adapter {adapter_name!r} has no broad-check contract",
        )
    raw_args = configured.get("args")
    if raw_args is None:
        args: tuple[str, ...] = ()
    elif isinstance(raw_args, list) and all(isinstance(entry, str) for entry in raw_args):
        args = tuple(raw_args)
    else:  # schema validation above normally catches this.
        return ContractVerdict.as_refused(
            BROAD_CHECK_INCOMPLETE,
            adapter_name,
            f"adapter {adapter_name!r} declares broad-check arguments that are not a list of strings",
        )
    local = configured.get("local")
    collection_roots = tuple(configured["collection_roots"]) if "collection_roots" in configured else None
    if local is not None:
        from ummanu.broad_check import BroadCheckError
        from ummanu.projects.local_check import validate_declaration

        try:
            validate_declaration(local, module, args)
        except BroadCheckError as exc:
            return ContractVerdict.as_refused(BROAD_CHECK_INCOMPLETE, adapter_name, exc.message)
    # An omitted interpreter is the common case, not an incomplete contract. The dispatcher may supply
    # its candidate interpreter for the inner suite while the outer wrapper stays on the production
    # runtime; direct CLI callers get the interpreter they invoked.
    if "interpreter" not in configured:
        interpreter = default_interpreter or sys.executable
        interpreter_path = Path(interpreter)
        if not interpreter_path.is_absolute() and workspace is not None:
            interpreter = str(Path(workspace).resolve() / interpreter_path)
        if not _executable(interpreter):
            return ContractVerdict.as_refused(
                INTERPRETER_UNAVAILABLE,
                adapter_name,
                f"could not start dispatcher-selected candidate interpreter {interpreter!r}: "
                "it is not an executable file",
            )
        return ContractVerdict.as_fit(
            ModuleContract(
                interpreter,
                import_package,
                module=module,
                args=args,
                interpreter_declared=False,
                local=local,
                collection_roots=collection_roots,
            ),
            adapter_name,
        )
    interpreter = str(configured.get("interpreter") or "").strip()
    if not interpreter:
        # Blank is a typo, not an omission: a default here would run a contract nobody wrote down.
        return ContractVerdict.as_refused(
            BROAD_CHECK_INCOMPLETE,
            adapter_name,
            f"adapter {adapter_name!r} has no broad-check contract",
        )
    interpreter_path = Path(interpreter)
    if not interpreter_path.is_absolute():
        if workspace is None:
            return ContractVerdict.as_undecidable(
                UNDECIDABLE_RELATIVE_INTERPRETER,
                adapter_name,
                f"adapter {adapter_name!r} names interpreter {interpreter!r}, which the adapter "
                "schema resolves from the candidate workspace; no candidate workspace exists yet, "
                "so the tree that will run the check is the only side that can answer this",
                declared_contract=ModuleContract(
                    interpreter,
                    import_package,
                    module=module,
                    args=args,
                    local=local,
                    collection_roots=collection_roots,
                ),
            )
        # Preserve a venv symlink: resolving it loses its site paths.
        interpreter = str(Path(workspace).resolve() / interpreter_path)
    if not _executable(interpreter):
        return ContractVerdict.as_refused(
            INTERPRETER_UNAVAILABLE,
            adapter_name,
            f"could not start configured interpreter {interpreter!r}: it is not an executable file",
        )
    return ContractVerdict.as_fit(
        ModuleContract(
            interpreter,
            import_package,
            module=module,
            args=args,
            local=local,
            collection_roots=collection_roots,
        ),
        adapter_name,
    )


def contract_of(verdict: ContractVerdict) -> ModuleContract:
    """The contract to run, for the side that holds the tree.

    `decide` leaves no question open once it is given a workspace, so `undecidable` or an unknown
    state here is a programming error and raises.
    """
    if verdict.refused and verdict.refusal is not None:
        raise verdict.refusal
    if verdict.fit and verdict.contract is not None:
        return verdict.contract
    if verdict.undecidable:
        raise ContractStateError(
            f"the broad-check contract of adapter {verdict.adapter!r} is undecidable "
            f"({verdict.question}) on a side that holds the tree: {verdict.detail}"
        )
    raise ContractStateError(f"unreadable contract verdict {verdict.state!r}")


def module_contract(
    binding: dict[str, Any],
    *,
    instance: Path,
    project_root: Path,
    default_interpreter: str = "",
) -> ModuleContract:
    """The worker's own resolution: the contract to run in this tree, or ``ContractUnusable``.

    `project_root` is the candidate workspace against which a relative interpreter resolves.
    """
    return contract_of(
        decide(
            binding,
            instance=instance,
            workspace=project_root,
            default_interpreter=default_interpreter,
        )
    )


def candidate_receipt_refusal(binding: dict[str, Any], *, instance: Path) -> str:
    """Why this project's declared broad check can never attest a candidate tree, or `""`.

    A standard-library `import_package` always resolves outside the candidate, so its receipt
    fails import provenance whatever the tree holds. Refused contracts are left to the claim.
    """
    verdict = decide(binding, instance=instance, workspace=None)
    contract = verdict.contract or verdict.declared_contract
    if contract is None:
        return ""
    package = contract.import_package.partition(".")[0]
    if package not in sys.stdlib_module_names:
        return ""
    return (
        f"the broad check of adapter {verdict.adapter!r} imports {package!r} from the standard "
        "library, outside any candidate, so no receipt can attest a code card here"
    )


def _executable(interpreter: str) -> bool:
    try:
        return os.access(interpreter, os.X_OK) and Path(interpreter).is_file()
    except OSError:
        return False
