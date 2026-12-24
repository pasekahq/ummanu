"""`publish_state_atomic` interrupted by SIGKILL after each step; its callers' own suites kill them too."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support.crash import kill_after
from ummanu import _fsutil
from ummanu.installation.materialize import materialize_pipeline_state


class PublishStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.first, self.second = self.root / "a" / "first", self.root / "b" / "second"
        self.stale = self.root / "c" / "stale"
        for path in (self.first, self.second, self.stale):
            path.parent.mkdir()
            path.write_text("old", encoding="utf-8")

    def publish(self) -> None:
        _fsutil.publish_state_atomic([(self.first, "new"), (self.second, "new")], removes=[self.stale])

    def state(self) -> list[str | None]:
        return [
            path.read_text(encoding="utf-8") if path.exists() else None
            for path in (self.first, self.second, self.stale)
        ]

    def test_a_kill_leaves_whole_files_and_a_prefix_of_the_given_order(self) -> None:
        for target, expected in (
            (self.first, ["new", "old", "old"]),
            (self.second, ["new", "new", "old"]),
            (self.stale, ["new", "new", None]),
        ):
            with self.subTest(killed_after=target.name):
                for path in (self.first, self.second, self.stale):
                    path.write_text("old", encoding="utf-8")
                kill_after(target, self.publish)
                self.assertEqual(self.state(), expected)
                self.publish()
                self.assertEqual(self.state(), ["new", "new", None])

    def test_staged_leftovers_of_a_kill_are_private(self) -> None:
        kill_after(self.first, self.publish)
        leftovers = [path for path in self.second.parent.iterdir() if path.suffix == ".tmp"]
        self.assertTrue(leftovers)
        self.assertEqual({path.stat().st_mode & 0o777 for path in leftovers}, {0o600})

    def test_each_step_is_synced_before_the_next(self) -> None:
        events: list[tuple[str, Path]] = []
        real_replace, real_unlink, real_sync = os.replace, Path.unlink, _fsutil.fsync_directory

        def replace(source, destination):
            real_replace(source, destination)
            events.append(("publish", Path(destination)))

        def unlink(path, *args, **kwargs):
            real_unlink(path, *args, **kwargs)
            if path == self.stale:
                events.append(("publish", path))

        def sync(directory):
            real_sync(directory)
            events.append(("sync", Path(directory)))

        fresh = self.root / "new" / "nested" / "file"
        with (
            mock.patch("os.replace", replace),
            mock.patch.object(Path, "unlink", unlink),
            mock.patch.object(_fsutil, "fsync_directory", sync),
        ):
            _fsutil.publish_state_atomic([(fresh, "new"), (self.first, "new")], removes=[self.stale])
        self.assertEqual(
            events,
            [
                ("sync", self.root),
                ("sync", self.root / "new"),
                ("publish", fresh),
                ("sync", fresh.parent),
                ("publish", self.first),
                ("sync", self.first.parent),
                ("publish", self.stale),
                ("sync", self.stale.parent),
            ],
        )

    def test_a_failed_directory_sync_rolls_every_file_back(self) -> None:
        self.first.write_bytes(b"\xff old, not UTF-8")
        with (
            mock.patch.object(
                _fsutil,
                "fsync_directory",
                side_effect=[None, OSError(5, "injected"), None, OSError(5, "again"), None],
            ),
            self.assertRaisesRegex(OSError, "injected"),
        ):
            self.publish()
        self.assertEqual(self.first.read_bytes(), b"\xff old, not UTF-8")
        self.assertEqual(
            [path.read_text(encoding="utf-8") for path in (self.second, self.stale)], ["old", "old"]
        )


class PipelineStateCrashTests(unittest.TestCase):
    def test_an_interrupted_restore_is_completed_by_a_retry(self) -> None:
        names = ("a.jsonl", "nested/b.jsonl", "c.jsonl")
        for killed_after in names:
            with self.subTest(killed_after=killed_after):
                root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                runs = root / "instance" / "state" / "runs"
                runs.mkdir(parents=True)
                (runs / "runs.ndjson").write_text(
                    "".join(
                        json.dumps({"source": name, "line": 1, "record": {"id": name}}) + "\n"
                        for name in names
                    ),
                    encoding="utf-8",
                )
                state = root / "pipeline"

                def restore(root=root, state=state):
                    return materialize_pipeline_state(root / "instance", state)

                kill_after(state / killed_after, restore)
                done = names[: names.index(killed_after) + 1]
                for name in names:
                    self.assertEqual((state / name).exists(), name in done)
                # The dispatcher may already have extended a journal that did arrive.
                with (state / names[0]).open("a", encoding="utf-8") as handle:
                    handle.write('{"id": "live"}\n')
                self.assertEqual(restore().changed, killed_after != names[-1])
                self.assertEqual((state / names[0]).read_text(encoding="utf-8").count("\n"), 2)
                for name in names[1:]:
                    self.assertEqual(json.loads((state / name).read_text(encoding="utf-8")), {"id": name})


if __name__ == "__main__":
    unittest.main()
