"""Ensure native Debian packages are present, without claiming exclusive ownership."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints, TypeAdapter

from cfg.core.errors import CfgError
from cfg.core.subprocess import run_cmd

# apt-get interprets trailing '-' as removal and '+' as installation.
AptPackage = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9+.-]*[a-z0-9]$")]
_PACKAGES = TypeAdapter(list[AptPackage])


class AptState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    name: AptPackage
    installed_by_cfg: bool


@dataclass(frozen=True)
class AptPlan:
    desired: tuple[AptState, ...] = ()
    missing: tuple[str, ...] = ()
    lines: tuple[str, ...] = ()


def _installed() -> set[str]:
    native = run_cmd(["dpkg", "--print-architecture"])
    records = run_cmd(["dpkg-query", "-W", r"-f=${Package}\t${Architecture}\t${db:Status-Status}\n"])
    installed = set()
    for line in records.splitlines():
        name, arch, status = line.split("\t")
        if arch in (native, "all") and status == "installed":
            installed.add(name)
    return installed


def plan_apt(desired: list[str], previous: list[AptState]) -> AptPlan:
    """An install is evidence for review, not permission to remove a shared dependency."""
    if not sys.platform.startswith("linux") or not (desired or previous):
        return AptPlan()

    names = sorted(set(_PACKAGES.validate_python(desired)))
    installed = _installed()
    managed = {state.name for state in previous if state.installed_by_cfg}
    missing = tuple(name for name in names if name not in installed)
    retained = sorted(managed.intersection(installed).difference(names))
    return AptPlan(
        desired=tuple(
            AptState(name=name, installed_by_cfg=name in managed or name not in installed) for name in names
        ),
        missing=missing,
        lines=(
            *(("refresh apt package indexes",) if missing else ()),
            *(f"+ install apt package: {name}" for name in missing),
            *(f"retain apt package for manual review: {name}" for name in retained),
        ),
    )


def apply_apt(plan: AptPlan) -> None:
    if not plan.missing:
        return
    run_cmd(["sudo", "apt-get", "update"])
    # Reject unknown names before apt-get can fall back to regex matching.
    unknown = set(plan.missing).difference(run_cmd(["apt-cache", "pkgnames"]).splitlines())
    if unknown:
        raise CfgError(f"Unknown apt packages: {', '.join(sorted(unknown))}. Check apt sources and indexes.")
    if _installed().intersection(plan.missing):
        raise CfgError(
            "Apt packages changed after planning; retry to avoid claiming an existing installation."
        )
    run_cmd(["sudo", "apt-get", "-y", "--no-remove", "--no-upgrade", "install", *plan.missing])


def verify_apt(plan: AptPlan) -> list[AptState]:
    if plan.desired:
        absent = {state.name for state in plan.desired}.difference(_installed())
        if absent:
            raise CfgError(f"Missing apt packages after apply: {', '.join(sorted(absent))}")
    return list(plan.desired)
