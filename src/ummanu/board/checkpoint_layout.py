"""The committed board checkpoint's on-disk layout and its one reader (docs/RECOVERY.md, "Layout").

The data directory's export stays flat. `state/board` of the instance repository is published split and
marked by `layout.json`, so a tick's Git cost follows what changed, not the size of the board. Older
committed checkpoints are flat and stay readable.

In both layouts a logical file is the concatenation of its parts in index order: every consumer reads
through :func:`open_checkpoint_board` and sees the flat bytes. Only the working tree is touched, never Git.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

LAYOUT_MARKER = "layout.json"
LAYOUT_SCHEMA = "ummanu.board.checkpoint-layout"
LAYOUT_VERSION = 2
FLAT = "flat"
SPLIT = "split"

#: The logical files of a board checkpoint, in either layout.
LOGICAL_FILES = (
    "cards.ndjson",
    "sprints.ndjson",
    "events.ndjson",
    "audit.ndjson",
    "export.json",
    "origin_returns.ndjson",
    "po_sql.json",
    "owner_events.ndjson",
    "po_notes.json",
    "po_queue.ndjson",
    "po_attachments.ndjson",
)
#: Logical files stored one record per file in the split layout, so changing one record rewrites one blob.
RECORD_FILES = {"cards.ndjson": ("cards", ".json"), "sprints.ndjson": ("sprints", ".json")}
#: Append-only logical files, stored as immutable segments in the split layout.
SEGMENT_FILES = {"audit.ndjson": ("audit", ".ndjson"), "events.ndjson": ("events", ".ndjson")}
#: Optional logical files that change in place, stored as parts of at most `MAX_SEGMENT_BYTES`, cut even
#: inside a line. An empty file has no parts and reads as absent; the export summary's coverage tells the
#: two apart.
CHUNKED_FILES = {
    "po_queue.ndjson": ("po_queue", ".ndjson"),
    "po_attachments.ndjson": ("po_attachments", ".ndjson"),
}
#: Logical files that stay single files in the split layout.
SINGLE_FILES = ("export.json", "origin_returns.ndjson", "po_sql.json", "owner_events.ndjson", "po_notes.json")

# Grouping parts keeps every single Git tree small.
_PER_DIRECTORY = 1000
#: Largest segment written, well under the 100 MB file limit of the instance remote.
MAX_SEGMENT_BYTES = 32 * 1024 * 1024
_CHUNK = re.compile(r"[0-9]{4}")


class CheckpointLayoutError(ValueError):
    """A committed board checkpoint whose layout cannot be read."""


def part_name(index: int, suffix: str) -> Path:
    return Path(f"{index // _PER_DIRECTORY:04d}") / f"{index:08d}{suffix}"


def layout_marker_text() -> str:
    return json.dumps({"schema": LAYOUT_SCHEMA, "version": LAYOUT_VERSION}, sort_keys=True) + "\n"


def _parts(root: Path, suffix: str) -> list[Path]:
    """The ordered parts under one split directory; a gap or a stray file is a broken layout."""
    if not root.exists():
        return []
    if not root.is_dir() or root.is_symlink():
        raise CheckpointLayoutError(f"{root}: split checkpoint part directory is not a directory")
    parts: list[Path] = []
    try:
        chunks = sorted(root.iterdir())
        for chunk in chunks:
            if not _CHUNK.fullmatch(chunk.name) or not chunk.is_dir() or chunk.is_symlink():
                raise CheckpointLayoutError(f"{chunk}: unexpected entry in split checkpoint directory")
            for part in sorted(chunk.iterdir()):
                index = _part_index(part, suffix)
                if index is None or not part.is_file() or part.is_symlink():
                    raise CheckpointLayoutError(f"{part}: unexpected entry in split checkpoint directory")
                if part.relative_to(root) != part_name(len(parts), suffix):
                    raise CheckpointLayoutError(f"{part}: split checkpoint part is out of sequence")
                parts.append(part)
    except OSError as exc:
        raise CheckpointLayoutError(f"{root}: could not list split checkpoint parts: {exc}") from None
    return parts


def _part_index(part: Path, suffix: str) -> int | None:
    if not part.name.endswith(suffix):
        return None
    stem = part.name[: -len(suffix)]
    return int(stem) if re.fullmatch(r"[0-9]{8}", stem) else None


@dataclass(frozen=True)
class CheckpointBoard:
    """One committed `state/board` directory in either layout."""

    directory: Path
    layout: str

    def path(self, name: str) -> Path:
        """Where a logical file lives, for diagnostics; one stored in parts names its directory."""
        if self.layout == SPLIT and name in RECORD_FILES:
            return self.directory / RECORD_FILES[name][0]
        if self.layout == SPLIT and name in SEGMENT_FILES:
            return self.directory / SEGMENT_FILES[name][0]
        if self.layout == SPLIT and name in CHUNKED_FILES:
            return self.directory / CHUNKED_FILES[name][0]
        return self.directory / name

    def has(self, name: str) -> bool:
        """Whether the logical file exists; split record and log files always do, even with no parts."""
        self._check_name(name)
        if self.layout == SPLIT and name in CHUNKED_FILES:
            root = self.path(name)
            if root.is_symlink():
                raise CheckpointLayoutError(f"{root}: split checkpoint part directory is a symlink")
            return root.exists()
        if self.layout == SPLIT and name not in SINGLE_FILES:
            return True
        path = self.directory / name
        if path.is_symlink():
            raise CheckpointLayoutError(f"{path}: checkpoint file is a symlink")
        return path.is_file()

    def read_bytes(self, name: str) -> bytes:
        """The logical file's bytes. A logical file the checkpoint lacks raises FileNotFoundError."""
        self._check_name(name)
        try:
            if self.layout == SPLIT and name in RECORD_FILES:
                directory, suffix = RECORD_FILES[name]
                return b"".join(part.read_bytes() for part in _parts(self.directory / directory, suffix))
            if self.layout == SPLIT and name in SEGMENT_FILES:
                directory, suffix = SEGMENT_FILES[name]
                return b"".join(part.read_bytes() for part in _parts(self.directory / directory, suffix))
            if self.layout == SPLIT and name in CHUNKED_FILES:
                if not self.has(name):
                    raise FileNotFoundError(self.path(name))
                directory, suffix = CHUNKED_FILES[name]
                return b"".join(part.read_bytes() for part in _parts(self.directory / directory, suffix))
            path = self.directory / name
            if path.is_symlink():
                raise CheckpointLayoutError(f"{path}: checkpoint file is a symlink")
            return path.read_bytes()
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise CheckpointLayoutError(f"{self.path(name)}: could not read checkpoint file: {exc}") from None

    def read_text(self, name: str) -> str:
        try:
            return self.read_bytes(name).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CheckpointLayoutError(
                f"{self.path(name)}: could not decode checkpoint file: {exc}"
            ) from None

    def physical_entries(self) -> frozenset[str]:
        """The top-level names this layout may hold, besides the analytics seal and `.gitignore`."""
        if self.layout == FLAT:
            return frozenset(LOGICAL_FILES)
        return frozenset(
            {
                LAYOUT_MARKER,
                *SINGLE_FILES,
                *(directory for directory, _ in RECORD_FILES.values()),
                *(directory for directory, _ in SEGMENT_FILES.values()),
                *(directory for directory, _ in CHUNKED_FILES.values()),
            }
        )

    @staticmethod
    def _check_name(name: str) -> None:
        if name not in LOGICAL_FILES:
            raise AssertionError(f"undeclared board checkpoint file {name}")


def open_checkpoint_board(directory: Path) -> CheckpointBoard:
    """Open a committed board checkpoint: split when it carries the layout marker, else flat."""
    root = Path(directory)
    marker = root / LAYOUT_MARKER
    # Checked first, because a dangling symlink does not exist and would read as the flat layout.
    if marker.is_symlink():
        raise CheckpointLayoutError(f"{marker}: checkpoint layout marker is a symlink")
    if not marker.exists():
        return CheckpointBoard(root, FLAT)
    if not marker.is_file():
        raise CheckpointLayoutError(f"{marker}: checkpoint layout marker is not a regular file")
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise CheckpointLayoutError(f"{marker}: could not parse checkpoint layout marker: {exc}") from None
    if not isinstance(payload, dict) or payload != {"schema": LAYOUT_SCHEMA, "version": LAYOUT_VERSION}:
        raise CheckpointLayoutError(f"{marker}: unknown checkpoint layout {payload!r}")
    return CheckpointBoard(root, SPLIT)


def unique_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """`object_pairs_hook` that rejects duplicate fields at any depth without naming their contents."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def read_export_summary(board: CheckpointBoard) -> dict:
    """The checkpoint's `export.json`, required to be a readable object of version 1 or 2."""
    try:
        summary = json.loads(board.read_text("export.json"), object_pairs_hook=unique_json_fields)
    except (OSError, UnicodeError, ValueError):
        raise CheckpointLayoutError("board export.json is required and must be readable JSON") from None
    if (
        not isinstance(summary, dict)
        or type(summary.get("version", 1)) is not int
        or summary.get("version", 1) not in (1, 2)
    ):
        raise CheckpointLayoutError("unsupported board export version")
    return summary


def publish_split_board(staging: Path, destination: Path) -> None:
    """Bring `destination` to the split layout of the flat logical files in `staging`.

    Only parts whose bytes differ are written, so Git sees nothing for an unchanged board. A log gains
    segments with what was appended and is rewritten only when it does not extend the committed one. The
    caller removes the analytics seal first and publishes it last.
    """
    previous = _previous_logs(destination)
    _write_bytes_if_changed(destination / LAYOUT_MARKER, layout_marker_text().encode("utf-8"))
    for name, (directory, suffix) in RECORD_FILES.items():
        _sync_records(_read_staged(staging, name), destination / directory, suffix)
    for name, (directory, suffix) in SEGMENT_FILES.items():
        _sync_segments(_read_staged(staging, name), previous.get(name), destination / directory, suffix)
    for name in SINGLE_FILES:
        if name != "export.json" and not (staging / name).exists():
            stale = destination / name
            if stale.exists() or stale.is_symlink():
                _remove(stale)
        else:
            _write_bytes_if_changed(destination / name, _read_staged(staging, name))
    for name, (directory, suffix) in CHUNKED_FILES.items():
        root = destination / directory
        if (staging / name).exists():
            _sync_chunks(_read_staged(staging, name), root, suffix)
        elif root.exists() or root.is_symlink():
            _remove(root)
    for name in (*RECORD_FILES, *SEGMENT_FILES, *CHUNKED_FILES):
        legacy = destination / name
        if legacy.exists() or legacy.is_symlink():
            _remove(legacy)


def _previous_logs(destination: Path) -> dict[str, bytes | None]:
    """The committed split logs a new checkpoint may extend, read before anything is rewritten.

    A flat or unreadable checkpoint yields none, so its logs are written from the first segment.
    """
    try:
        board = open_checkpoint_board(destination)
    except CheckpointLayoutError:
        return {}
    if board.layout != SPLIT:
        return {}
    logs: dict[str, bytes | None] = {}
    for name in SEGMENT_FILES:
        try:
            logs[name] = board.read_bytes(name)
        except CheckpointLayoutError:
            logs[name] = None
    return logs


def _read_staged(staging: Path, name: str) -> bytes:
    try:
        return (staging / name).read_bytes()
    except OSError as exc:
        raise RuntimeError(f"could not read staged board/{name}: {exc}") from None


def split_records(payload: bytes) -> list[bytes]:
    """Split NDJSON bytes into lines that keep their newline; joined they are `payload` again."""
    records: list[bytes] = []
    start = 0
    while start < len(payload):
        end = payload.find(b"\n", start)
        end = len(payload) if end < 0 else end + 1
        records.append(payload[start:end])
        start = end
    return records


def _sync_records(payload: bytes, root: Path, suffix: str) -> None:
    records = split_records(payload)
    for index, record in enumerate(records):
        _write_bytes_if_changed(root / part_name(index, suffix), record)
    _prune(root, suffix, keep=len(records))


def _sync_segments(payload: bytes, committed: bytes | None, root: Path, suffix: str) -> None:
    if committed is not None and payload.startswith(committed):
        count = len(_parts(root, suffix))
        appended = segment_chunks(payload[len(committed) :], MAX_SEGMENT_BYTES)
        for index, segment in enumerate(appended, start=count):
            _write_bytes_if_changed(root / part_name(index, suffix), segment)
        return
    # The new log does not extend the committed one: rewrite it from the first segment.
    if root.exists():
        _remove(root)
    for index, segment in enumerate(segment_chunks(payload, MAX_SEGMENT_BYTES)):
        _write_bytes_if_changed(root / part_name(index, suffix), segment)


def _sync_chunks(payload: bytes, root: Path, suffix: str) -> None:
    """Rewrite only the parts whose bytes changed, then drop the parts past the new end."""
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        _remove(root)
    chunks = segment_chunks(payload, MAX_SEGMENT_BYTES, split_lines=True)
    for index, chunk in enumerate(chunks):
        _write_bytes_if_changed(root / part_name(index, suffix), chunk)
    _prune(root, suffix, keep=len(chunks))


def segment_chunks(payload: bytes, limit: int, *, split_lines: bool = False) -> list[bytes]:
    """Cut NDJSON bytes at line ends into segments of at most `limit` bytes; joined they are `payload`.

    A longer line is a segment of its own, or with `split_lines` is cut so that no segment exceeds `limit`.
    """
    segments: list[bytes] = []
    current = bytearray()
    for line in split_records(payload):
        pieces = (
            [line[start : start + limit] for start in range(0, len(line), limit)] if split_lines else [line]
        )
        for record in pieces:
            if current and len(current) + len(record) > limit:
                segments.append(bytes(current))
                current.clear()
            current += record
    if current:
        segments.append(bytes(current))
    return segments


def _prune(root: Path, suffix: str, *, keep: int) -> None:
    """Remove every entry under `root` that is not one of its first `keep` parts."""
    if not root.exists():
        return
    if not root.is_dir() or root.is_symlink():
        _remove(root)
        return
    wanted = {part_name(index, suffix) for index in range(keep)}
    wanted_chunks = {name.parent for name in wanted}
    try:
        for chunk in list(root.iterdir()):
            if Path(chunk.name) not in wanted_chunks or not chunk.is_dir() or chunk.is_symlink():
                _remove(chunk)
                continue
            for part in list(chunk.iterdir()):
                if part.relative_to(root) not in wanted:
                    _remove(part)
        if keep == 0:
            root.rmdir()
    except OSError as exc:
        raise RuntimeError(f"could not prune checkpoint parts under {root}: {exc}") from None


def _write_bytes_if_changed(path: Path, payload: bytes) -> None:
    try:
        if path.is_file() and not path.is_symlink() and path.read_bytes() == payload:
            return
    except OSError:
        pass
    temp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temp_path = Path(temp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(temp_path, path)
        temp_path = None
    except OSError as exc:
        raise RuntimeError(f"could not write checkpoint file {path}: {exc}") from None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass


def _remove(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as exc:
        raise RuntimeError(f"could not remove stale checkpoint entry {path}: {exc}") from None
