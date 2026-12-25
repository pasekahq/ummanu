"""Advancing the Ummanu production checkout: the target's board schema first, then the code.

Moving the checkout the dispatcher runs from (`production_runtime.product_root`) activates the merged
code for every later tick, so both release paths reach :func:`advance`, which keeps one order:

1. pin the fetched ref to a full commit id and never name the ref again, since another merge may move it;
2. refuse a checkout that cannot fast-forward to it, before touching the board;
3. refuse a target that drops the live units' entrypoint (`dispatch.entrypoint_guard`);
4. bring the board store to the target's schema (`board.release_migrations.prepare`);
5. only then ``merge --ff-only``, and confirm ``HEAD`` is the target.

A refused entrypoint or schema raises `ProductionActivationRefused` with the checkout unmoved; every other
failure is a plain `HostError`. A replay is safe at every step: owed revisions are read under the
migration lock. Other checkouts keep a plain fast-forward (`CommandHostRuntime._advance_checkout`).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ummanu.board import release_migrations
from ummanu.board.release_migrations import ReleaseSchemaRefused
from ummanu.dispatch.entrypoint_guard import EntrypointMoved, require_entrypoint
from ummanu.dispatch.types import HostError, MergeLanding


class ProductionActivationRefused(HostError):
    """The production checkout was not advanced: the target's entrypoint or board schema was refused.

    `refusal` is the cause; its `facts()` carry what every consumer reads. `landing` is what the release
    already delivered to the remote, set by `complete_green`: the merge happened, the activation did not,
    and the two are reported apart.
    """

    def __init__(
        self, refusal: ReleaseSchemaRefused | EntrypointMoved, *, checkout: Path | str, old: str
    ) -> None:
        self.refusal = refusal
        self.checkout = str(checkout)
        self.old = old
        self.target = refusal.target
        self.landing: MergeLanding | None = None
        super().__init__(
            f"production checkout {self.checkout} stays at {old[:12]}, not {refusal.target[:12]}: "
            f"{refusal.code} ({refusal.reason}): {refusal}"
        )

    def facts(self) -> dict[str, Any]:
        landing = self.landing
        return {
            **self.refusal.facts(),
            "checkout": self.checkout,
            "old": self.old,
            "remote_merge": (
                {"sha": landing.sha, "base": landing.base, "path": landing.path, "branch": landing.branch}
                if landing is not None
                else None
            ),
        }


def advance(
    run: Callable[..., Any],
    repo: Path,
    ref: str,
    *,
    instance_dir: Path | str,
) -> str:
    """Move the production checkout `repo` to `ref`'s commit, board schema first; return the commit.

    `run` is the host's command runner (`CommandHostRuntime._run`) and raises `HostError` on failure.
    """
    target = run(
        ["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"], "post-merge target"
    ).stdout.strip()
    old = run(["git", "-C", str(repo), "rev-parse", "HEAD"], "post-merge checkout head").stdout.strip()
    if old != target:
        try:
            run(["git", "-C", str(repo), "merge-base", "--is-ancestor", old, target], "post-merge ancestry")
        except HostError:
            raise HostError(
                f"post-merge fast-forward failed: the checkout at {old[:12]} is not an ancestor of "
                f"{ref} at {target[:12]}"
            ) from None

        def probe(args: list[str]) -> str | None:
            try:
                return str(run(["git", "-C", str(repo), *args], "post-merge entrypoint guard").stdout)
            except HostError:
                return None

        try:
            require_entrypoint(probe, target)
        except EntrypointMoved as exc:
            raise ProductionActivationRefused(exc, checkout=repo, old=old) from exc
    try:
        release_migrations.prepare(repo, target, instance_dir)
    except ReleaseSchemaRefused as exc:
        raise ProductionActivationRefused(exc, checkout=repo, old=old) from exc
    run(["git", "-C", str(repo), "merge", "--ff-only", target], "post-merge fast-forward")
    moved = run(["git", "-C", str(repo), "rev-parse", "HEAD"], "post-merge checkout head").stdout.strip()
    if moved != target:
        raise HostError(f"post-merge fast-forward left the checkout at {moved[:12]}, not {target[:12]}")
    return target


__all__ = ["ProductionActivationRefused", "advance"]
