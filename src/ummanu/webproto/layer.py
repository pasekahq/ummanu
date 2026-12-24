"""The base of a layer that answers about one installation: where its config, data and board are.

A layer that reads the installation config as one source among others
overrides :meth:`InstallationLayer.report`.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ummanu.config import InstanceReport, validate_instance
from ummanu.webproto.boundary import ProtocolBoundary
from ummanu.webproto.errors import InstallationUnavailable, installation_refusal


class InstallationLayer(ProtocolBoundary):
    """One installation, located when an operation asks; construction does no I/O."""

    def __init__(
        self,
        instance: str | Path,
        *,
        data_dir: str | Path | None = None,
        board_client: Any | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.instance = Path(instance)
        self._data_dir = Path(data_dir) if data_dir is not None else None
        self._board_client = board_client
        self._clock = clock

    def report(self) -> InstanceReport:
        """The validated instance, or `InstallationUnavailable`: without it there is no data plane to read."""
        report = validate_instance(self.instance)
        if not report.ok or report.data_dir is None:
            raise InstallationUnavailable(installation_refusal(report))
        return report

    def data_dir(self, report: InstanceReport | None = None) -> Path:
        """The data plane, overridden or from config. Resolved once per operation and threaded through."""
        if self._data_dir is not None:
            return self._data_dir
        report = report if report is not None else self.report()
        assert report.data_dir is not None
        return report.data_dir

    def _instance_dir(self) -> Path:
        return self.instance.parent if self.instance.is_file() else self.instance
