"""Shared fixtures of the task writer suites: the assessment sprint and a one-sprint reader."""

from __future__ import annotations

from ummanu.tasks import TaskError

# The sprint the assessment fixture's card belongs to.
SPRINT = "sprint:1031"


class FakeSprintReader:
    """The sprint board as the task writer's reservation guard reads it: one open sprint."""

    def __init__(self, sprint: dict[str, object]) -> None:
        self.sprint = sprint

    def list(self, **kwargs: object) -> list[dict[str, object]]:
        return [self.sprint]

    def show(self, reference: str, **kwargs: object) -> dict[str, object]:
        if reference != self.sprint["ref"]:
            raise TaskError("not_found", f"no sprint {reference}", 3)
        return self.sprint
