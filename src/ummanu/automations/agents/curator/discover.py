"""Where each head writes its session files and personal-memory facts, and which project they route to.

Claude, Hermes and Codex sources are wired. The curator excludes only its own exact workspace and,
where the launcher provides one, its own session id; the Ummanu base checkout, sibling worker worktrees
and observer workspaces are deliberately kept.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path

from ummanu.config import ConfigError, load_config
from ummanu.kernel.identifiers import is_machine_id
from ummanu.runtime.codex_home import session_roots
from ummanu.runtime.paths import default_instance_path, env_value, instance_dir
from ummanu.sprints import SPRINT_REFERENCE_PREFIX, SprintReader, sprint_client

# Each non-alphanumeric cwd character becomes "-" in a project dir name. The override points a scan at a
# synthetic tree instead of the live one.
CLAUDE_PROJECTS = Path(env_value("UMMANU_CLAUDE_PROJECTS_DIR", str(Path.home() / ".claude" / "projects")))

# Hermes keeps its sessions in one SQLite database; its `sessions/` dir is not a source.
HERMES_HOME = Path(env_value("UMMANU_HERMES_HOME_DIR", str(Path.home() / ".hermes")))
HERMES_STATE_DB = HERMES_HOME / "state.db"
HERMES_MEMORY_DIR = HERMES_HOME / "memories"

# None scans every CODEX_HOME a pipeline head may be writing into (`codex_home.session_roots`).
_CODEX_SESSIONS_OVERRIDE = env_value("UMMANU_CODEX_SESSIONS_DIR", nonempty=True)
CODEX_SESSIONS: Path | None = Path(_CODEX_SESSIONS_OVERRIDE) if _CODEX_SESSIONS_OVERRIDE else None

ROUTE_UNKNOWN = "unknown"
ROUTE_GLOBAL = "global"
ROUTE_PO_REVIEW = "review:po"

_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F]")
_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


def selected_instance() -> Path:
    """The installation whose registry is authoritative for curator routing."""
    return Path(os.environ.get("UMMANU_INSTANCE", str(default_instance_path()))).expanduser()


def _normalized_directory(value: str | Path, *, strict: bool) -> Path | None:
    """Return a resolved directory, or None for a missing or unreadable path."""
    try:
        path = Path(value).expanduser().resolve(strict=strict)
        return path if path.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _normalized_absolute_path(value: str | Path) -> Path | None:
    """Normalize an absolute recorded cwd, or None for a relative or malformed one.

    The path need not exist: worktrees of finished cards are removed, and their old sessions still
    route by the recorded cwd. It is routing data, not filesystem authority.
    """
    try:
        path = Path(value).expanduser()
        if not path.is_absolute():
            return None
        return path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def project_bindings(instance: Path | None = None) -> list[dict]:
    """Read the usable project bindings of the instance registry, skipping malformed entries whole.

    A binding needs its `id` and absolute `repo`. A safe `orca_binding` and absolute `curator_roots`
    add further route boundaries.
    """
    root = instance_dir(instance or selected_instance())
    directory = root / "projects"
    if not directory.is_dir():
        return []
    result = []
    for path in sorted(directory.glob("*.yaml")):
        try:
            binding = load_config(path)
        except ConfigError:
            continue
        if not isinstance(binding, dict):
            continue
        project_id, repo = binding.get("id"), binding.get("repo")
        if (
            not all(isinstance(value, str) and value for value in (project_id, repo))
            or not is_machine_id(project_id)
            or not Path(repo).is_absolute()
        ):
            continue
        route = {"id": project_id, "repo": repo}
        orca_binding = binding.get("orca_binding")
        if (
            isinstance(orca_binding, str)
            and orca_binding
            and Path(orca_binding).name == orca_binding
            and orca_binding not in {".", ".."}
        ):
            route["orca_binding"] = orca_binding
        curator_roots = binding.get("curator_roots")
        if isinstance(curator_roots, list):
            roots = []
            for value in curator_roots:
                if not isinstance(value, str):
                    continue
                normalized = _normalized_absolute_path(value)
                if normalized is not None:
                    roots.append(str(normalized))
            if roots:
                route["curator_roots"] = tuple(dict.fromkeys(roots))
        result.append(route)
    return result


def registered_project_ids(instance: Path | None = None) -> set[str]:
    """The canonical ids a curator selector may name."""
    return {binding["id"] for binding in project_bindings(instance)}


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _workspace_root() -> Path:
    return Path(env_value("UMMANU_WORKSPACES_ROOT", nonempty=True) or Path.home() / "orca" / "workspaces")


def _observer_reference(cwd: Path) -> str | None:
    """The sprint reference of an observer workspace path, or None for any other shape."""
    root = _normalized_absolute_path(_workspace_root() / "observers")
    if root is None or not _within(cwd, root):
        return None
    relative = cwd.relative_to(root)
    if not relative.parts:
        return None
    name = relative.parts[0]
    if not name.startswith("sprint-") or len(name) == len("sprint-"):
        return None
    return f"{SPRINT_REFERENCE_PREFIX}{name[len('sprint-') :]}"


def _observer_route(reference: str, instance: Path, known_ids: set[str]) -> str:
    """Route an observer by its sprint's reservations: one project, PO review for several, else unknown."""
    try:
        sprint = SprintReader(sprint_client(instance)).show(
            reference, include_cards=False, include_resume_freshness=False
        )
    # An unreadable sprint must not suppress the rest of discovery.
    except Exception:  # noqa: BLE001 - every board transport/schema failure is an unknown route
        return ROUTE_UNKNOWN
    reservations = sprint.get("reservations") if isinstance(sprint, dict) else None
    if (
        not isinstance(reservations, list)
        or not reservations
        or not all(isinstance(project, str) and project in known_ids for project in reservations)
        or len(set(reservations)) != len(reservations)
    ):
        return ROUTE_UNKNOWN
    return reservations[0] if len(reservations) == 1 else ROUTE_PO_REVIEW


class RouteResolver:
    """One routing snapshot shared by a complete source scan.

    Bindings and boundaries are compiled once and observer lookups are cached: a scan covers thousands
    of session files, and re-reading the registry for each would dominate it.
    """

    def __init__(self, instance: Path | None = None):
        self.instance = instance_dir(instance or selected_instance())
        bindings = project_bindings(self.instance)
        self.known_ids = {binding["id"] for binding in bindings}
        workspace_root = _normalized_directory(_workspace_root(), strict=False)
        self.boundaries: list[tuple[str, tuple[Path, ...]]] = []
        for binding in bindings:
            roots = []
            if repo := _normalized_directory(binding["repo"], strict=True):
                roots.append(repo)
            orca_binding = binding.get("orca_binding")
            if (
                workspace_root
                and orca_binding
                and (workspace := _normalized_absolute_path(workspace_root / orca_binding))
            ):
                roots.append(workspace)
            roots.extend(
                root
                for value in binding.get("curator_roots", ())
                if (root := _normalized_absolute_path(value)) is not None
            )
            self.boundaries.append((binding["id"], tuple(dict.fromkeys(roots))))
        self._observer_routes: dict[str, str] = {}

    def resolve(self, cwd: str, *, global_source: bool = False) -> str:
        if global_source:
            return ROUTE_GLOBAL
        candidate = _normalized_absolute_path(cwd) if cwd else None
        if candidate is None:
            return ROUTE_UNKNOWN
        reference = _observer_reference(candidate)
        if reference is not None:
            if reference not in self._observer_routes:
                self._observer_routes[reference] = _observer_route(reference, self.instance, self.known_ids)
            return self._observer_routes[reference]
        matches = [
            project_id
            for project_id, roots in self.boundaries
            if any(_within(candidate, root) for root in roots)
        ]
        return matches[0] if len(matches) == 1 else ROUTE_UNKNOWN


def resolve_route(cwd: str, *, instance: Path | None = None, global_source: bool = False) -> str:
    """Return a canonical project id, or a review, global or unknown route."""
    return RouteResolver(instance).resolve(cwd, global_source=global_source)


def _with_route(source: dict, *, resolver: RouteResolver, global_source: bool = False) -> dict:
    return {**source, "route": resolver.resolve(source.get("cwd", ""), global_source=global_source)}


def curator_workspace() -> Path:
    """The one workspace whose sessions this curator run must not harvest."""
    return Path(env_value("UMMANU_CURATOR_WORKSPACE", nonempty=True) or Path.cwd()).resolve(strict=False)


def curator_session_id() -> str:
    return env_value("UMMANU_CURATOR_SESSION_ID", "")


def _cwd_from_claude_dir(dirname: str) -> str:
    # Lossy, since real dashes collide with separators: only a fallback for files with no cwd field.
    return "/" + dirname.lstrip("-").replace("-", "/")


def load_row(line: str) -> dict | None:
    """One transcript line as an object with lone surrogates replaced; None if it is not a JSON object."""
    try:
        row = json.loads(line)
        if isinstance(row, dict) and _SURROGATE_ESCAPE.search(line):
            # A text cut inside an emoji leaves half of its escaped pair, which UTF-8 cannot encode.
            row = json.loads(_LONE_SURROGATE.sub("\ufffd", json.dumps(row, ensure_ascii=False)))
    except (ValueError, RecursionError):
        return None
    return row if isinstance(row, dict) else None


def _cwd_from_file(path: Path, fallback: str) -> str:
    # The first of the leading JSONL lines with a `cwd` holds the real path, dashes intact.
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for _ in range(10):
                line = fh.readline()
                if not line:
                    break
                cwd = (load_row(line) or {}).get("cwd")
                if cwd and isinstance(cwd, str):
                    return cwd
    except OSError:
        pass
    return fallback


def _excluded(cwd: str, session_id: str = "") -> bool:
    if session_id and session_id == curator_session_id():
        return True
    if not cwd:
        return False
    try:
        return Path(cwd).resolve(strict=False) == curator_workspace()
    except (OSError, ValueError):
        return False


def _dirname_for_cwd(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _excluded_dirname(name: str) -> bool:
    return name == _dirname_for_cwd(str(curator_workspace()))


def claude_sessions() -> list[dict]:
    """List Claude session files as {head, path, session_id, cwd}, self-excluded."""
    out = []
    if not CLAUDE_PROJECTS.is_dir():
        return out
    resolver = RouteResolver()
    for proj in sorted(CLAUDE_PROJECTS.iterdir()):
        if not proj.is_dir():
            continue
        fallback = _cwd_from_claude_dir(proj.name)
        for f in sorted(proj.glob("*.jsonl")):
            cwd = _cwd_from_file(f, fallback)
            if _excluded(cwd, f.stem):
                continue
            out.append(
                _with_route(
                    {"head": "claude", "path": str(f), "session_id": f.stem, "cwd": cwd}, resolver=resolver
                )
            )
    return out


def _hermes_query(sql: str, params: tuple = ()) -> list[tuple] | None:
    """Run one read-only query against state.db; None (not []) on any sqlite failure.

    A corrupted or locked database empties Hermes discovery without failing the whole harvest.
    """
    try:
        # state.db is live-written by Hermes in WAL mode, which allows concurrent readers.
        con = sqlite3.connect(f"file:{HERMES_STATE_DB}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        return con.execute(sql, params).fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.close()


def hermes_sessions() -> list[dict]:
    """List Hermes sessions as {head, path, session_id, cwd}, self-excluded.

    `path` is the shared state.db in every row, so harvest watermarks Hermes by session_id.
    """
    out = []
    if not HERMES_STATE_DB.is_file():
        return out
    rows = _hermes_query("SELECT id, cwd FROM sessions WHERE archived = 0 ORDER BY id")
    if not rows:
        return out
    resolver = RouteResolver()
    for session_id, cwd in rows:
        cwd = cwd or ""
        if _excluded(cwd, session_id):
            continue
        out.append(
            _with_route(
                {"head": "hermes", "path": str(HERMES_STATE_DB), "session_id": session_id, "cwd": cwd},
                resolver=resolver,
            )
        )
    return out


def _codex_meta_from_file(path: Path) -> dict:
    """Read the session_meta line; without one, the file stem and an empty cwd."""
    meta = {"session_id": path.stem, "cwd": ""}
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for _ in range(20):
                line = fh.readline()
                if not line:
                    break
                rec = load_row(line)
                if rec is None or rec.get("type") != "session_meta":
                    continue
                payload = rec.get("payload")
                if not isinstance(payload, dict):
                    continue
                session_id = payload.get("session_id") or payload.get("id")
                if session_id and isinstance(session_id, str):
                    meta["session_id"] = session_id
                if isinstance(payload.get("cwd"), str):
                    meta["cwd"] = payload["cwd"]
                break
    except OSError:
        pass
    return meta


def codex_sessions() -> list[dict]:
    """List Codex session JSONL files as {head, path, session_id, cwd}, self-excluded."""
    out = []
    roots = [CODEX_SESSIONS] if CODEX_SESSIONS is not None else session_roots()
    files: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.glob("**/*.jsonl")):
            key = path.resolve(strict=False)
            if key not in seen:
                seen.add(key)
                files.append(path)
    if not files:
        return out
    resolver = RouteResolver()
    for f in files:
        meta = _codex_meta_from_file(f)
        cwd = meta["cwd"]
        if _excluded(cwd, meta["session_id"]):
            continue
        out.append(
            _with_route(
                {"head": "codex", "path": str(f), "session_id": meta["session_id"], "cwd": cwd},
                resolver=resolver,
            )
        )
    return out


def hermes_messages(
    session_id: str, since_id: int = 0, limit: int = 512, max_content_bytes: int = 65536
) -> list[dict]:
    """Return {id, role, content, timestamp} rows for one Hermes session, id > since_id.

    `active = 1` matches Hermes's own message-load filter: a /rollback soft-deletes superseded messages
    by clearing it.
    """
    if not HERMES_STATE_DB.is_file():
        return []
    rows = _hermes_query(
        "SELECT id, role, CASE WHEN length(CAST(content AS BLOB)) <= ? THEN content ELSE '' END, "
        "timestamp, length(CAST(content AS BLOB)) FROM messages "
        "WHERE session_id = ? AND id > ? AND active = 1 ORDER BY id LIMIT ?",
        (max_content_bytes, session_id, since_id, limit),
    )
    if not rows:
        return []
    return [
        {"id": r[0], "role": r[1], "content": r[2], "timestamp": r[3], "content_bytes": r[4] or 0}
        for r in rows
    ]


def all_sessions() -> list[dict]:
    """All discoverable sessions across heads."""
    return claude_sessions() + hermes_sessions() + codex_sessions()


def claude_memory_files() -> list[dict]:
    """List personal-memory markdown files as {head, path, cwd}, self-excluded.

    `MEMORY.md` is the index of a project's memory, not a fact, and is skipped everywhere.
    """
    out = []
    if not CLAUDE_PROJECTS.is_dir():
        return out
    resolver = RouteResolver()
    for proj in sorted(CLAUDE_PROJECTS.iterdir()):
        if not proj.is_dir():
            continue
        mem_dir = proj / "memory"
        if not mem_dir.is_dir():
            continue
        if _excluded_dirname(proj.name):
            continue
        cwd = _cwd_from_claude_dir(proj.name)
        session_files = sorted(proj.glob("*.jsonl"))
        if session_files:
            cwd = _cwd_from_file(session_files[0], cwd)
        if _excluded(cwd):
            continue
        for f in sorted(mem_dir.glob("*.md")):
            if f.name == "MEMORY.md":
                continue
            out.append(_with_route({"head": "claude", "path": str(f), "cwd": cwd}, resolver=resolver))
    return out


def hermes_memory_files() -> list[dict]:
    """List Hermes's personal-memory files (MEMORY.md, USER.md) as {head, path, cwd}.

    The pair is global to the Hermes install, so cwd is "" and nothing is self-excluded.
    """
    out = []
    if not HERMES_MEMORY_DIR.is_dir():
        return out
    resolver = RouteResolver()
    for name in ("MEMORY.md", "USER.md"):
        f = HERMES_MEMORY_DIR / name
        if f.is_file():
            out.append(
                _with_route(
                    {"head": "hermes", "path": str(f), "cwd": ""}, resolver=resolver, global_source=True
                )
            )
    return out


def all_memory_files() -> list[dict]:
    """All discoverable personal-memory files across heads."""
    return claude_memory_files() + hermes_memory_files()


if __name__ == "__main__":
    for s in all_sessions():
        print(s["head"], s["session_id"], s["cwd"], s["path"])
    for m in all_memory_files():
        print(m["head"], "memory", m["cwd"], m["path"])
