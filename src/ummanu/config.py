"""Load and validate instance config against the bundled JSON Schemas.

Malformed config becomes a readable message with a path to the field, never a traceback.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.jsonschema import DRAFT202012

#: The safe loader, on libyaml when the interpreter has it: every read of every web layer parses each
#: project, head and skill file of the instance, which is slow in pure Python.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

from ummanu.kernel.sprint_policy import MAX_OPEN_SPRINT_LIMIT, budget_thresholds, open_sprint_limit_invalid
from ummanu.runtime.paths import instance_file as config_file

# schema name -> file in ummanu/schemas/
SCHEMAS = {
    "instance": "instance.schema.json",
    "project-binding": "project-binding.schema.json",
    "adapter": "adapter.schema.json",
    "provision-result": "provision-result.schema.json",
    "provision-task": "provision-task.schema.json",
    "gate-result": "gate-result.schema.json",
    "data-manifest": "data-manifest.schema.json",
    "onboarding-contract": "onboarding-contract.schema.json",
    "status": "status.schema.json",
    "secret-catalog": "secret-catalog.schema.json",
    "web-read": "web-read.schema.json",
    "web-run": "web-run.schema.json",
    "web-sprint": "web-sprint.schema.json",
    "web-pause": "web-pause.schema.json",
    "web-command": "web-command.schema.json",
    "web-card": "web-card.schema.json",
    "web-provider": "web-provider.schema.json",
    "web-head": "web-head.schema.json",
    "web-po": "web-po.schema.json",
}


class ConfigError(Exception):
    """A config file could not be read or parsed (not a schema violation)."""


class DataDirError(Exception):
    """An instance cannot provide a schema-valid configured data directory."""


@dataclass(frozen=True)
class SchemaError:
    """One schema violation, with a human path to the field."""

    source: str
    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.source}: {self.path}: {self.message}"


@cache
def load_schema(name: str) -> dict[str, Any]:
    try:
        filename = SCHEMAS[name]
    except KeyError:
        raise ValueError(f"unknown schema: {name}") from None
    return _read_schema(filename)


def _read_schema(filename: str) -> dict[str, Any]:
    text = resources.files("ummanu.schemas").joinpath(filename).read_text("utf-8")
    return json.loads(text)


@cache
def _schema_registry() -> Registry:
    """Every bundled schema under its ``$id``, so a contract can ``$ref`` another schema by file name.

    Read from the package, not through ``load_schema``, so a test's patched schema does not leak into
    this cache.
    """
    return Registry().with_resources(
        (schema["$id"], DRAFT202012.create_resource(schema))
        for schema in (_read_schema(filename) for filename in SCHEMAS.values())
    )


def load_config(path: Path) -> Any:
    """Read a YAML or JSON config file, raising ConfigError on any problem."""
    if not path.exists():
        raise ConfigError(f"config not found: {path}")
    if not path.is_file():
        raise ConfigError(f"config is not a file: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeError:
        # str(exc) would carry the offending bytes.
        raise ConfigError("cannot decode config as UTF-8") from None
    except OSError as exc:
        # strerror is the OS reason (e.g. "Permission denied"), never file body.
        raise ConfigError(f"cannot read config: {exc.strerror or 'unreadable'}") from None
    try:
        # YAML is a JSON superset, so this loads both .yaml and .json.
        return yaml.load(text, Loader=_YAML_LOADER)
    except yaml.YAMLError as exc:
        raise ConfigError(f"cannot parse config: {_safe_yaml_error(exc)}") from None
    except ValueError:
        # PyYAML converts dates and numbers itself, and str(exc) can quote the value.
        raise ConfigError("cannot parse config: a date or number in it is not valid") from None


def _safe_yaml_error(exc: yaml.YAMLError) -> str:
    """Describe a YAML parse failure by location only.

    ``str(exc)`` embeds the source snippet and ``exc.problem`` can embed an alias or token name.
    """
    mark = getattr(exc, "problem_mark", None)
    if mark is not None:
        return f"invalid YAML syntax (line {mark.line + 1}, column {mark.column + 1})"
    return "invalid YAML syntax"


def _field_path(absolute_path: Any) -> str:
    parts: list[str] = []
    for token in absolute_path:
        if isinstance(token, int):
            parts.append(f"[{token}]")
        else:
            parts.append(f".{token}" if parts else str(token))
    return "".join(parts) or "<root>"


_LIMIT_KEYWORDS = {
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minProperties",
    "maxProperties",
}


def _safe_message(error: Any) -> str:
    """Describe a violation from the schema keyword and path only.

    jsonschema's own ``error.message`` embeds the offending value, which can be a secret.
    """
    keyword = error.validator
    expected = error.validator_value

    if keyword == "required":
        # Missing names come from the schema, not from user input.
        instance = error.instance if isinstance(error.instance, dict) else {}
        missing = [p for p in expected if p not in instance] or list(expected)
        noun = "property" if len(missing) == 1 else "properties"
        return f"missing required {noun}: {', '.join(missing)}"
    if keyword == "additionalProperties":
        # Extra keys are user-controlled: report the count, never the names.
        allowed = set(error.schema.get("properties", {}))
        instance = error.instance if isinstance(error.instance, dict) else {}
        extra = [k for k in instance if k not in allowed]
        noun = "property" if len(extra) == 1 else "properties"
        return f"{len(extra)} unexpected {noun}"
    if keyword == "type":
        names = expected if isinstance(expected, str) else "/".join(expected)
        return f"expected type {names}"
    if keyword == "enum":
        return "value must be one of: " + ", ".join(repr(v) for v in expected)
    if keyword == "const":
        return f"value must equal {expected!r}"
    if keyword == "pattern":
        return f"value must match pattern {expected!r}"
    if keyword in _LIMIT_KEYWORDS:
        return f"violates {keyword} = {expected}"
    return f"failed {keyword} constraint"


def validate(data: Any, schema_name: str, source: str) -> list[SchemaError]:
    """Validate ``data`` against a named schema. Returns errors, never raises."""
    validator = Draft202012Validator(load_schema(schema_name), registry=_schema_registry())
    errors = sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path))
    return [
        SchemaError(source=source, path=_field_path(e.absolute_path), message=_safe_message(e))
        for e in errors
    ]


@dataclass
class InstanceReport:
    """Result of validating an instance config tree."""

    instance_path: Path
    name: str
    projects: int
    adapters: int
    adapter_drafts: int
    has_manifest: bool
    manifest_path: Path | None
    errors: list[SchemaError]
    warnings: list[SchemaError]
    bindings: list[dict[str, Any]]
    host: dict[str, Any]
    instance: dict[str, Any]
    data_dir: Path | None

    @property
    def ok(self) -> bool:
        return not self.errors


def _resolve_instance(path: Path) -> Path:
    """Accept either an instance dir or a direct path to instance.yaml."""
    return config_file(path.expanduser()).resolve(strict=False)


def _instance_config(instance_file: Path) -> Any:
    """``instance.yaml``'s content; a failure to read or parse it is a data-dir refusal."""
    try:
        return load_config(instance_file)
    except ConfigError as exc:
        raise DataDirError(str(exc)) from None


def _invalid_instance(instance_file: Path, detail: str) -> DataDirError:
    return DataDirError(f"invalid instance {instance_file}: {detail}")


def _configured_data_dir(instance_file: Path, instance: dict[str, Any]) -> Path:
    """Canonicalize a schema-valid configured path at the instance boundary."""
    configured = instance["data_dir"]
    candidate = Path(configured).expanduser()
    if not candidate.is_absolute():
        candidate = instance_file.parent / candidate
    return candidate.resolve(strict=False)


def instance_data_dir(path: Path) -> Path:
    """The canonical data directory configured by an instance directory or its ``instance.yaml``.

    The config is schema-validated first and a relative value is rooted at the instance file's parent.
    Command-line and environment overrides stay with the caller.
    """
    instance_file = _resolve_instance(path)
    return _configured_data_dir(instance_file, _validated_instance_config(instance_file))


def generated_state_dir(path: Path) -> Path:
    """The data directory ``instance.yaml`` names, checked as that one field only.

    Generated installation state (the head-registry pair, onboarding storage) is located through this, so
    an unrelated invalid setting, which `validate_instance` reports, must not make it unreachable.
    """
    instance_file = _resolve_instance(path)
    instance = _instance_config(instance_file)
    configured = instance.get("data_dir") if isinstance(instance, dict) else None
    if not isinstance(configured, str) or not configured:
        raise _invalid_instance(instance_file, "data_dir must be a non-empty string")
    return _configured_data_dir(instance_file, instance)


#: Where the snapshot exporter keeps its bare repository when `offsite.snapshot_repo` names none,
#: relative to the data directory (docs/RECOVERY.md, "Writers").
DEFAULT_SNAPSHOT_REPO = Path("backup") / "instance.git"


def instance_snapshot_repo(path: Path, data_dir: Path) -> Path:
    """Return the bare snapshot repository the exporter commits into.

    ``offsite.snapshot_repo`` from the schema-validated ``instance.yaml``, a relative value rooted at
    ``data_dir``; without it, ``<data_dir>/backup/instance.git``.
    """
    return _snapshot_repo_for(_validated_instance_config(_resolve_instance(path)), data_dir)


def recovered_instance_locations(instance_file: Path, live_root: Path) -> tuple[Path, Path]:
    """``(data_dir, snapshot_repo)`` of an ``instance.yaml`` read out of a snapshot tree.

    Recovery reads the file before the live root exists, so a relative ``data_dir`` is rooted at the
    ``live_root`` it will be materialised into, not where it was extracted.
    """
    instance = _validated_instance_config(Path(instance_file))
    data_dir = _configured_data_dir(Path(live_root).expanduser().resolve() / "instance.yaml", instance)
    return data_dir, _snapshot_repo_for(instance, data_dir)


def _validated_instance_config(instance_file: Path) -> dict[str, Any]:
    instance = _instance_config(instance_file)
    errors = validate(instance, "instance", instance_file.name)
    if errors:
        raise _invalid_instance(instance_file, "; ".join(map(str, errors)))
    assert isinstance(instance, dict)
    return instance


def _snapshot_repo_for(instance: dict[str, Any], data_dir: Path) -> Path:
    configured = instance["offsite"].get("snapshot_repo")
    candidate = Path(configured).expanduser() if configured else DEFAULT_SNAPSHOT_REPO
    if not candidate.is_absolute():
        candidate = Path(data_dir).expanduser() / candidate
    return candidate.resolve(strict=False)


def instance_offsite_remote(path: Path) -> str:
    """``offsite.instance_remote`` of ``instance.yaml``, or "" when the file does not set one.

    Read without the schema, whose ``required`` would make an absent remote an invalid file: the snapshot
    pusher reports it as a skipped push.
    """
    instance = _instance_config(_resolve_instance(path))
    offsite = instance.get("offsite") if isinstance(instance, dict) else None
    remote = offsite.get("instance_remote") if isinstance(offsite, dict) else None
    return remote.strip() if isinstance(remote, str) else ""


def validate_instance(path: Path) -> InstanceReport:
    """Validate instance.yaml plus its bindings, adapters and data manifest.

    Read and parse failures become SchemaError entries, never exceptions.
    """
    instance_file = _resolve_instance(path)
    instance_dir = instance_file.parent
    errors: list[SchemaError] = []

    try:
        instance = load_config(instance_file)
    except ConfigError as exc:
        return InstanceReport(
            instance_path=instance_file,
            name="",
            projects=0,
            adapters=0,
            adapter_drafts=0,
            has_manifest=False,
            manifest_path=None,
            errors=[SchemaError(str(instance_file), "<file>", str(exc))],
            warnings=[],
            bindings=[],
            host={},
            instance={},
            data_dir=None,
        )

    errors += validate(instance, "instance", instance_file.name)
    data_dir = (
        _configured_data_dir(instance_file, instance) if isinstance(instance, dict) and not errors else None
    )
    if isinstance(instance, dict):
        # Compare the limits after defaults, as the runtime does: a partial setting must not pass here
        # and then stop every dispatcher tick.
        try:
            budget_thresholds(instance)
        except ValueError:
            errors.append(
                SchemaError(
                    instance_file.name, "sprint_budget", "hard threshold must not be below signal threshold"
                )
            )
        # The schema says which values are accepted; this says that a refused one leaves the limit at one
        # open sprint, which would otherwise be silent.
        if open_sprint_limit_invalid(instance):
            errors.append(
                SchemaError(
                    instance_file.name,
                    "open_sprint_limit",
                    f"must be an integer from 1 to {MAX_OPEN_SPRINT_LIMIT}; "
                    "this installation holds one open sprint until it is",
                )
            )
    name = instance.get("name", "") if isinstance(instance, dict) else ""
    host = instance.get("host", {}) if isinstance(instance, dict) else {}
    if not isinstance(host, dict):
        host = {}

    projects = _validate_dir(instance_dir / "projects", "project-binding", errors)
    adapters = _validate_dir(instance_dir / "adapters", "adapter", errors)
    # Drafts live in the data directory; an instance without a usable one already carries that error.
    adapter_drafts = 0
    if data_dir is not None:
        from ummanu.runtime.onboarding_storage import OnboardingStorage

        adapter_drafts = _validate_dir(OnboardingStorage(data_dir).drafts, "onboarding-contract", errors)
    bindings = _load_bindings(instance_dir / "projects")

    manifest_file = _find_manifest(instance_dir, data_dir)
    has_manifest = manifest_file is not None
    warnings: list[SchemaError] = []
    if has_manifest:
        try:
            manifest = load_config(manifest_file)
        except ConfigError as exc:
            errors.append(SchemaError(manifest_file.name, "<file>", str(exc)))
        else:
            errors += validate(manifest, "data-manifest", manifest_file.name)
    else:
        warnings.append(
            SchemaError(
                "data-manifest.json",
                "<file>",
                "data manifest absent",
            )
        )

    return InstanceReport(
        instance_path=instance_file,
        name=name,
        projects=projects,
        adapters=adapters,
        adapter_drafts=adapter_drafts,
        has_manifest=has_manifest,
        manifest_path=manifest_file,
        errors=errors,
        warnings=warnings,
        bindings=bindings,
        host=host,
        instance=instance if isinstance(instance, dict) else {},
        data_dir=data_dir,
    )


def _find_manifest(instance_dir: Path, data_dir: Path | None) -> Path | None:
    if data_dir is not None:
        data_manifest = data_dir / "data-manifest.json"
        if data_manifest.exists():
            return data_manifest

    legacy_manifest = instance_dir / "data-manifest.json"
    if legacy_manifest.exists():
        return legacy_manifest
    return None


def _load_bindings(directory: Path) -> list[dict[str, Any]]:
    """Read project bindings for the host inventory. Unreadable files are skipped: ``_validate_dir``
    reports them.
    """
    if not directory.is_dir():
        return []
    bindings: list[dict[str, Any]] = []
    for config_file in sorted(directory.glob("*.yaml")):
        try:
            data = load_config(config_file)
        except ConfigError:
            continue
        if isinstance(data, dict):
            bindings.append(data)
    return bindings


def _validate_dir(
    directory: Path,
    schema_name: str,
    errors: list[SchemaError],
) -> int:
    """Validate every *.yaml file in ``directory``. Returns the count seen."""
    if not directory.is_dir():
        return 0
    count = 0
    for config_file in sorted(directory.glob("*.yaml")):
        count += 1
        try:
            data = load_config(config_file)
        except ConfigError as exc:
            errors.append(SchemaError(config_file.name, "<file>", str(exc)))
            continue
        errors += validate(data, schema_name, config_file.name)
    return count
