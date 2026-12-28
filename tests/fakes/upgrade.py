from __future__ import annotations

from ummanu.host_apply import HostCommandError, UnitProcessIdentity


class FakeUnitInstaller:
    """A systemd double that records the calls a reconcile makes."""

    _next_pid = 10_000

    def __init__(self, present: dict[str, bytes] | None = None, active: set[str] | None = None) -> None:
        self.files = dict(present or {})
        # unit name -> {drop-in file name -> bytes}, as `<unit_dir>/<unit>.d/*.conf` would hold them.
        self.drop_in_files: dict[str, dict[str, bytes]] = {}
        self.active = set(active or set())
        self.enabled = set(active or set())
        self.calls: list[tuple[str, str]] = []
        self.fail_on: set[str] = set()
        self.failed: set[str] = set()
        # The units whose file changed since the last successful daemon-reload.
        self.not_reloaded: set[str] = set()
        self.identities = {name: self._new_identity() for name in self.active if name.endswith(".service")}

    @classmethod
    def _new_identity(cls) -> UnitProcessIdentity:
        cls._next_pid += 1
        return UnitProcessIdentity(cls._next_pid, cls._next_pid * 10, f"fake-{cls._next_pid:032x}")

    def installed(self, name: str) -> bytes | None:
        return self.files.get(name)

    def drop_ins(self, name: str) -> tuple[bytes, ...]:
        files = self.drop_in_files.get(name, {})
        return tuple(files[file_name] for file_name in sorted(files) if file_name.endswith(".conf"))

    def install(self, unit) -> None:
        if unit.name in self.fail_on:
            raise HostCommandError(f"install {unit.name}: exited 1")
        self.calls.append(("install", unit.name))
        self.files[unit.name] = unit.content
        self.not_reloaded.add(unit.name)

    def remove(self, name: str) -> None:
        self.calls.append(("remove", name))
        self.files.pop(name, None)
        self.not_reloaded.discard(name)

    def reset_failed(self, name: str) -> None:
        if name not in self.failed:
            raise HostCommandError(f"reset-failed {name}: systemctl exited 1")
        self.calls.append(("reset-failed", name))
        self.failed.discard(name)

    def daemon_reload(self) -> None:
        if "daemon-reload" in self.fail_on:
            raise HostCommandError("daemon-reload: systemctl exited 1")
        self.calls.append(("daemon-reload", ""))
        self.not_reloaded.clear()

    def needs_daemon_reload(self, names) -> bool:
        return not self.not_reloaded.isdisjoint(names)

    def enable(self, name: str) -> None:
        if name in self.fail_on:
            raise HostCommandError(f"enable {name}: exited 1")
        self.calls.append(("enable", name))
        self.enabled.add(name)
        self.active.add(name)
        if name.endswith(".service"):
            self.identities[name] = self._new_identity()

    def disable(self, name: str) -> None:
        self.calls.append(("disable", name))
        self.active.discard(name)
        self.enabled.discard(name)
        self.identities.pop(name, None)

    def restart(self, name: str) -> None:
        # `systemctl restart` starts a stopped unit too, with a new main process.
        self.calls.append(("restart", name))
        self.active.add(name)
        if name.endswith(".service"):
            self.identities[name] = self._new_identity()

    def start(self, name: str) -> None:
        if name in self.fail_on:
            raise HostCommandError(f"start {name}: exited 1")
        self.calls.append(("start", name))
        self.active.add(name)
        if name.endswith(".service"):
            self.identities[name] = self._new_identity()

    def unit_states(self) -> dict[str, tuple[str, str]]:
        return {
            name: (
                "enabled" if name in self.enabled else "disabled",
                "active" if name in self.active else "inactive",
            )
            for name in self.files
        }

    def is_active(self, name: str) -> bool:
        return name in self.active

    def process_identity(self, name: str) -> UnitProcessIdentity | None:
        return self.identities.get(name) if name in self.active else None
