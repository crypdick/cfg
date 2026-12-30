"""
Pydantic models for cfg.

This module defines:
- Inventory models (`RepoSettings`, `HostSettings`)
- Safety helpers for repo ids and relative paths (repo ids are used as directories)
- Repo-local state manifest models (`RepoStateManifest`) stored in `.cfg/state.json`

Key invariant:
- A repo id is treated like a *relative path* (e.g. `owner/repo`), and
  is validated to be safe for path usage (no absolute paths, no `..`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from cfg.core.ids import (
    FeatureName,
    HostName,
    OwnerId,
    RepoId,
    parse_feature_name,
    parse_host_name,
    parse_owner_id,
    parse_repo_id,
)
from cfg.host.apt_resources import AptState
from cfg.host.cron import CronState
from cfg.host.units import UnitState


def dedupe_preserve_order(items: list[str]) -> list[str]:
    """Dedupe a list of strings while preserving order. Strips and skips empty values."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        v = str(raw).strip()
        if not v:
            continue
        if v in seen:
            continue
        seen.add(v)
        out.append(v)
    return out


def safe_relpath(raw: str) -> Path:
    """
    Validate a user-provided relative path (no absolute paths, no `..`).
    Returns the normalized Path instance.
    """
    p = Path(raw)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError(f"Unsafe relative path: {raw!r}")
    return p


def safe_managed_relpath(raw: str) -> Path:
    """Validate a payload destination, excluding repository metadata and cfg state."""
    rel = safe_relpath(raw)
    # NOTE: README.md, Managed-path safety documents these reserved destinations.
    if rel == Path() or ".git" in rel.parts or rel.parts[0] == ".cfg":
        raise ValueError(f"Refusing to manage reserved path: {raw!r}")
    return rel


def safe_repo_id_path(repo_id: str) -> Path:
    """
    Convert a normalized repo id like `owner/repo` into a safe Path for
    repo-specific storage inside the personalization repository.
    """
    path = Path(repo_id)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Unsafe repo id path: {repo_id!r}")
    return Path(parse_repo_id(repo_id))


def _parse_enabled_feature_list(features: list[str]) -> list[FeatureName]:
    out = dedupe_preserve_order(list(features))
    parsed: list[FeatureName] = []
    for feature in out:
        name = parse_feature_name(feature)
        if name == "base":
            raise ValueError("Do not configure base explicitly; it is always enabled implicitly.")
        parsed.append(name)
    return parsed


class RepoSettings(BaseModel):
    """
    Repo inventory entry stored in the personalization repository.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: RepoId
    # Optional origin remote URL (used for cloning/syncing and validation).
    # Example: "git@github.com:owner/repo.git"  # noqa: ERA001
    origin_url: str | None = None
    alias: str | None = None
    # Scope-local short feature names.
    features: list[FeatureName] = Field(default_factory=list)

    # Explicit resolution for overlay path conflicts:
    # relpath (posix-like) -> feature name that should provide it.
    path_provider_overrides: dict[str, OwnerId] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _id_normalized_and_safe(cls, v: str) -> RepoId:
        return parse_repo_id(v)

    @field_validator("origin_url")
    @classmethod
    def _origin_url_strip(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = str(v).strip()
        return v or None

    @field_validator("features")
    @classmethod
    def _features_dedupe(cls, v: list[str]) -> list[FeatureName]:
        return _parse_enabled_feature_list(v)

    @field_validator("path_provider_overrides")
    @classmethod
    def _provider_overrides_safe(cls, v: dict[str, str]) -> dict[str, OwnerId]:
        out: dict[str, OwnerId] = {}
        for k, provider in (v or {}).items():
            rel = safe_relpath(str(k))
            if not str(provider).strip():
                raise ValueError(f"Empty provider for override path: {k!r}")
            out[str(rel)] = parse_owner_id(provider)
        return out


class SshSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str | None = None
    user: str | None = None
    port: int | None = 22


class HostSettings(BaseModel):
    """
    Host inventory entry stored in the personalization repository.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: HostName
    # Scope-local short feature names.
    features: list[FeatureName] = Field(default_factory=list)
    ssh: SshSettings | None = None

    # Repo checkouts on this machine: repo_id -> local path
    repos: dict[RepoId, Path] = Field(default_factory=dict)

    # Free-form vars for templating/pyinfra, etc.
    vars: dict[str, Any] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _host_name_nonempty(cls, v: str) -> HostName:
        return parse_host_name(v)

    @field_validator("features")
    @classmethod
    def _features_dedupe(cls, v: list[str]) -> list[FeatureName]:
        return _parse_enabled_feature_list(v)

    @field_validator("repos")
    @classmethod
    def _repos_keys_safe(cls, v: dict[str, Path]) -> dict[RepoId, Path]:
        out: dict[RepoId, Path] = {}
        for repo_id, path in (v or {}).items():
            if not str(repo_id).strip():
                raise ValueError("Repo id key must be non-empty")
            rid = parse_repo_id(repo_id)
            out[rid] = Path(path)
        return out


class RepoAttachState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Retained state for restoring core.hooksPath values stored in repo manifests.
    # Attach leaves core.hooksPath unset because custom values break hook installation.
    prev_core_hooks_path: str | None = None

    # Patterns added to .git/info/exclude by cfg attach.
    exclude_patterns_added: list[str] = Field(default_factory=list)


class ManagedPathState(BaseModel):
    """Last-applied ownership evidence for one repo-relative managed path."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["overlay", "mirror", "generated"]
    owner: OwnerId
    digest: str
    source: str | None = None

    @field_validator("owner")
    @classmethod
    def _owner_valid(cls, value: str) -> OwnerId:
        return parse_owner_id(value)

    @field_validator("digest")
    @classmethod
    def _digest_valid(cls, value: str) -> str:
        normalized = str(value).strip().lower()
        if len(normalized) != 64 or any(char not in "0123456789abcdef" for char in normalized):
            raise ValueError("Managed path digest must be a SHA-256 hex digest")
        return normalized


class RepoStateManifest(BaseModel):
    """
    Stored in target repos at `.cfg/state.json`.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    attach: RepoAttachState = Field(default_factory=RepoAttachState)
    managed: dict[str, ManagedPathState] = Field(default_factory=dict)

    @field_validator("managed")
    @classmethod
    def _managed_paths_safe(
        cls,
        values: dict[str, ManagedPathState],
    ) -> dict[str, ManagedPathState]:
        out: dict[str, ManagedPathState] = {}
        for raw, state in values.items():
            rel = safe_managed_relpath(raw)
            out[rel.as_posix()] = state
        return out


class HostStateManifest(BaseModel):
    """Last successful host apply, stored in ``$XDG_CONFIG_HOME/cfg/state.json``."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    host: HostName | None = None
    apt: list[AptState] = Field(default_factory=list)
    cron: list[CronState] = Field(default_factory=list)
    systemd: list[UnitState] = Field(default_factory=list)
    managed: dict[str, ManagedPathState] = Field(default_factory=dict)

    @field_validator("host")
    @classmethod
    def _host_valid(cls, value: str | None) -> HostName | None:
        return None if value is None else parse_host_name(value)

    @field_validator("managed")
    @classmethod
    def _managed_paths_safe(
        cls,
        values: dict[str, ManagedPathState],
    ) -> dict[str, ManagedPathState]:
        out: dict[str, ManagedPathState] = {}
        for raw, state in values.items():
            rel = safe_relpath(raw)
            if rel == Path(".config/cfg/state.json"):
                raise ValueError("Host state cannot manage itself")
            out[rel.as_posix()] = state
        return out
