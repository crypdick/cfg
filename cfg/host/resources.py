"""Resolve per-host Linux resources independently of feature deploy order."""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter

from cfg.core.errors import CfgError
from cfg.core.ids import OwnerId
from cfg.core.models import HostStateManifest
from cfg.core.owners import OwnerManifest, owner_id_to_dir
from cfg.host.apt_resources import AptPlan, plan_apt, verify_apt
from cfg.host.cron import CronJob, CronPlan, plan_cron, verify_cron
from cfg.host.units import Unit, UnitPlan, plan_units, verify_units

PLAN_ENV = "CFG_RESOURCE_PLAN_DIGEST"


@dataclass(frozen=True)
class Resources:
    apt: list[str]
    cron: list[CronJob]
    units: dict[str, tuple[Unit, str]]


def resolve_resources(
    root: Path, owners: Sequence[OwnerId], index: Mapping[OwnerId, OwnerManifest]
) -> Resources:
    apt: list[str] = []
    jobs: dict[str, CronJob] = {}
    units: dict[str, tuple[Unit, str]] = {}
    for owner in dict.fromkeys(owners):
        manifest = index[owner]
        apt.extend(manifest.apt)
        for job in manifest.cron:
            if job.name in jobs:
                raise CfgError(f"Multiple declarations for cron job: {job.name}")
            jobs[job.name] = job
        for unit in manifest.systemd:
            if unit.name in units:
                raise CfgError(f"Multiple declarations for systemd unit: {unit.name}")
            source = owner_id_to_dir(root, owner) / unit.name
            units[unit.name] = (unit, source.read_text(encoding="utf-8"))
    return Resources(apt, list(jobs.values()), units)


@dataclass(frozen=True)
class ResourcePlan:
    apt: AptPlan
    cron: CronPlan
    units: UnitPlan

    @property
    def lines(self) -> tuple[str, ...]:
        return self.apt.lines + self.units.lines + self.cron.lines

    def digest(self) -> str:
        # Only pass a fingerprint to pyinfra, never log or export a user's crontab.
        return hashlib.sha256(TypeAdapter(ResourcePlan).dump_json(self)).hexdigest()

    def verified_state(self) -> HostStateManifest:
        return HostStateManifest(
            apt=verify_apt(self.apt), cron=verify_cron(self.cron), systemd=verify_units(self.units)
        )


def plan_resources(desired: Resources, previous: HostStateManifest, host: str) -> ResourcePlan:
    if (previous.apt or previous.cron or previous.systemd) and (
        previous.host != host or not sys.platform.startswith("linux")
    ):
        raise CfgError("Refusing to reconcile another host's Linux resource state")
    if not sys.platform.startswith("linux"):
        return ResourcePlan(AptPlan(), CronPlan(), UnitPlan())
    return ResourcePlan(
        plan_apt(desired.apt, previous.apt),
        plan_cron(desired.cron, previous.cron),
        plan_units(desired.units, previous.systemd),
    )
