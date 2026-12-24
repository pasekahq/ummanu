"""What each page lists of the Pipeline: open cards and the shown sprints' cards, never the archive.

`TaskReader.list` is recorded at the class, so every reader of every layer is seen. The board client
answers nothing else, so each other source of the page is unavailable and only the listings are seen. Nothing here reaches a live installation or a board store.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

from tests.web_fakes import Recording
from ummanu.sprints import SprintReader
from ummanu.tasks import TaskReader
from ummanu.web.app import WebApp
from ummanu.webproto.reads import CURRENT_TASK_STATES, ReadLayer
from ummanu.webproto.sprint_reads import SprintReadLayer

NOW = 1788652800.0


class Unreadable:
    """A board client every other read of the page is refused by."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)

        def refuse(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("no board store in this test")

        return refuse


def card(ref: str, state: str, *, closed: bool = False, sprint: str | None = None) -> dict[str, Any]:
    return {
        "ref": ref,
        "id": ref,
        "title": ref,
        "state": state,
        "position": 1,
        "project": "ummanu",
        "sprint": sprint,
        "closed": closed,
    }


CARDS = [
    card("ummanu-1", "in_progress", sprint="sprint:7"),
    card("ummanu-2", "done", closed=True, sprint="sprint:7"),
    card("ummanu-3", "ready"),
]


class OneListingTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data_dir = root / "data"
        data_dir.mkdir()
        self.instance = root / "instance"
        (self.instance / "projects").mkdir(parents=True)
        (self.instance / "instance.yaml").write_text(
            "version: 1\nname: test\n"
            f"data_dir: {data_dir}\n"
            "offsite:\n  instance_remote: git@example.invalid:x/y.git\n",
            encoding="utf-8",
        )
        repo = root / "repos" / "ummanu"
        repo.mkdir(parents=True)
        binding = {
            "id": "ummanu",
            "repo": str(repo),
            "enabled": True,
            "adapter": "ummanu",
            "default_branch": "main",
        }
        (self.instance / "projects" / "ummanu.yaml").write_text(yaml.safe_dump(binding), encoding="utf-8")
        self.listings: list[dict[str, Any]] = []

        def listing(_reader: TaskReader, **arguments: Any) -> list[dict[str, Any]]:
            self.listings.append(arguments)
            if (sprints := arguments.get("of_sprints")) is not None:
                return [dict(row) for row in CARDS if row["sprint"] in sprints]
            states = arguments.get("states")
            return [
                dict(row) for row in CARDS if not row["closed"] and (not states or row["state"] in states)
            ]

        self.enterContext(mock.patch.object(TaskReader, "list", autospec=True, side_effect=listing))
        self.reads = ReadLayer(self.instance, board_client=Unreadable(), clock=lambda: NOW, data_dir=data_dir)
        sprint_reads = SprintReadLayer(
            self.instance, board_client=Unreadable(), clock=lambda: NOW, data_dir=data_dir
        )
        self.app = WebApp(self.reads, Recording(), sprint_reads, *(Recording() for _ in range(5)))

    def listed(self, path: str) -> list[dict[str, Any]]:
        self.listings.clear()
        response = self.app.handle("GET", path)
        self.assertEqual(response.status, 200, response.body[:400])
        return list(self.listings)

    def test_no_page_lists_the_whole_archive(self) -> None:
        current = {"states": set(CURRENT_TASK_STATES)}
        # No sprint row is readable here, so the slice names no sprint and is still asked for.
        shown = {"of_sprints": set()}
        for path, expected in (
            ("/", [current, shown]),
            ("/sprints", [shown]),
            ("/projects", [current]),
            ("/projects/ummanu", [current, shown]),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.listed(path), expected)

    def test_a_snapshot_carries_only_the_open_current_cards(self) -> None:
        items = self.reads.system_snapshot()["tasks"]["items"]
        self.assertEqual([item["ref"] for item in items], ["ummanu-1", "ummanu-3"])

    def test_the_sprint_listing_asks_for_the_cards_of_the_listed_sprints(self) -> None:
        dod = {"structured": False}
        rows = [
            {"ref": ref, "status": "open", "current_tasks": [], "dod": dod}
            for ref in ("sprint:7", "sprint:8")
        ]
        with mock.patch.object(SprintReader, "list", autospec=True, return_value=rows):
            self.listed("/sprints")
        self.assertEqual(self.listings, [{"of_sprints": {"sprint:7", "sprint:8"}}])
