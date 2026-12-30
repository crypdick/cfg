"""Manage dedicated systemd unit files, never arbitrary paths from writable host state."""

from __future__ import annotations

import hashlib
import tempfile
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from cfg.core.errors import CfgError
from cfg.core.subprocess import run_cmd

UNIT_DIR = Path("/etc/systemd/system")


class Unit(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*\.(service|timer)$", max_length=255)
    enabled: bool = Field(default=False, strict=True)


class UnitState(Unit):
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    owned: bool = Field(strict=True)


@dataclass(frozen=True)
class UnitChange:
    name: str
    before: str | None
    after: str | None
    disable: bool
    enable: bool


@dataclass(frozen=True)
class UnitPlan:
    changes: tuple[UnitChange, ...] = ()
    states: tuple[UnitState, ...] = ()

    @property
    def lines(self) -> tuple[str, ...]:
        return tuple(
            f"systemd: {'remove' if c.after is None else 'reconcile'} {c.name}"
            + (" (disable and stop)" if c.disable else " (enable and start)" if c.enable else "")
            for c in self.changes
        )


def _digest(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def _marker(name: str) -> str:
    return f"# Managed by cfg: {name}\n"


def _read(name: str) -> str | None:
    path = UNIT_DIR / name
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise CfgError(f"Refusing non-regular systemd unit: {path}")
    if not path.exists():
        return None
    return path.read_bytes().decode()


def _status(name: str) -> tuple[bool, bool]:
    fields = run_cmd(
        ["systemctl", "show", "--property=FragmentPath,UnitFileState,ActiveState,DropInPaths", name]
    )
    values = dict(line.split("=", 1) for line in fields.splitlines() if "=" in line)
    fragment = values.get("FragmentPath")
    if fragment != str(UNIT_DIR / name) or values.get("DropInPaths"):
        raise CfgError(f"Unexpected systemd source or overrides for {name}: {fields}")
    if values.get("UnitFileState") not in {"static", "disabled", "enabled"} or values.get(
        "ActiveState"
    ) not in {"active", "inactive", "failed"}:
        raise CfgError(f"Unexpected systemd state: {fields}")
    return values["UnitFileState"] == "enabled", values["ActiveState"] == "active"


def _check_new_unit(name: str) -> None:
    # Never shadow a vendor unit, including one outside /etc.
    fragment = run_cmd(["systemctl", "show", "--property=FragmentPath", "--value", name])
    if fragment:
        raise CfgError(f"Unit {name} already provided by {fragment}")


def _owns_target(name: str, current: str | None, source: str, *, owned: bool) -> bool:
    if current is None:
        _check_new_unit(name)
        return True
    if owned or current == _marker(name) + source:
        return True
    if current != source:
        raise CfgError(f"Refusing to overwrite unmanaged unit: {name}")
    return False


def plan_units(desired: dict[str, tuple[Unit, str]], previous: list[UnitState]) -> UnitPlan:
    prior = {state.name: state for state in previous}
    if len(prior) != len(previous):
        raise CfgError("Duplicate systemd unit in host state")
    changes = []
    states = []
    for name in sorted(set(desired) | set(prior)):
        old = prior.get(name)
        if name not in desired and (not old or not old.owned):
            continue
        current = _read(name)
        marker = _marker(name)
        owned = bool(old and old.owned)
        # A later operation may have failed after updating this unit but before state capture.
        already_applied = name in desired and current == marker + desired[name][1]
        if (
            current is not None
            and old
            and old.owned
            and not already_applied
            and (not current.startswith(marker) or _digest(current) != old.digest)
        ):
            raise CfgError(f"Managed unit changed outside cfg: {name}")
        if name not in desired:
            if current is not None and old:
                status = _status(name)
                if not old.enabled and any(status):
                    raise CfgError(f"File-only unit in use: {name}")
                changes.append(UnitChange(name, current, None, disable=old.enabled, enable=False))
            continue
        spec, source = desired[name]
        owned = _owns_target(name, current, source, owned=owned)
        target = marker + source if owned else source
        running = current is not None and all(_status(name))
        if not owned and spec.enabled and not running:
            raise CfgError(f"Unmanaged unit is not enabled and active: {name}")
        disable = bool(current is not None and old and old.owned and old.enabled and not spec.enabled)
        enable = spec.enabled and not running
        if current != target or enable or disable:
            changes.append(UnitChange(name, current, target, disable, enable))
        states.append(UnitState(name=name, enabled=spec.enabled, digest=_digest(target), owned=owned))
    ownership = {state.name: state.owned for state in states}
    for name, owned in ownership.items():
        paired_service = name.removesuffix(".timer") + ".service"
        if name.endswith(".timer") and ownership.get(paired_service, owned) != owned:
            raise CfgError(f"Mixed ownership for {name} and {paired_service}")
    return UnitPlan(tuple(changes), tuple(states))


def _check_changes(plan: UnitPlan) -> None:
    for change in plan.changes:
        if _read(change.name) != change.before:
            raise CfgError(f"Unit changed since planning: {change.name}")
        if change.before is None:
            _check_new_unit(change.name)
        else:
            status = _status(change.name)
            if change.after is None and not change.disable and any(status):
                raise CfgError(f"File-only unit in use: {change.name}")


def apply_units(plan: UnitPlan) -> None:
    if not plan.changes:
        return
    _check_changes(plan)
    with tempfile.TemporaryDirectory() as directory:
        sources = []
        for change in plan.changes:
            if change.after is not None:
                path = Path(directory) / change.name
                path.write_text(change.after, encoding="utf-8")
                sources.append(str(path))
        if sources:
            run_cmd(["systemd-analyze", "--generators=yes", "verify", *sources])
        for change in plan.changes:
            if change.disable:
                run_cmd(["sudo", "systemctl", "disable", "--now", change.name])
        for change in plan.changes:
            dest = str(UNIT_DIR / change.name)
            if change.after is None:
                run_cmd(["sudo", "rm", "--", dest])
            elif change.before != change.after:
                run_cmd(["sudo", "install", "-T", "-m", "0644", str(Path(directory) / change.name), dest])
    run_cmd(["sudo", "systemctl", "daemon-reload"])
    for change in plan.changes:
        if change.enable:
            run_cmd(["sudo", "systemctl", "enable", "--now", change.name])


def verify_units(plan: UnitPlan) -> list[UnitState]:
    for change in plan.changes:
        if change.disable and change.after is not None and any(_status(change.name)):
            raise CfgError(f"Unit still active or enabled: {change.name}")
        if change.after is None and _read(change.name) is not None:
            raise CfgError(f"Unit still present: {change.name}")
    for state in plan.states:
        content = _read(state.name)
        if (
            content is None
            or _digest(content) != state.digest
            or (state.enabled and not all(_status(state.name)))
        ):
            raise CfgError(f"Unit verification failed: {state.name}")
    return list(plan.states)
