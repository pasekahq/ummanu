"""Workspace-name helper of the task pipeline."""

from __future__ import annotations


def card_id(reference: str) -> str:
    """The numeric tail of a `<project>-<id>` reference, used only to name workspaces and tabs.

    The workspace path already carries the project, so its own name does not repeat it.
    """
    return reference.rsplit("-", 1)[-1]
