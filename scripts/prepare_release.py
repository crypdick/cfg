#!/usr/bin/env python3
"""Prepare a patch release on main, preserving explicit version bumps."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import tomllib
from pathlib import Path

_VERSION = re.compile(r"\d+\.\d+\.\d+")


def _git(root: Path, *arguments: str) -> str:
    return subprocess.check_output(["git", *arguments], cwd=root, text=True).strip()


def release_state(root: Path, source: str) -> str:
    """Reuse this push's release commit; ignore CI overtaken by another push."""
    head = _git(root, "rev-parse", "HEAD")
    if head == source:
        return "new"
    message = _git(root, "log", "-1", "--format=%B")
    if (
        _git(root, "rev-parse", "HEAD^") == source
        and message.startswith("Release ")
        and f"Source-Commit: {source}" in message.splitlines()
    ):
        return "retry"
    return "stale"


def next_version(current: str, released: list[str]) -> str:
    """Keep a version newer than every release tag, otherwise increment the latest patch."""
    if not _VERSION.fullmatch(current):
        raise ValueError(f"Release version must be major.minor.patch: {current}")
    current_parts = tuple(map(int, current.split(".")))
    tagged = [tuple(map(int, value.split("."))) for value in released if _VERSION.fullmatch(value)]
    # Before the first tag, the checked-in version is already installed on hosts.
    latest = max(tagged, default=current_parts)
    if current_parts > latest:
        return current
    return f"{latest[0]}.{latest[1]}.{latest[2] + 1}"


def write_version(root: Path, version: str) -> None:
    """Replace the project version, leaving other version keys alone."""
    project_path = root / "pyproject.toml"
    project = project_path.read_text()
    project_path.write_text(
        re.sub(r'^version = "[^"]+"$', f'version = "{version}"', project, count=1, flags=re.MULTILINE)
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.source):
        parser.error("source must be a full Git commit SHA")
    root = Path.cwd()
    state = release_state(root, args.source)
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    if state == "new":
        released = [tag.removeprefix("v") for tag in _git(root, "tag", "--list", "v*").splitlines()]
        version = next_version(version, released)
        write_version(root, version)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"state={state}\nversion={version}\n")


if __name__ == "__main__":
    main()
