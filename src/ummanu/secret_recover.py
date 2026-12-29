"""Opening the secret store on a recovered installation.

A recovered live root holds the catalog and the sealed values but never the installation key. This module
turns them plus a recovery phrase back into readable secrets and the env files the catalog names. Three
failures are reported apart:

    locked   the ciphertext is here, the key is not; a phrase reopens it
    missing  the catalog names a secret whose envelope is not here
    damaged  the envelope is here and the key does not open it; the entry carries the reason

Only ids and open catalog metadata leave this module, never a value. A target file whose secrets are not
all readable is not written at all: half an env file starts a component with a plausible but wrong
configuration.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ummanu.secret_store import (
    MaterializeResult,
    RecoveryPhraseError,
    SecretStoreStateError,
    catalog_path,
    damaged_values,
    is_initialized,
    list_secrets,
    load_installation_key,
    lost_store_files,
    materialize_path,
    materialize_secrets,
    restore_installation_key,
    value_path,
    verify_recovery_phrase,
)


@dataclass(frozen=True)
class SecretRecovery:
    """What opening the store did, and what it could not do."""

    store_present: bool
    unlocked: bool
    materialized: tuple[MaterializeResult, ...] = ()
    locked: tuple[dict[str, Any], ...] = ()
    missing: tuple[dict[str, Any], ...] = ()
    damaged: tuple[dict[str, Any], ...] = ()
    withheld: tuple[Path, ...] = ()
    #: The files a half-lost store lacks; without them no phrase opens it.
    lost_files: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        """Every catalogued secret is open and written where it belongs."""
        return self.store_present and self.unlocked and not self.unreadable

    @property
    def unreadable(self) -> tuple[dict[str, Any], ...]:
        """Every secret that did not come back, whatever the reason."""
        return (*self.locked, *self.missing, *self.damaged)

    @property
    def changed(self) -> bool:
        return any(result.changed for result in self.materialized)

    def summary(self) -> str:
        if not self.store_present:
            return "no secret store in the instance repo"
        if self.lost_files:
            return (
                f"secret store is incomplete: {', '.join(self.lost_files)} missing while other parts of it "
                "remain, so no secret can be opened; put the missing files back and rerun"
            )
        if not self.unlocked:
            return (
                f"store is locked: {len(self.locked)} secret(s) locked, "
                f"{len(self.missing)} missing; rerun with the recovery phrase"
            )
        parts = [
            f"{len(self.materialized)} env file(s) written" if self.materialized else "nothing to materialize"
        ]
        if self.missing:
            parts.append(f"{len(self.missing)} secret(s) missing from the repo")
        if self.damaged:
            parts.append(f"{len(self.damaged)} secret(s) damaged and not readable")
        if self.withheld:
            parts.append("not written: " + ", ".join(str(path) for path in sorted(self.withheld)))
        return "; ".join(parts)

    def report(self) -> dict[str, Any]:
        """The machine-readable half of the same thing, for `--json` callers."""
        return {
            "store_present": self.store_present,
            "unlocked": self.unlocked,
            "complete": self.complete,
            "materialized": [
                {
                    "target": result.target,
                    "path": str(result.path),
                    "variables": list(result.variables),
                    "changed": result.changed,
                }
                for result in self.materialized
            ],
            "locked": [dict(entry) for entry in self.locked],
            "missing": [dict(entry) for entry in self.missing],
            "damaged": [dict(entry) for entry in self.damaged],
            "withheld": [str(path) for path in sorted(self.withheld)],
            "lost_files": list(self.lost_files),
        }

    def render(self) -> list[str]:
        """The operator-facing report: identifiers and where they belong."""
        lines: list[str] = []
        for name, entries in (
            ("locked", self.locked),
            ("missing", self.missing),
            ("damaged", self.damaged),
        ):
            for entry in entries:
                where = entry.get("path") or entry.get("target") or "-"
                variable = entry.get("environment") or "-"
                reason = f"  ({entry['reason']})" if entry.get("reason") else ""
                lines.append(f"  {name:8} {entry['id']}  {variable}  {where}{reason}")
        for path in sorted(self.withheld):
            lines.append(f"  withheld {path}: not every secret in this file is readable")
        return lines


def recover_secrets(
    instance_dir: Path, *, phrase: str | None = None, dry_run: bool = False
) -> SecretRecovery:
    """Open the store with the phrase, or report what stays closed without it.

    The verifier rejects a wrong phrase before anything is written. `dry_run` still checks the phrase but
    writes neither the key file nor any env file.
    """
    instance_dir = Path(instance_dir)
    if lost := lost_store_files(instance_dir):
        listed = () if not catalog_path(instance_dir).exists() else list_secrets(instance_dir)
        return SecretRecovery(
            store_present=True,
            unlocked=False,
            locked=tuple(_describe(instance_dir, entry) for entry in listed),
            lost_files=lost,
        )
    if not is_initialized(instance_dir):
        return SecretRecovery(store_present=False, unlocked=False)

    entries = [dict(entry) for entry in list_secrets(instance_dir)]
    missing = tuple(
        _describe(instance_dir, entry)
        for entry in entries
        if not value_path(instance_dir, entry["id"]).is_file()
    )
    key = _unlock(instance_dir, phrase, dry_run=dry_run)
    if key is None:
        stored = {record["id"] for record in missing}
        return SecretRecovery(
            store_present=True,
            unlocked=False,
            locked=tuple(_describe(instance_dir, entry) for entry in entries if entry["id"] not in stored),
            missing=missing,
        )

    unopened = damaged_values(instance_dir, key)
    damaged = tuple(
        {**_describe(instance_dir, entry), "reason": unopened[entry["id"]]}
        for entry in entries
        if entry["id"] in unopened
    )
    complete, withheld = _writable_targets(instance_dir, entries, (*missing, *damaged))
    materialized = ()
    if complete and not dry_run:
        materialized = materialize_secrets(instance_dir, paths=complete)
    return SecretRecovery(
        store_present=True,
        unlocked=True,
        materialized=materialized,
        missing=missing,
        damaged=damaged,
        withheld=withheld,
    )


def _unlock(instance_dir: Path, phrase: str | None, *, dry_run: bool) -> bytes | None:
    """Make the installation key usable, from the phrase if one was given, and return it.

    The phrase is verified first, so a wrong one fails the same way with or without a key file. A key file
    that already opens the store is left alone.
    """
    if phrase is not None:
        derived = verify_recovery_phrase(instance_dir, phrase)
        if dry_run or _usable_key(instance_dir) is not None:
            return derived
        restore_installation_key(instance_dir, phrase)
    return _usable_key(instance_dir)


def _usable_key(instance_dir: Path) -> bytes | None:
    """The key file on disk, if it is there and opens this installation."""
    try:
        return load_installation_key(instance_dir)
    except (SecretStoreStateError, RecoveryPhraseError):
        return None


def _writable_targets(
    instance_dir: Path,
    entries: list[dict[str, Any]],
    unreadable: tuple[dict[str, Any], ...],
) -> tuple[set[Path], tuple[Path, ...]]:
    """Split the catalog's target files into the whole ones and the gapped ones."""
    absent = {record["id"] for record in unreadable}
    complete: set[Path] = set()
    withheld: set[Path] = set()
    for entry in entries:
        if not entry.get("materialize"):
            continue
        path = materialize_path(instance_dir, entry)
        if entry["id"] in absent:
            withheld.add(path)
        else:
            complete.add(path)
    return complete - withheld, tuple(sorted(withheld))


def _describe(instance_dir: Path, entry: dict[str, Any]) -> dict[str, Any]:
    """One catalog entry as a report line. Open metadata only."""
    record: dict[str, Any] = {"id": entry["id"], "scope": entry.get("scope", "")}
    if entry.get("environment"):
        record["environment"] = entry["environment"]
    instruction = entry.get("materialize")
    if instruction:
        record["target"] = instruction.get("target", "")
        try:
            record["path"] = str(materialize_path(instance_dir, entry))
        except SecretStoreStateError:
            pass
    return record


__all__ = ["SecretRecovery", "recover_secrets"]
