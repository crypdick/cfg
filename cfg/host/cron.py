"""Reconcile named entries in the current user's crontab without adopting existing jobs."""

from __future__ import annotations

import hashlib
import os
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from cfg.core.errors import CfgError


class CronJob(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
    schedule: str
    command: str = Field(pattern=r"^[^\r\n\x00]+$")

    @field_validator("schedule")
    @classmethod
    def _validate_schedule(cls, value: str) -> str:
        fields = value.split(" ")
        bounds = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
        if len(fields) != len(bounds):
            raise ValueError("Expected five cron fields")
        for part, (low, high) in zip(fields, bounds, strict=True):
            if part != "*" and not (part.isascii() and part.isdecimal() and low <= int(part) <= high):
                raise ValueError("Expected an in-range integer or * for each cron field")
        return value

    def render(self) -> str:
        command = self.command.replace("{home}", shlex.quote(str(Path.home())))
        if not command.strip() or any(c in command for c in "\r\n\x00"):
            raise CfgError(f"Invalid cron command for {self.name}")
        return f"{self.schedule} {command}\n"


class CronState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    owned: bool


@dataclass(frozen=True)
class CronPlan:
    lines: tuple[str, ...] = ()
    states: tuple[CronState, ...] = ()
    before: str | None = field(default=None, repr=False)
    after: str | None = field(default=None, repr=False)


def _crontab(contents: str | None = None) -> str:
    # LC_ALL=C makes "no crontab" distinguishable from a failed read.
    reading = contents is None
    try:
        result = subprocess.run(
            ["crontab", "-l" if reading else "-"],
            input=None if contents is None else contents.encode(),
            capture_output=True,
            env={**os.environ, "LC_ALL": "C"},
            check=False,
        )
        if reading and result.returncode == 1 and result.stderr.startswith(b"no crontab for "):
            return ""
        if result.returncode:
            raise CfgError(f"crontab failed: {result.stderr.decode().strip()}")
        return result.stdout.decode()
    except (OSError, UnicodeError) as error:
        raise CfgError(f"Cannot access user crontab: {error}") from error


def _digest(line: str) -> str:
    return hashlib.sha256(line.encode()).hexdigest()


def _plan_marked(
    table: list[str], marker: str, name: str, old: CronState | None, line: str | None
) -> str | None:
    position = table.index(marker)
    current = table[position + 1] if position + 1 < len(table) else ""
    if old and not old.owned:
        raise CfgError(f"Unrecognized cron marker: {name}")
    if current == line:
        return None  # Retry after a successful crontab install but failed state capture.
    if old is None or _digest(current) != old.digest:
        raise CfgError(f"Modified managed cron job: {name}")
    if line is None:
        del table[position : position + 2]
        return f"- remove cron job: {name}"
    if line in table:
        raise CfgError(f"Cron job already exists elsewhere: {name}")
    table[position + 1] = line
    return f"~ update cron job: {name}"


def _cron_inputs(
    desired: list[CronJob], previous: list[CronState]
) -> tuple[dict[str, str], dict[str, CronState], str]:
    jobs = {job.name: job.render() for job in desired}
    prior = {entry.name: entry for entry in previous}
    if len(jobs) != len(desired) or len(prior) != len(previous) or len(set(jobs.values())) != len(jobs):
        raise CfgError("Duplicate cron job name or entry")
    before = _crontab()
    if before and not before.endswith("\n"):
        raise CfgError("Crontab lacks final newline; refusing rewrite")
    return jobs, prior, before


def plan_cron(desired: list[CronJob], previous: list[CronState]) -> CronPlan:
    if not desired and not previous:
        return CronPlan()
    jobs, prior, before = _cron_inputs(desired, previous)
    table = before.splitlines(keepends=True)
    changes: list[str] = []
    states: list[CronState] = []
    # Retire stale names before inserting new ones, including renames of the same job.
    for name in [*sorted(prior.keys() - jobs.keys()), *sorted(jobs)]:
        marker = f"# cfg:cron {name}\n"
        old = prior.get(name)
        line = jobs.get(name)
        if table.count(marker) > 1:
            raise CfgError(f"Duplicate cron marker: {name}")
        if marker in table:
            change = _plan_marked(table, marker, name, old, line)
            if change:
                changes.append(change)
            if line is None:
                continue
            owned = True
        elif old and old.owned:
            if line is None and not any(_digest(row) == old.digest for row in table):
                continue  # Retry after removal succeeded but a later operation failed.
            raise CfgError(f"Missing marker for managed cron job: {name}")
        elif line is None:
            continue
        elif line in table:
            owned = False
        else:
            if old and _digest(line) != old.digest:
                raise CfgError(f"Cannot replace pre-existing cron job: {name}")
            table.extend([marker, line])
            changes.append(f"+ install cron job: {name}")
            owned = True
        states.append(CronState(name=name, digest=_digest(line), owned=owned))
    return CronPlan(tuple(changes), tuple(states), before, "".join(table))


def apply_cron(plan: CronPlan) -> None:
    if plan.after is not None and plan.before != plan.after:
        if _crontab() != plan.before:
            raise CfgError("Crontab changed since planning; retry apply")
        _crontab(plan.after)


def verify_cron(plan: CronPlan) -> list[CronState]:
    if plan.after is not None and _crontab() != plan.after:
        raise CfgError("Crontab differs from planned result")
    return list(plan.states)
