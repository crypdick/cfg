"""Detect a personalization root that is a linked Git worktree."""

from __future__ import annotations

from pathlib import Path


def primary_checkout(root: Path) -> Path | None:
    """Return the primary checkout when `root` is a linked worktree, otherwise None."""
    dotgit = root / ".git"
    if not dotgit.is_file():
        return None
    prefix = "gitdir:"
    raw = dotgit.read_text(encoding="utf-8").strip()
    if not raw.startswith(prefix):
        return None
    # A linked worktree's git dir is <primary>/.git/worktrees/<name>; submodules differ.
    git_dir = (root / raw[len(prefix) :].strip()).resolve()
    if git_dir.parent.name != "worktrees" or git_dir.parent.parent.name != ".git":
        return None
    return git_dir.parent.parent.parent
