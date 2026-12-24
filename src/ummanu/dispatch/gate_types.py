"""Mechanical gate result identity, import-time limits and shared fingerprint bytes."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field

# Bounds pending CI, so checks that never appear cannot strand a card.
GATE_PENDING_STALL_SECONDS = int(os.environ.get("UMMANU_GATE_PENDING_STALL_SECONDS", str(6 * 3600)))

GATE_LOG_FRAGMENT_LINES = int(os.environ.get("UMMANU_GATE_LOG_FRAGMENT_LINES", "40"))

# Consecutive transport failures allowed before a human is asked.
GATE_TRANSPORT_MAX_ATTEMPTS = max(1, int(os.environ.get("UMMANU_GATE_TRANSPORT_MAX_ATTEMPTS", "5")))

# A rate limit is waited out by time, not attempts: GitHub's primary limit resets within an hour.
GATE_RATE_LIMIT_CEILING_SECONDS = max(
    1, int(os.environ.get("UMMANU_GATE_RATE_LIMIT_CEILING_SECONDS", "7200"))
)

# Reruns allowed per SHA after a classified CI-service failure.
GATE_INFRASTRUCTURE_RERUN_MAX_ATTEMPTS = max(
    1, int(os.environ.get("UMMANU_GATE_INFRASTRUCTURE_RERUN_MAX_ATTEMPTS", "2"))
)

PR_BODY_SECTION_CHARS = int(os.environ.get("UMMANU_PR_BODY_SECTION_CHARS", "800"))


@dataclass
class GateResult:
    status: str  # "green" | "red" | "pending"
    summary: str
    log: str = ""
    fingerprint: str = ""
    # "substantive" | "infrastructure" | "publication" | "topology"; decides whether the exact SHA
    # may rerun.
    failure_class: str = "substantive"
    failure_reason: str = ""
    # The Actions run behind an infrastructure red. Only this run can be rerun; a red without one
    # stands.
    failed_run_id: str = ""
    failed_run_repo: str = ""
    # The `ci-evidence-<suite>-<sha>` artifacts the red log was rendered from: run_id, suite, artifact.
    suite_evidence: list[dict[str, str]] = field(default_factory=list)
    # Reusable green evidence names the exact tree and terminal checks.
    attestation: dict[str, object] | None = None
    # Why the pull request text may not describe this candidate; never part of the verdict.
    pr_text_failure: str = ""


def _fingerprint(*parts: str) -> str:
    """Stable short digest of the supplied fields, used to compare repeated failures.

    The caller includes the head SHA, or different candidates collapse into one apparent repeat.
    """
    return hashlib.sha256("\x1f".join(parts).encode("utf-8", "surrogateescape")).hexdigest()[:16]
